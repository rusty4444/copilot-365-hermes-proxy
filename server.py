import json
import time
import os
import base64
import hashlib
import threading
import requests
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel
from typing import Any, List, Optional, Union
from dotenv import load_dotenv

import oauth

# Load .env from the same directory
load_dotenv()

GRAPH_VERSION = os.getenv("GRAPH_API_VERSION", "beta")

# In-memory conversation store: user OID -> {"conversation_id": str, "turn_count": int}
_user_conversations: dict[str, dict] = {}

# Max turns before rotating to a fresh conversation (avoids token-limit issues)
MAX_TURNS_PER_CONVERSATION = int(os.getenv("COPILOT_MAX_TURNS", "50"))

# Forward the agent's system prompt to Copilot so the model knows it is
# acting as the host agent (e.g. Hermes Agent) rather than as Copilot itself.
# Disable with COPILOT_FORWARD_SYSTEM_PROMPT=0.
FORWARD_SYSTEM_PROMPT = os.getenv("COPILOT_FORWARD_SYSTEM_PROMPT", "1") != "0"


def _get_user_oid(access_token: str) -> str:
    try:
        parts = access_token.split(".")
        if len(parts) == 3:
            payload = parts[1] + "=="
            decoded = base64.urlsafe_b64decode(payload)
            claims = json.loads(decoded)
            oid = claims.get("oid")
            if oid:
                return oid
    except Exception:
        pass
    return "default"


_token_lock = threading.Lock()


def _load_token():
    """Return a valid access token, refreshing it with the cached refresh token
    when it has expired (access tokens last about an hour)."""
    try:
        with _token_lock:
            data = oauth.get_cached_token()
    except Exception as e:
        raise HTTPException(500, detail=f"Token error: {e}") from e
    access_token = (data or {}).get("access_token", "")
    if not access_token:
        raise HTTPException(
            401,
            detail="No valid access token; run: python oauth.py device-code",
        )
    return access_token


def _create_conversation(access_token: str) -> dict:
    """Create a new Copilot conversation and return tracking data."""
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }
    create = requests.post(
        f"https://graph.microsoft.com/{GRAPH_VERSION}/copilot/conversations",
        headers=headers,
        json={},
        timeout=30,
    )
    if create.status_code not in (200, 201):
        raise HTTPException(create.status_code, detail=create.text)
    conv = create.json()
    conversation_id = conv.get("id")
    if not conversation_id:
        raise HTTPException(500, detail="No conversation ID")
    return {"conversation_id": conversation_id, "turn_count": 0, "user_oid": _get_user_oid(access_token)}


def _extract_system_prompt(messages) -> str:
    """Join all system/developer messages from an OpenAI-format request.

    The Graph Copilot chat API has no system role, so we forward the host
    agent's system prompt as text instead of dropping it. Without it, the
    model answers with its native Copilot persona instead of the agent's.
    """
    parts = []
    for msg in messages:
        if getattr(msg, "role", None) in ("system", "developer"):
            raw = msg.text() if hasattr(msg, "text") else getattr(msg, "content", "")
            content = (raw or "").strip()
            if content:
                parts.append(content)
    return "\n\n".join(parts)


