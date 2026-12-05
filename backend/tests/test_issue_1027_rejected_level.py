"""Issue #1027: a server that REJECTS a sent reasoning_effort must surface
its own text. Modern llama.cpp answers a rejected level with a loud 400
listing the supported levels; the picker's colors are advisory, the
server's verdict is final — so the raw server body rides the ModelError
message instead of being swallowed."""
import httpx
import pytest

from backend.agent import model_client
from backend.agent.model_client import ModelError, _build_payload


class _FakeResponse:
    def __init__(self, status_code: int, text: str = ""):
        self.status_code = status_code
        self.text = text


class _FakeClient:
    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, json=None, headers=None):
        # llama.cpp's rejection text for a level the template raises on.
        return _FakeResponse(
            400,
            '{"error":"reasoning_effort \\"medium\\" is not supported by the '
            'chat template, supported levels: off, low, xhigh"}',
        )


@pytest.mark.asyncio
async def test_rejected_level_surfaces_the_server_message(monkeypatch):
    monkeypatch.setattr(model_client.httpx, "AsyncClient", _FakeClient)
    # chat() re-reads the live config; pin it to the llama.cpp block.
    cfg = {
        "model": "qwen3-local",
        "api_base": "http://localhost:8080/v1",
        "api_key": "",
        "providers": {"llamacpp": {"api_base": "http://localhost:8080/v1", "api_key": ""}},
        "active_provider": "llamacpp",
        "reasoning_effort": "medium",
    }
    monkeypatch.setattr(model_client, "load_config", lambda: dict(cfg))
    payload = _build_payload(cfg, None, False)
    assert payload["reasoning_effort"] == "medium"

    with pytest.raises(ModelError) as excinfo:
        await model_client.chat([{"role": "user", "content": "hi"}])
    message = str(excinfo.value)
    # The server's own text — not a generic status — reaches the UI.
    assert "not supported by the chat template" in message
    assert "supported levels" in message


@pytest.mark.asyncio
async def test_default_still_sends_no_effort_param():
    # Off is a level; Default is the absence of one — unchanged by #1027.
    cfg = {
        "model": "m",
        "api_base": "http://x",
        "api_key": "",
        "providers": {"p": {}},
        "reasoning_effort": "",
    }
    assert "reasoning_effort" not in _build_payload(cfg, None, False)
