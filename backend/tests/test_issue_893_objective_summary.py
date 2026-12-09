"""#893 (part 2): POST /api/summarize/objective — model-based goal summary.

API-level tests over the real app: the endpoint returns the model's line
on success, the deterministic cap fallback on every failure path (no
provider, provider error, unknown model hint, timeout, empty reply,
over-long reply), and the model hint routes the chat call. The chat
client is faked — the assertions run against what the endpoint did with
the reply, and the request shape (system prompt, max_tokens, model
hint) is captured for the routing tests.
"""
import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from backend.agent import config as cfgmod
from backend.agent import objective_summary
from backend.db import database


@pytest.fixture
def client(tmp_path, monkeypatch):
    """Isolated config + DB; the real app under TestClient."""
    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "test_sum.db")
    monkeypatch.setattr(database, "_migrated", set())
    import backend.main as mainmod

    monkeypatch.setattr(mainmod, "load_config", cfgmod.load_config)
    monkeypatch.setattr(mainmod, "save_config", cfgmod.save_config)
    from backend.main import app

    with TestClient(app) as c:
        yield c


class _FakeChat:
    """Captures the chat() kwargs and returns a canned completion."""

    def __init__(self, content="Verify open issues: fixed vs. still open",
                 exc=None, delay=0.0):
        self.content = content
        self.exc = exc
        self.delay = delay
        self.calls: list[dict] = []

    def __call__(self, messages, tools=None, stream=False, model="",
                 effort="", max_tokens=None):
        self.calls.append({
            "messages": messages,
            "model": model,
            "effort": effort,
            "max_tokens": max_tokens,
        })

        async def _run():
            if self.delay:
                await asyncio.sleep(self.delay)
            if self.exc is not None:
                raise self.exc
            return {
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"content": self.content},
                }]
            }

        return _run()


def _install(monkeypatch, fake):
    monkeypatch.setattr(objective_summary.model_client, "chat", fake)


def _post(client, text, provider_model=""):
    return client.post(
        "/api/summarize/objective",
        json={"text": text, "provider_model": provider_model},
    )


LONG = (
    "can you take a look through the open issues and verify which have "
    "been fixed and which still need work across the whole tracker?"
)


def test_success_returns_model_line(client, monkeypatch):
    fake = _FakeChat(content="Verify open issues: fixed vs. still open")
    _install(monkeypatch, fake)
    r = _post(client, LONG)
    assert r.status_code == 200
    body = r.json()
    assert body == {
        "summary": "Verify open issues: fixed vs. still open",
        "fallback": False,
    }
    # The call shape: system prompt first, goal as the user message, a
    # tight token cap, and no reasoning_effort (effort None).
    assert fake.calls[0]["messages"][0]["role"] == "system"
    assert fake.calls[0]["messages"][1] == {"role": "user", "content": LONG}
    assert fake.calls[0]["max_tokens"] == objective_summary.SUMMARY_MAX_TOKENS
    assert fake.calls[0]["effort"] is None
    # No model hint -> the ambient active model (empty override).
    assert fake.calls[0]["model"] == ""


def test_model_hint_routes_the_call(client, monkeypatch):
    fake = _FakeChat()
    _install(monkeypatch, fake)
    r = _post(client, LONG, provider_model="llama.cpp::qwen3-8b")
    assert r.status_code == 200
    assert fake.calls[0]["model"] == "llama.cpp::qwen3-8b"


def test_conversation_row_model_routes_the_call(client, monkeypatch):
    # Agreed design (Q3b): with no explicit hint, the summary rides the
    # conversation row's pinned model — the brain running the goal.
    fake = _FakeChat()
    _install(monkeypatch, fake)

    from backend.db import database

    async def _row(cid):
        return {"id": cid, "model": "llama.cpp::qwen3-8b"}

    monkeypatch.setattr(database, "get_conversation_meta", _row)
    r = client.post(
        "/api/summarize/objective",
        json={"text": LONG, "conversation_id": 7},
    )
    assert r.status_code == 200
    assert fake.calls[0]["model"] == "llama.cpp::qwen3-8b"


def test_row_lookup_failure_falls_back_to_active_model(client, monkeypatch):
    # A broken row read is an optimization failure, not an error path —
    # the call still goes out, riding the ambient active model.
    fake = _FakeChat()
    _install(monkeypatch, fake)

    from backend.db import database

    async def _boom(cid):
        raise RuntimeError("db down")

    monkeypatch.setattr(database, "get_conversation_meta", _boom)
    r = client.post(
        "/api/summarize/objective",
        json={"text": LONG, "conversation_id": 7},
    )
    assert r.status_code == 200
    assert r.json()["fallback"] is False
    assert fake.calls[0]["model"] == ""


def test_missing_row_falls_back_to_active_model(client, monkeypatch):
    fake = _FakeChat()
    _install(monkeypatch, fake)

    from backend.db import database

    async def _none(cid):
        return None

    monkeypatch.setattr(database, "get_conversation_meta", _none)
    r = client.post(
        "/api/summarize/objective",
        json={"text": LONG, "conversation_id": 99},
    )
    assert r.status_code == 200
    assert fake.calls[0]["model"] == ""


