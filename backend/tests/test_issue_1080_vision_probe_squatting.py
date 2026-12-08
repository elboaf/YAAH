"""#1080: the vision probe's three follow-up gaps from the #1045 review.

1. A stray llama.cpp squatting an Ollama-hinted base carries
   default_generation_settings - the #1045 identity gate trusts it - and
   its modalities.vision:false minted a definitive False for the wrong
   provider. The props rule now abstains (None) on a False from an
   Ollama-hinted base; a stray llama.cpp cannot mint the lie the #1045
   gate was built to prevent. A real llama.cpp on such a base keeps its
   True verdict.
2. Ollama at a non-default port never reached /api/show (the gate was
   the strings ":11434"/"ollama"). The hint widened: explicit port on a
   non-localhost host, and the :5000 llama.cpp-server default.
3. The props-rule docstring said "Require an identity field (model_alias
   / role)"; the pinned behavior requires `role` or
   `default_generation_settings` and deliberately excludes model_alias.
   Fixed in the docstring (no code change - the tests pin the code).

Harness mirrors test_issue_430_vision_probe.py (recorded fixture bodies,
transport-pinned AsyncClient factory, fresh cache per test).
"""

import json

import httpx
import pytest

from backend.agent import vision as vision_mod

# ---------------------------------------------------------------- fixtures

# A stray llama.cpp's real /props shape (same fields as the recorded
# PROPS_VISION_FALSE fixture in test_issue_430_vision_probe.py): it
# carries default_generation_settings, so the #1045 identity gate trusts
# it - this is the squatter the issue names.
SQUATTER_PROPS = {
    "model_alias": "stray-llama",
    "modalities": {"vision": False, "video": False, "audio": False},
    "default_generation_settings": {"params": {}, "n_ctx": 8192},
}

# Ollama's real /api/show bodies (capabilities list).
OLLAMA_SHOW_VISION = {"capabilities": ["completion", "vision"]}
OLLAMA_SHOW_TEXT = {"capabilities": ["completion"]}

# Ollama's real /props body - no "modalities" key.
OLLAMA_PROPS_BODY = {"default_num_ctx": 4096, "ollama_version": "0.13.5"}

_REAL_ASYNC_CLIENT = httpx.AsyncClient  # captured at import, pre-any-patch


def _patch_client(monkeypatch, t):
    """Patch vision's httpx.AsyncClient to a transport-pinned factory
    (same pattern as test_issue_430_vision_probe.py)."""
    real = _REAL_ASYNC_CLIENT

    def factory(*a, **kw):
        kw["transport"] = t
        return real(*a, **kw)

    monkeypatch.setattr(vision_mod.httpx, "AsyncClient", factory)


@pytest.fixture(autouse=True)
def _fresh_cache():
    vision_mod._reset_cache_for_tests()
    yield
    vision_mod._reset_cache_for_tests()


@pytest.fixture
def config_only(monkeypatch):
    def _write(cfg=None):
        from backend.agent import config as config_mod
        cfg = cfg or {
            "access_mode": "full",
            "providers": {"local": {
                "api_base": "http://local.test", "api_key": "k", "model": "m"}},
            "active_provider": "local",
        }
        config_mod.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        config_mod.CONFIG_PATH.write_text(json.dumps(cfg), encoding="utf-8")
        return cfg

    return _write


# ------------------------------------------------- #1080 claim 1: the squatter


async def test_stray_llamacpp_on_ollama_port_cannot_mint_false(
    config_only, monkeypatch
):
    """#1080: a stray llama.cpp squatting the Ollama port answers
    /api/show with 404 (not Ollama) and /props with a CONFIRMED
    llama.cpp shape carrying modalities.vision:false. The verdict must
    NOT be a definitive False - the props rule abstains on an
    Ollama-hinted base."""
    config_only({
        "access_mode": "full",
        "providers": {"ollama": {
            "api_base": "http://localhost:11434/v1",
            "api_key": "", "model": "llama3.2"}},
        "active_provider": "ollama",
    })

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/show":
            return httpx.Response(404, json={"error": "not found"})
        if request.url.path == "/props":
            return httpx.Response(200, json=SQUATTER_PROPS)
        return httpx.Response(404, json={})

    _patch_client(monkeypatch, httpx.MockTransport(handler))
    assert await vision_mod.probe_now(
        "http://localhost:11434/v1", "llama3.2") is None, (
        "a stray llama.cpp on an Ollama-hinted base minted a definitive "
        "False from /props"
    )


async def test_stray_llamacpp_on_ollama_named_host_cannot_mint_false(
    config_only, monkeypatch
):
    """Same squatting shape on a base named 'ollama' but off :11434 -
    the host-name hint must also withhold the False."""
    config_only({
        "access_mode": "full",
        "providers": {"ollama": {
            "api_base": "http://myollama:9999/v1",
            "api_key": "", "model": "llama3.2"}},
        "active_provider": "ollama",
    })

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/show":
            return httpx.Response(404, json={"error": "not found"})
        if request.url.path == "/props":
            return httpx.Response(200, json=SQUATTER_PROPS)
        return httpx.Response(404, json={})

    _patch_client(monkeypatch, httpx.MockTransport(handler))
    assert await vision_mod.probe_now(
        "http://myollama:9999/v1", "llama3.2") is None