def _call_copilot(access_token: str, user_message: str, system_prompt: str = "") -> dict:
    """Call the Microsoft Graph Copilot API and return the response data."""
    user_oid = _get_user_oid(access_token)

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }

    system_hash = hashlib.sha256(system_prompt.encode("utf-8")).hexdigest() if system_prompt else ""

    # Get or create a conversation
    conv_data = _user_conversations.get(user_oid)
    if not conv_data:
        conv_data = _create_conversation(access_token)
        conv_data["last_system_hash"] = ""
        conversation_id = conv_data["conversation_id"]
        _user_conversations[user_oid] = conv_data
    else:
        conversation_id = conv_data["conversation_id"]
        # Rotate if too many turns (prevents hitting Copilot's context window limit)
        if conv_data["turn_count"] >= MAX_TURNS_PER_CONVERSATION:
            conv_data = _create_conversation(access_token)
            conv_data["last_system_hash"] = ""
            conversation_id = conv_data["conversation_id"]
            _user_conversations[user_oid] = conv_data

    # Send the system prompt on the first turn of a conversation (or when it
    # changed). Copilot keeps server-side history, so it persists afterwards.
    outgoing_text = user_message
    if FORWARD_SYSTEM_PROMPT and system_prompt and conv_data.get("last_system_hash") != system_hash:
        outgoing_text = (
            f"[System context from your host application]\n"
            f"{system_prompt}\n"
            f"[/System context]\n\n"
            f"User message:\n{user_message}"
        )
        conv_data["last_system_hash"] = system_hash

    # Send the chat message
    tz = os.getenv("USER_TIMEZONE", "UTC")
    chat_payload = {
        "message": {"text": outgoing_text},
        "locationHint": {"timeZone": tz},
    }

    chat_resp = requests.post(
        f"https://graph.microsoft.com/{GRAPH_VERSION}/copilot/conversations/{conversation_id}/chat",
        headers=headers,
        json=chat_payload,
        timeout=60,
    )

    # Handle stale conversations (404/410/400 -> recreate)
    if chat_resp.status_code not in (200, 201):
        if chat_resp.status_code in (404, 410, 400):
            _user_conversations.pop(user_oid, None)
            conv_data2 = _create_conversation(access_token)
            conversation_id = conv_data2["conversation_id"]
            # The rebuilt conversation is brand-new: its first message must
            # carry the system context even when the current turn's payload
            # was computed as a plain user message (hash matched before the
            # stale reply came back).
            if FORWARD_SYSTEM_PROMPT and system_prompt and "[System context" not in outgoing_text:
                outgoing_text = (
                    f"[System context from your host application]\n"
                    f"{system_prompt}\n"
                    f"[/System context]\n\n"
                    f"User message:\n{user_message}"
                )
                chat_payload = {
                    "message": {"text": outgoing_text},
                    "locationHint": {"timeZone": tz},
                }
            conv_data2["last_system_hash"] = system_hash
            _user_conversations[user_oid] = conv_data2
            chat_resp = requests.post(
                f"https://graph.microsoft.com/{GRAPH_VERSION}/copilot/conversations/{conversation_id}/chat",
                headers=headers,
                json=chat_payload,
                timeout=60,
            )
        if chat_resp.status_code not in (200, 201):
            raise HTTPException(chat_resp.status_code, detail=chat_resp.text)

    # Increment turn counter
    conv_entry = _user_conversations.get(user_oid)
    if conv_entry and conv_entry.get("conversation_id") == conversation_id:
        conv_entry["turn_count"] = conv_entry.get("turn_count", 0) + 1

    return chat_resp.json()


def _build_openai_response(graph_data: dict, model: str) -> dict:
    """Map Graph Copilot response to OpenAI chat.completion format."""
    msgs = graph_data.get("messages", [])
    assistant_content = msgs[-1].get("text", "(no response)") if msgs else "(no response)"
    return {
        "id": graph_data.get("id", ""),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": assistant_content},
                "finish_reason": "stop",
            }
        ],
    }


class Message(BaseModel):
    role: str
    # OpenAI clients may send a string, a list of content parts, or null
    # (for example an assistant message that only carries tool calls).
    content: Union[str, List[Any], None] = None

    def text(self) -> str:
        if isinstance(self.content, str):
            return self.content
        if isinstance(self.content, list):
            parts = []
            for part in self.content:
                if isinstance(part, dict) and part.get("type") == "text":
                    parts.append(str(part.get("text", "")))
                elif isinstance(part, str):
                    parts.append(part)
            return "\n".join(parts)
        return ""


class ChatCompletionRequest(BaseModel):
    model: str
    messages: List[Message]
    stream: bool = False


app = FastAPI(title="Copilot365 Proxy")