def test_no_provider_falls_back_to_cap(client, monkeypatch):
    from backend.agent.model_client import ModelError

    def _no_provider(*a, **k):
        raise ModelError("No model provider configured.")

    async def _raise(*a, **k):
        return _no_provider(*a, **k)

    monkeypatch.setattr(objective_summary.model_client, "chat", _raise)
    r = _post(client, LONG)
    assert r.status_code == 200
    body = r.json()
    assert body["fallback"] is True
    # The cap line: same 90-char word-boundary cut the frontend applies.
    assert body["summary"] == objective_summary._fallback_line(LONG)
    assert body["summary"].endswith("…")
    assert len(body["summary"]) <= 91  # 90-char cut + ellipsis


def test_provider_error_falls_back(client, monkeypatch):
    from backend.agent.model_client import ModelError

    async def _err(*a, **k):
        raise ModelError("Model API error 500: boom")

    monkeypatch.setattr(objective_summary.model_client, "chat", _err)
    r = _post(client, LONG)
    assert r.status_code == 200
    assert r.json() == {
        "summary": objective_summary._fallback_line(LONG),
        "fallback": True,
    }


def test_timeout_falls_back(client, monkeypatch):
    fake = _FakeChat(delay=5.0)  # well under the 10s cap but > 0
    monkeypatch.setattr(
        objective_summary, "SUMMARY_TIMEOUT_SECONDS", 0.5)
    _install(monkeypatch, fake)
    r = _post(client, LONG)
    assert r.status_code == 200
    body = r.json()
    assert body["fallback"] is True
    assert body["summary"].endswith("…")


def test_unknown_model_hint_falls_back(client, monkeypatch):
    from backend.agent.model_client import ModelError

    async def _err(*a, **k):
        raise ModelError("Unknown provider 'nope' in model override 'nope::m'")

    monkeypatch.setattr(objective_summary.model_client, "chat", _err)
    r = _post(client, LONG, provider_model="nope::m")
    assert r.status_code == 200
    assert r.json()["fallback"] is True


def test_empty_reply_falls_back(client, monkeypatch):
    fake = _FakeChat(content="")
    _install(monkeypatch, fake)
    r = _post(client, LONG)
    assert r.status_code == 200
    body = r.json()
    assert body["fallback"] is True
    assert body["summary"] == objective_summary._fallback_line(LONG)


def test_whitespace_reply_falls_back(client, monkeypatch):
    fake = _FakeChat(content="   \n  ")
    _install(monkeypatch, fake)
    r = _post(client, LONG)
    body = r.json()
    assert body["fallback"] is True


def test_overlong_reply_re_capped(client, monkeypatch):
    # A model that ignored the one-line instruction must not dump a wall
    # of text into the label — the reply is re-capped at the same budget.
    wall = ("word " * 40).strip()  # ~200 chars
    fake = _FakeChat(content=wall)
    _install(monkeypatch, fake)
    r = _post(client, LONG)
    body = r.json()
    assert len(body["summary"]) <= 91
    assert body["summary"].endswith("…")


def test_short_objective_still_calls_model(client, monkeypatch):
    # Agreed design (Q4b): ALWAYS call, even when the objective fits the
    # cap — no client-side skip.
    fake = _FakeChat(content="Ship it")
    _install(monkeypatch, fake)
    r = _post(client, "ship the release")
    assert r.status_code == 200
    assert r.json() == {"summary": "Ship it", "fallback": False}
    assert len(fake.calls) == 1


def test_blank_text_returns_empty_fallback(client, monkeypatch):
    r = _post(client, "   ")
    assert r.status_code == 200
    assert r.json() == {"summary": "", "fallback": True}


def test_malformed_reply_falls_back(client, monkeypatch):
    async def _malformed(*a, **k):
        return {"choices": []}  # no choices at all

    monkeypatch.setattr(objective_summary.model_client, "chat", _malformed)
    r = _post(client, LONG)
    assert r.status_code == 200
    body = r.json()
    assert body["fallback"] is True
    assert body["summary"] == objective_summary._fallback_line(LONG)


def test_non_string_content_falls_back(client, monkeypatch):
    # A provider that returns content as a list of content blocks (or any
    # non-string shape) must not escape the never-raises contract — the
    # endpoint returns the fallback, not an error.
    async def _blocks(*a, **k):
        return {
            "choices": [{
                "message": {"content": [{"type": "text", "text": "hi"}]},
            }]
        }

    monkeypatch.setattr(objective_summary.model_client, "chat", _blocks)
    r = _post(client, LONG)
    assert r.status_code == 200
    body = r.json()
    assert body["fallback"] is True
    assert body["summary"] == objective_summary._fallback_line(LONG)


def test_dict_content_falls_back(client, monkeypatch):
    async def _dict(*a, **k):
        return {
            "choices": [{
                "message": {"content": {"unexpected": "shape"}},
            }]
        }

    monkeypatch.setattr(objective_summary.model_client, "chat", _dict)
    r = _post(client, LONG)
    assert r.status_code == 200
    assert r.json()["fallback"] is True


def test_fallback_line_matches_frontend_rule():
    # The backend cap must equal the frontend's summarizeObjective for the
    # cases that matter: >90 chars cuts at the word boundary + ellipsis;
    # <=90 returns the collapsed text unchanged.
    assert objective_summary._fallback_line("short goal") == "short goal"
    line = objective_summary._fallback_line(LONG)
    # 90-char budget: the cut sits at the last space before 90.
    assert len(line) <= 91
    assert line.endswith("…")
    # No mid-letter cut: the character before the ellipsis is not a space,
    # and the prefix is a whole-word prefix of the collapsed text.
    assert not line[:-1].endswith(" ")
    assert " ".join(LONG.split()).startswith(line[:-1])
