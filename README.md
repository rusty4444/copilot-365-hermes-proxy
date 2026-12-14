# Microsoft 365 Copilot → OpenAI Proxy
<p align="center">
  <a href="https://buymeacoffee.com/rusty4" target="_blank">
    <img src="https://cdn.buymeacoffee.com/buttons/v2/default-yellow.png" alt="Buy Me A Coffee" height="50">
  </a>
</p>



> **⚠️ Proof of Concept** — This is a functional prototype, not a production-ready integration. Microsoft 365 Copilot's Graph API has undocumented context window limits (~16K-32K effective tokens) and enforces usage restrictions (rate limits, content filtering, auth scoping). The proxy handles conversation rotation to mitigate context limits (see [Context Window Management](#context-window-management)), but reliability in long-running or high-throughput scenarios is not guaranteed. Use at your own risk.

<p align="center">
  <img src="logo.jpg" alt="Copilot 365 Hermes Proxy" width="300">
</p>

A local FastAPI proxy that translates **OpenAI-compatible `/v1/chat/completions`** requests into **Microsoft Graph Copilot Chat API** calls. Designed for use with AI agent frameworks (like Hermes Agent) that support custom OpenAI-format providers.

## Architecture

```
Your AI Agent (OpenAI client)
    |
    | HTTP POST /v1/chat/completions
    v
Copilot365 Proxy (FastAPI, localhost:8081)
    |
    | OAuth2 Bearer Token
    | POST /beta/copilot/conversations/{id}/chat
    v
Microsoft Graph Copilot API
    |
    v
OpenAI-compatible JSON response
```

## Configuration

| Variable | Default | Description |
|---|---|---|
| `COPILOT_PROXY_HOST` | `127.0.0.1` | Bind address |
| `COPILOT_PROXY_PORT` | `8081` | Listen port |
| `GRAPH_API_VERSION` | `beta` | Graph API version |
| `COPILOT_MAX_TURNS` | `50` | Max turns per conversation before rotating (avoids context-window exhaustion) |
| `USER_TIMEZONE` | `UTC` | Timezone hint sent to Copilot |
| `COPILOT_FORWARD_SYSTEM_PROMPT` | `1` | Forward the agent's `system`/`developer` messages to Copilot so it adopts the host agent's persona (`0` to disable) |
| `COPILOT_PROXY_ALLOWED_HOSTS` | _(empty)_ | Extra comma-separated host names the proxy answers to. By default only `localhost`, `127.0.0.1`, `::1` and the bind address are accepted, which stops other web pages reaching the proxy through DNS rebinding. Add your LAN name or address if you bind to `0.0.0.0`; `*` turns the check off |

## Agent Persona (System Prompt Forwarding)

The Graph Copilot chat API has no `system` role. By default the proxy
forwards any `system` / `developer` messages from the incoming
`/v1/chat/completions` request as text on the first turn of each Copilot
conversation (and re-sends them if they change mid-conversation). Without
this, Copilot answers in its own "I am Microsoft Copilot" persona and refuses
agent-style tasks instead of acting as your host agent (Hermes Agent,
OpenClaw, etc.).

Note: the Graph API does not support tool calls, so the model cannot
literally execute tools. It can, however, follow the agent's instructions,
plan, and produce the right outputs in the agent's voice.

Set `COPILOT_FORWARD_SYSTEM_PROMPT=0` to disable this behaviour.

## Context Window Management

Microsoft 365 Copilot accumulates conversation history server-side. Over long sessions this can hit the model's context window limit, causing degraded responses or errors. The proxy:

- **Tracks turn count** per conversation per user
- **Auto-rotates** to a fresh conversation after `COPILOT_MAX_TURNS` (default: 50)
- **Recreates stale conversations** automatically on 404/410/400 errors

Set `COPILOT_MAX_TURNS` in your `.env` to control rotation frequency. Lower values reduce token usage but lose conversation history; higher values preserve context longer but risk token-limit errors.

## Prerequisites

- **Microsoft 365 Copilot license** assigned to your user account
- **Azure AD Global Admin** (or ability to register apps and grant consent)
- Python 3.11+

## Setup

### 1. Azure AD App Registration