async def test_llamacpp_props_true_still_definitive_on_ollama_base(
    config_only, monkeypatch
):
    """#1080 kept the True direction: a real llama.cpp-style True on an
    Ollama-hinted base is still a definitive verdict (only the False
    direction is treated as non-authoritative there)."""
    config_only({
        "access_mode": "full",
        "providers": {"ollama": {
            "api_base": "http://localhost:11434/v1",
            "api_key": "", "model": "llama3.2"}},
        "active_provider": "ollama",
    })
    props = dict(SQUATTER_PROPS)
    props["modalities"] = {"vision": True}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/show":
            return httpx.Response(404, json={"error": "not found"})
        if request.url.path == "/props":
            return httpx.Response(200, json=props)
        return httpx.Response(404, json={})

    _patch_client(monkeypatch, httpx.MockTransport(handler))
    assert await vision_mod.probe_now(
        "http://localhost:11434/v1", "llama3.2") is True


async def test_llamacpp_props_false_still_definitive_off_ollama_base(
    config_only, monkeypatch
):
    """#1080 did NOT weaken the plain llama.cpp path: on a base with no
    Ollama hint, a confirmed-identity props-False is still definitive."""
    config_only()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/props":
            return httpx.Response(200, json=SQUATTER_PROPS)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(404, json={})

    _patch_client(monkeypatch, httpx.MockTransport(handler))
    assert await vision_mod.probe_now("http://local.test", "m") is False


# ------------------------------- #1080 claim 2: Ollama on a non-default port


async def test_ollama_non_default_port_reaches_api_show(
    config_only, monkeypatch
):
    """#1080: Ollama at http://myserver:5555/v1 (no :11434, no "ollama"
    in the base) must still get its /api/show answer."""
    config_only({
        "access_mode": "full",
        "providers": {"myollama": {
            "api_base": "http://myserver:5555/v1",
            "api_key": "", "model": "llama3.2"}},
        "active_provider": "myollama",
    })
    calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path == "/api/show":
            return httpx.Response(200, json=OLLAMA_SHOW_TEXT)
        return httpx.Response(404, json={})

    _patch_client(monkeypatch, httpx.MockTransport(handler))
    assert await vision_mod.probe_now(
        "http://myserver:5555/v1", "llama3.2") is False
    assert ("POST", "/api/show") in calls, calls


async def test_ollama_non_default_port_vision_true(
    config_only, monkeypatch
):
    """Same widening, positive direction: capabilities contain vision."""
    config_only({
        "access_mode": "full",
        "providers": {"myollama": {
            "api_base": "http://myserver:5555/v1",
            "api_key": "", "model": "llama3.2"}},
        "active_provider": "myollama",
    })

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/show":
            return httpx.Response(200, json=OLLAMA_SHOW_VISION)
        return httpx.Response(404, json={})

    _patch_client(monkeypatch, httpx.MockTransport(handler))
    assert await vision_mod.probe_now(
        "http://myserver:5555/v1", "llama3.2") is True


async def test_plain_base_still_self_gates(
    config_only, monkeypatch
):
    """The widened gate must not fire on a plain non-Ollama base -
    http://local.test keeps the pre-#1080 instant-abstain behavior."""
    config_only()
    calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(404, json={})

    _patch_client(monkeypatch, httpx.MockTransport(handler))
    assert await vision_mod.probe_now("http://local.test", "m") is None
    assert "/api/show" not in calls, (
        f"the Ollama rule fired on a non-Ollama base: {calls}"
    )


async def test_localhost_explicit_port_still_self_gates(
    config_only, monkeypatch
):
    """A non-Ollama base on localhost:PORT (explicit but loopback host)
    is not an Ollama hint either - the owner's LAN boxes are the
    realistic non-default Ollama hosts."""
    config_only()
    calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(404, json={})

    _patch_client(monkeypatch, httpx.MockTransport(handler))
    assert await vision_mod.probe_now("http://localhost:8090/v1", "m") is None
    assert "/api/show" not in calls, (
        f"the Ollama rule fired on a localhost base: {calls}"
    )


# --------------------------------- #1080 claim 3: docstring matches code


def test_props_docstring_matches_pinned_identity_gate():
    """#1080 standards finding: the docstring claimed "Require an
    identity field (model_alias / role)" while the code requires
    `role` or `default_generation_settings` and deliberately excludes
    model_alias. The docstring must not contradict the pinned gate."""
    doc = vision_mod._rule_llamacpp_props.__doc__ or ""
    assert "model_alias / role" not in doc, (
        "the stale docstring line is back"
    )
    assert "default_generation_settings" in doc, (
        "the docstring must name the identity fields the code requires"
    )
