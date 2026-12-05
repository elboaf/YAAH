"""Issue #1027 phase 1: server capability detection via llama.cpp GET /props.

Modern llama.cpp servers probe the chat template at startup and publish
``chat_template_caps`` in /props: ``reasoning_effort_levels`` lists the
effort values the template renders distinctly (lowest to highest) and
``reasoning_effort_rejected`` the ones it 400s on. This module turns that
into per-model ``detected_effort_levels`` on the /models probe result.
Older builds have no /props (or no caps) — silence means unknown, never
"unsupported" (the field is dropped silently there).
"""
import httpx
import pytest

from backend.agent import providers


class _FakeResponse:
    def __init__(self, status_code: int, payload: object = ..., text: str = ""):
        self.status_code = status_code
        # Ellipsis default = "not provided" -> {}; an explicit None is a
        # REAL JSON null body and must survive the fixture (CodeRabbit
        # #1032: the malformed-body loop never tested null otherwise).
        self._payload = {} if payload is ... else payload
        self.text = text

    def json(self):
        return self._payload


def _install_client(monkeypatch, routes: dict[str, _FakeResponse]):
    """Route httpx.AsyncClient.get by exact URL inside providers.

    Exact-match (not substring) so a probe aimed at the wrong path — e.g.
    /v1/props instead of the server root's /props — fails the test instead
    of being silently accepted (CodeRabbit #1032).
    """
    seen: list[str] = []

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None):
            seen.append(url)
            if url in routes:
                return routes[url]
            return _FakeResponse(404)

    monkeypatch.setattr(providers.httpx, "AsyncClient", _FakeClient)
    return seen


@pytest.mark.asyncio
async def test_props_levels_are_reported_minus_rejected(monkeypatch):
    _install_client(monkeypatch, {
        "http://localhost:8080/v1/models": _FakeResponse(200, {"data": [{"id": "qwen3"}]}),
        "http://localhost:8080/props": _FakeResponse(200, {"chat_template_caps": {
            "supports_reasoning_effort": True,
            "reasoning_effort_levels": ["none", "low", "medium", "xhigh"],
            "reasoning_effort_rejected": ["medium"],
        }}),
    })
    result = await providers.list_models("http://localhost:8080/v1")
    info = result["model_info"][0]
    # "none" normalizes to the canonical Off level ("off"); "medium" is
    # dropped — the template rejects it with a 400.
    assert info["detected_effort_levels"] == ["off", "low", "xhigh"]


@pytest.mark.asyncio
async def test_props_without_caps_means_unknown(monkeypatch):
    # Old llama.cpp builds answer /props but publish no chat_template_caps.
    _install_client(monkeypatch, {
        "http://localhost:8080/v1/models": _FakeResponse(200, {"data": [{"id": "qwen3"}]}),
        "http://localhost:8080/props": _FakeResponse(200, {"model_path": "/models/x.gguf"}),
    })
    result = await providers.list_models("http://localhost:8080/v1")
    assert result["model_info"][0]["detected_effort_levels"] is None


@pytest.mark.asyncio
async def test_props_missing_or_error_means_unknown(monkeypatch):
    _install_client(monkeypatch, {
        "http://localhost:8080/v1/models": _FakeResponse(200, {"data": [{"id": "qwen3"}]}),
    })
    result = await providers.list_models("http://localhost:8080/v1")
    assert result["model_info"][0]["detected_effort_levels"] is None


@pytest.mark.asyncio
async def test_props_supports_flag_false_means_unknown(monkeypatch):
    # The template does not use reasoning_effort at all: no levels, no claim.
    _install_client(monkeypatch, {
        "http://localhost:8080/v1/models": _FakeResponse(200, {"data": [{"id": "llama3"}]}),
        "http://localhost:8080/props": _FakeResponse(200, {"chat_template_caps": {
            "supports_reasoning_effort": False,
            "reasoning_effort_levels": [],
            "reasoning_effort_rejected": [],
        }}),
    })
    result = await providers.list_models("http://localhost:8080/v1")
    assert result["model_info"][0]["detected_effort_levels"] is None


@pytest.mark.asyncio
async def test_props_levels_always_include_off(monkeypatch):
    # Off is a level the ADR names independently: llama.cpp accepts
    # off/none to disable thinking regardless of the template ladder.
    _install_client(monkeypatch, {
        "http://localhost:8080/v1/models": _FakeResponse(200, {"data": [{"id": "gpt-oss"}]}),
        "http://localhost:8080/props": _FakeResponse(200, {"chat_template_caps": {
            "supports_reasoning_effort": True,
            "reasoning_effort_levels": ["minimal", "low", "high"],
            "reasoning_effort_rejected": [],
        }}),
    })
    result = await providers.list_models("http://localhost:8080/v1")
    assert result["model_info"][0]["detected_effort_levels"] == [
        "off", "minimal", "low", "high",
    ]