1. Go to **Azure Portal → Azure Active Directory → App registrations → New registration**
   - Name: anything (e.g. `Copilot Proxy`)
   - Supported account types: **Accounts in this organizational directory only**
   - Redirect URI: `http://localhost:8081/callback`
   - Register

2. **Certificates & Secrets → New client secret** — save the value

3. **API permissions → Add a permission → Microsoft Graph → Delegated permissions**:
   - `Sites.Read.All`
   - `Mail.Read`
   - `People.Read.All`
   - `OnlineMeetingTranscript.Read.All`
   - `Chat.Read`
   - `ChannelMessage.Read.All`
   - `ExternalItem.Read.All`
   - **Grant admin consent** after adding

### 2. Install & Configure

```bash
# Clone the repo
git clone https://github.com/<your-org>/copilot-364-hermes-proxy.git
cd copilot-364-hermes-proxy

# Install dependencies
pip install -r requirements.txt

# Create config from template
cp .env.example .env
# Edit .env with your Azure AD credentials
```

### 3. Authenticate

```bash
# Option A: Device code flow (headless/SSH friendly)
python oauth.py device-code
# → Visit https://login.microsoft.com/device, enter the displayed code

# Option B: PKCE flow (opens browser)
python oauth.py pkce
```

### 4. Start the Proxy

```bash
# Start
python server.py

# Or via the included service manager
chmod +x copilot365-proxy
./copilot365-proxy start
./copilot365-proxy status
./copilot365-proxy stop
```

### 5. Use it

```bash
# Quick test with curl
curl -X POST http://127.0.0.1:8081/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"copilot-chat","messages":[{"role":"user","content":"Hello"}]}'

# Configure Hermes (see USAGE.md for full guide):
# Add provider to ~/.hermes/config.yaml then:
hermes chat -q "What's new?" --provider copilot365 --model copilot-chat -Q
```

## Files

| File | Purpose |
|---|---|
| `server.py` | FastAPI proxy — translates OpenAI → Graph API |
| `oauth.py` | OAuth2 Device Code & PKCE flow — handles auth + token refresh |
| `.env.example` | Configuration template (credentials redacted) |
| `requirements.txt` | Python dependencies |
| `copilot365-proxy` | Service manager script (start/stop/status) |
| `setup-copilot365` | Interactive setup wizard |

## Required Graph Permissions (Delegated)

These 7 scopes are required. There is **no `Copilot.Chat` scope** — the API checks for these:

| Scope | Purpose |
|---|---|
| `Sites.Read.All` | Read SharePoint content |
| `Mail.Read` | Read user mail |
| `People.Read.All` | Read user profile data |
| `OnlineMeetingTranscript.Read.All` | Read meeting transcripts |
| `Chat.Read` | Read Teams chat history |
| `ChannelMessage.Read.All` | Read Teams channel messages |
| `ExternalItem.Read.All` | Read Microsoft Graph connectors data |

## Connecting AI Agents

This proxy works with any OpenAI-compatible client. See **[USAGE.md](./USAGE.md)** for wiring guides:

- **Hermes Agent** — add as a `copilot365` provider in `~/.hermes/config.yaml`
- **OpenClaw** — add as a custom `openai-completions` provider in `~/.openclaw/openclaw.json`

## Notes

- **Streaming**: Supported via fake SSE streaming — the full Graph response is delivered as a single content chunk. Required because most AI agents (Hermes, etc.) default to streaming mode.
- **Conversation state**: Kept in memory — restarting the proxy starts a fresh conversation.
- **Token cache**: Stored at `~/.hermes/credentials/copilot365_token.json`, readable only by your user. The proxy refreshes the access token with the cached refresh token when it expires; if that fails, requests return `401` until you run `python oauth.py device-code` again.
- **No API key**: The proxy has no authentication of its own, and anyone who can reach it can ask Copilot about your mail, chats and files. Keep it bound to `127.0.0.1` unless you put it behind something that does authenticate.
- **Tests**: `python test_server.py` and `python -m pytest test_audit_fixes.py` (no network or credentials needed; `pytest` and `httpx` are test-only extras).
- **Port**: Defaults to `8081`; configure via `COPILOT_PROXY_PORT` in `.env`.
