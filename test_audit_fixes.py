"""Tests for token refresh, token file permissions, content formats and the
Host check. No network or real credentials are used."""
import json
import os
import stat
import types
from unittest import mock

import pytest
from fastapi.testclient import TestClient

import oauth
import server

TOKEN = "x.eyJvaWQiOiJ1MSJ9.y"


def _fake_post(captured):
    def post(url, **kwargs):
        if url.endswith("/copilot/conversations"):
            return types.SimpleNamespace(status_code=201, json=lambda: {"id": "conv-1"}, text="ok")
        captured.append(kwargs["json"]["message"]["text"])
        return types.SimpleNamespace(
            status_code=200, json=lambda: {"id": "c", "messages": [{"text": "hi"}]}, text="ok"
        )
    return post


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    server._user_conversations.clear()
    monkeypatch.delenv("COPILOT_PROXY_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("COPILOT_PROXY_HOST", raising=False)


def test_expired_token_is_refreshed(tmp_path, monkeypatch):
    cache = tmp_path / "copilot365_token.json"
    cache.write_text(json.dumps({"access_token": "old", "refresh_token": "r", "expires_at": 1}))
    monkeypatch.setattr(oauth, "TOKEN_CACHE_PATH", cache)
    refreshed = types.SimpleNamespace(
        status_code=200, json=lambda: {"access_token": "new", "refresh_token": "r2", "expires_in": 3600}
    )
    with mock.patch("oauth.requests.post", return_value=refreshed) as post:
        assert server._load_token() == "new"
    assert post.call_count == 1
    assert json.loads(cache.read_text())["access_token"] == "new"


def test_missing_token_gives_401(tmp_path, monkeypatch):
    monkeypatch.setattr(oauth, "TOKEN_CACHE_PATH", tmp_path / "none.json")
    with pytest.raises(server.HTTPException) as err:
        server._load_token()
    assert err.value.status_code == 401


def test_token_cache_is_private(tmp_path, monkeypatch):
    cache = tmp_path / "creds" / "copilot365_token.json"
    monkeypatch.setattr(oauth, "TOKEN_CACHE_PATH", cache)
    old = os.umask(0o022)
    try:
        oauth._save_token({"access_token": "a", "refresh_token": "r", "expires_in": 60})
    finally:
        os.umask(old)
    assert stat.S_IMODE(cache.stat().st_mode) == 0o600
    assert stat.S_IMODE(cache.parent.stat().st_mode) == 0o700


def _client():
    return TestClient(server.app, base_url="http://localhost")


def test_content_parts_and_null_content_are_accepted(monkeypatch):
    monkeypatch.setattr(server, "_load_token", lambda: TOKEN)
    captured = []
    with mock.patch("requests.post", side_effect=_fake_post(captured)):
        r = _client().post("/v1/chat/completions", json={
            "model": "copilot-chat",
            "messages": [
                {"role": "system", "content": [{"type": "text", "text": "Be Hermes."}]},
                {"role": "user", "content": "first"},
                {"role": "assistant", "content": None, "tool_calls": []},
                {"role": "user", "content": [{"type": "text", "text": "second"}]},
            ],
        })
    assert r.status_code == 200, r.text
    assert "Be Hermes." in captured[0]
    assert captured[0].endswith("second")


@pytest.mark.parametrize("host", ["evil.example", "evil.example:8081", "192.168.1.9:8081"])
def test_foreign_host_is_refused(host):
    r = _client().get("/v1/models", headers={"host": host})
    assert r.status_code == 403


@pytest.mark.parametrize("host", ["localhost:8081", "127.0.0.1:8081", "[::1]:8081"])
def test_local_host_is_allowed(host):
    assert _client().get("/v1/models", headers={"host": host}).status_code == 200


def test_extra_hosts_can_be_allowed(monkeypatch):
    monkeypatch.setenv("COPILOT_PROXY_ALLOWED_HOSTS", "proxy.lan")
    assert _client().get("/", headers={"host": "proxy.lan:8081"}).status_code == 200
    monkeypatch.setenv("COPILOT_PROXY_ALLOWED_HOSTS", "*")
    assert _client().get("/", headers={"host": "anything"}).status_code == 200