@pytest.mark.asyncio
async def test_props_caps_are_attached_to_every_model(monkeypatch):
    # /props describes the ONE model the server hosts, so every catalog id
    # gets the same caps (a llama.cpp /v1/models lists exactly that model).
    _install_client(monkeypatch, {
        "http://localhost:8080/v1/models": _FakeResponse(200, {"data": [
            {"id": "local-model"}, {"id": "qwen3:8b"},
        ]}),
        "http://localhost:8080/props": _FakeResponse(200, {"chat_template_caps": {
            "supports_reasoning_effort": True,
            "reasoning_effort_levels": ["low", "high"],
            "reasoning_effort_rejected": [],
        }}),
    })
    result = await providers.list_models("http://localhost:8080/v1")
    assert [i["detected_effort_levels"] for i in result["model_info"]] == [
        ["off", "low", "high"], ["off", "low", "high"],
    ]


@pytest.mark.asyncio
async def test_list_all_models_probes_props_per_provider(monkeypatch):
    seen: list[str] = []

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None):
            seen.append(url)
            if url == "http://localhost:8080/v1/models":
                return _FakeResponse(200, {"data": [{"id": "qwen3"}]})
            return _FakeResponse(200, {"chat_template_caps": {
                "supports_reasoning_effort": True,
                "reasoning_effort_levels": ["low", "medium", "high"],
                "reasoning_effort_rejected": [],
            }})

    monkeypatch.setattr(providers.httpx, "AsyncClient", _FakeClient)
    result = await providers.list_all_models({
        "llamacpp": {"api_base": "http://localhost:8080/v1"},
    })
    entry = result["providers"]["llamacpp"]
    assert entry["model_info"][0]["detected_effort_levels"] == [
        "off", "low", "medium", "high",
    ]
    # EXACT paths: the catalog probe keeps the configured /v1 prefix, while
    # the capability probe re-bases to the server root — llama.cpp serves
    # /props there, and /v1/props would silently read as unknown.
    assert "http://localhost:8080/v1/models" in seen
    assert "http://localhost:8080/props" in seen
    assert not any(u.endswith("/v1/props") for u in seen)


@pytest.mark.asyncio
async def test_props_failure_does_not_break_model_listing(monkeypatch):
    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None):
            if url.endswith("/models"):
                return _FakeResponse(200, {"data": [{"id": "qwen3"}]})
            raise httpx.ConnectError("refused")

    monkeypatch.setattr(providers.httpx, "AsyncClient", _FakeClient)
    result = await providers.list_models("http://localhost:8080/v1")
    assert result["models"] == ["qwen3"]
    assert result["model_info"][0]["detected_effort_levels"] is None


@pytest.mark.asyncio
async def test_malformed_props_body_does_not_raise(monkeypatch):
    # CodeRabbit #1032: a 200 whose body is a list or null must read as
    # unknown, NOT raise AttributeError and take the (successful) model
    # listing down with it.
    for body in ([], None, "props-as-text", 42):
        _install_client(monkeypatch, {
            "http://localhost:8080/v1/models": _FakeResponse(200, {"data": [{"id": "qwen3"}]}),
            "http://localhost:8080/props": _FakeResponse(200, body),
        })
        result = await providers.list_models("http://localhost:8080/v1")
        assert result["models"] == ["qwen3"], body
        assert result["model_info"][0]["detected_effort_levels"] is None, body


@pytest.mark.asyncio
async def test_props_probed_at_root_even_without_v1_suffix(monkeypatch):
    # A base that already points at the root keeps working; a base WITHOUT
    # a /v1 suffix must not be mangled.
    seen = _install_client(monkeypatch, {
        "http://localhost:8080/models": _FakeResponse(200, {"data": [{"id": "qwen3"}]}),
        "http://localhost:8080/props": _FakeResponse(200, {"chat_template_caps": {
            "supports_reasoning_effort": True,
            "reasoning_effort_levels": ["low"],
            "reasoning_effort_rejected": [],
        }}),
    })
    result = await providers.list_models("http://localhost:8080")
    assert result["model_info"][0]["detected_effort_levels"] == ["off", "low"]
    assert "http://localhost:8080/props" in seen