def _allowed_hosts() -> set:
    """Host names a request may name. Anything else is refused, so a web page
    that re-points its own domain at 127.0.0.1 (DNS rebinding) cannot read
    Copilot answers built from the user's mail and chats."""
    hosts = {"localhost", "127.0.0.1", "::1"}
    bind = os.getenv("COPILOT_PROXY_HOST", "127.0.0.1").strip().lower()
    if bind and bind not in ("0.0.0.0", "::"):
        hosts.add(bind)
    extra = os.getenv("COPILOT_PROXY_ALLOWED_HOSTS", "")
    hosts.update(h.strip().lower() for h in extra.split(",") if h.strip())
    return hosts


def _host_name(header: str) -> str:
    header = header.strip().lower()
    if header.startswith("["):
        return header[1:].split("]", 1)[0]
    if header.count(":") == 1:
        return header.rsplit(":", 1)[0]
    return header


@app.middleware("http")
async def _check_host(request: Request, call_next):
    allowed = _allowed_hosts()
    if "*" not in allowed and _host_name(request.headers.get("host", "")) not in allowed:
        return JSONResponse({"detail": "Host not allowed"}, status_code=403)
    return await call_next(request)


@app.get("/")
def root():
    return {"status": "ok", "service": "copilot365-proxy"}


@app.get("/v1/models")
def list_models():
    """OpenAI-compatible model list endpoint — required by Hermes for provider init."""
    return {
        "object": "list",
        "data": [
            {
                "id": "copilot-chat",
                "object": "model",
                "created": int(time.time()),
                "owned_by": "microsoft-365",
            }
        ],
    }


@app.post("/v1/chat/completions")
def chat_completions(request: ChatCompletionRequest):
    # A plain def runs in FastAPI's thread pool, so the blocking Graph calls
    # (up to 60 s each) no longer stall every other request.
    access_token = _load_token()

    # Forward the host agent's system prompt so Copilot adopts the agent
    # persona (Hermes Agent, OpenClaw, etc.) instead of its own.
    system_prompt = _extract_system_prompt(request.messages) if FORWARD_SYSTEM_PROMPT else ""

    # Extract the last user message
    user_message = None
    for msg in reversed(request.messages):
        if msg.role == "user":
            user_message = msg.text()
            break
    if user_message is None:
        raise HTTPException(400, detail="No user message")

    if request.stream:
        return _handle_streaming(access_token, user_message, request.model, system_prompt)
    else:
        return _handle_non_streaming(access_token, user_message, request.model, system_prompt)


def _handle_non_streaming(access_token: str, user_message: str, model: str, system_prompt: str = ""):
    """Non-streaming response — return full JSON."""
    graph_data = _call_copilot(access_token, user_message, system_prompt)
    return _build_openai_response(graph_data, model)


def _handle_streaming(access_token: str, user_message: str, model: str, system_prompt: str = ""):
    """Streaming response — return SSE chunks.

    The Graph Copilot API does not support streaming, so we fake it by
    sending the full response as a single content chunk plus a finish chunk.
    Most AI agent frameworks (Hermes, OpenClaw, etc.) use streaming by default,
    so this is required for compatibility.
    """
    graph_data = _call_copilot(access_token, user_message, system_prompt)
    response_data = _build_openai_response(graph_data, model)

    response_id = response_data["id"]
    created = response_data["created"]
    content = response_data["choices"][0]["message"]["content"]

    async def generate():
        # Content chunk
        chunk = {
            "id": response_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": content},
                    "finish_reason": None,
                }
            ],
        }
        yield f"data: {json.dumps(chunk)}\n\n"

        # Final chunk with finish_reason
        finish_chunk = {
            "id": response_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "delta": {},
                    "finish_reason": "stop",
                }
            ],
        }
        yield f"data: {json.dumps(finish_chunk)}\n\n"

        yield "data: [DONE]\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


if __name__ == "__main__":
    host = os.getenv("COPILOT_PROXY_HOST", "127.0.0.1")
    port = int(os.getenv("COPILOT_PROXY_PORT", "8081"))
    uvicorn.run(app, host=host, port=port, log_level="info")
