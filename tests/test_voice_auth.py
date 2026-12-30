"""The ElevenLabs routes have no sign-in, so each must check its own secret before spending anything."""
import hashlib
import hmac
import json
import time

import pytest
from fastapi.testclient import TestClient

from shadowcall import voice
from shadowcall.app import create_app

HOOK, LLM = "/webhook/elevenlabs/post-call", "/v1/chat/completions"
BODY = json.dumps({"data": {"conversation_id": "c1", "transcript": [{"role": "user", "message": "Book me in"}]}}).encode()


def sign(body=BODY, secret="hook-secret", t=None):
    t = str(int(time.time()) if t is None else t)
    return {"ElevenLabs-Signature": f"t={t},v0={hmac.new(secret.encode(), t.encode() + b'.' + body, hashlib.sha256).hexdigest()}"}


@pytest.fixture
def make(tmp_path, monkeypatch):
    def _make(mode="live", llm=None, hook=None):
        monkeypatch.setenv("SHADOWCALL_MODE", mode)
        monkeypatch.setenv("MUBIT_API_KEY", "test-key")
        monkeypatch.setenv("SHADOWCALL_ELEVENLABS_SECRET", llm or "")
        monkeypatch.setenv("SHADOWCALL_ELEVENLABS_WEBHOOK_SECRET", hook or "")

        def no_network(*a, **k):
            raise AssertionError("an unauthenticated request reached the model gateway")
        monkeypatch.setattr(voice.httpx, "AsyncClient", no_network)
        app = create_app(str(tmp_path / "t.db"))
        ran = []
        monkeypatch.setattr(app.state.st, "find_card", lambda _id: None)
        monkeypatch.setattr(app.state.st, "pipeline", lambda *a, **k: ran.append(1))
        return TestClient(app), ran
    return _make


def test_live_mode_refuses_both_routes_without_secrets(make):
    c, ran = make()
    assert c.post(LLM, json={"messages": []}).status_code == 503
    assert c.post(HOOK, content=BODY).status_code == 503
    assert not ran


def test_llm_route_needs_the_right_bearer(make):
    c, _ = make(llm="s3cret")
    for h in ({}, {"Authorization": "Bearer nope"}, {"Authorization": "Bearer s3cret "[:-2]}, {"Authorization": b"Bearer \xff"}):
        assert c.post(LLM, json={"messages": []}, headers=h).status_code == 401


def test_webhook_accepts_only_a_fresh_valid_signature(make):
    c, _ = make(hook="hook-secret")
    assert c.post(HOOK, content=BODY, headers=sign()).status_code == 200
    now = int(time.time())
    bad = [{}, {"ElevenLabs-Signature": ""}, {"ElevenLabs-Signature": "t=,v0="}, {"ElevenLabs-Signature": "junk"},
           {"ElevenLabs-Signature": f"t={now}"}, sign(secret="other"), sign(t=now - 3600), sign(t=now + 3600), sign(body=BODY + b" ")]
    for h in bad:
        assert c.post(HOOK, content=BODY, headers=h).status_code == 401, h
    assert c.post(HOOK, content=b"[1]", headers=sign(b"[1]")).status_code == 422
    assert c.post(HOOK, content=b"nope", headers=sign(b"nope")).status_code == 422


def test_mock_mode_still_works_without_secrets(make):
    c, _ = make(mode="mock")
    assert c.post(LLM, json={"messages": []}).status_code == 200
    assert c.post(HOOK, content=BODY).status_code == 200
