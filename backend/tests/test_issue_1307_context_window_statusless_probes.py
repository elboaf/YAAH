"""Context-window probes vs the status-less router (#1307).

The owner's live llama.cpp router serves a flat /v1/models entry with NO
status field but meta.n_ctx present, plus /props and /slots reporting the
true window. The old probe bailed at `if not isinstance(status, dict):
break` and returned None, so every window probe missed and the compaction
drip never fired proactively (#1304's shape, #1307's window).

Resolution order under test (#1307 acceptance criteria):
- /slots per-slot n_ctx wins over pool-level values (the #1156 lesson read
  from the runtime - no --parallel division double-applied).
- meta.n_ctx on the status-less /v1/models entry is the next source.
- /props default_generation_settings.n_ctx is the last probe resort.
- All-None surfaces still return None (the reactive #1191 path keeps its
  role as backstop). The known-models table is consulted only AFTER the
  probes in get_context_window, so a None here stays None for the caller.
"""
import pytest

from backend.agent import context_window as cw


class _FakeResp:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


def _missing_resp(url):
    """A non-router base answers 404/405 on the server-level endpoints."""
    return _FakeResp({"error": "not found"}, status_code=404)


@pytest.fixture
def router(monkeypatch):
    """Serve /v1/models plus optional /slots and /props from fake GETs.

    Each surface defaults to a miss (404), so a test only lights up the
    surfaces it cares about and the fall-through order stays observable.
    """

    def _serve(models_payload=None, slots=None, props=None):
        async def fake_get(self, url, headers=None, **kw):
            if url.endswith("/models"):
                return _FakeResp(models_payload if models_payload is not None else {"data": []})
            if url == "http://h:8080/slots" and slots is not None:
                return _FakeResp(slots)
            if url == "http://h:8080/props" and props is not None:
                return _FakeResp(props)
            return _missing_resp(url)

        monkeypatch.setattr(cw.httpx.AsyncClient, "get", fake_get)
        cw._router_cache.clear()
        cw._router_cached_at.clear()

    return _serve


@pytest.mark.asyncio
async def test_statusless_entry_meta_n_ctx(router):
    # The live owner shape: flat entry, no status, meta.n_ctx present.
    router(models_payload={"data": [{"id": "m", "meta": {"n_ctx": 262144}}]})
    assert await cw._from_llamacpp_router("http://h:8080/v1", "", "m") == 262144


@pytest.mark.asyncio
async def test_props_fallback_when_entry_has_no_meta(router):
    # Entry with neither status nor meta: /props carries the window.
    router(
        models_payload={"data": [{"id": "m"}]},
        props={"default_generation_settings": {"n_ctx": 131072}},
    )
    assert await cw._from_llamacpp_router("http://h:8080/v1", "", "m") == 131072


@pytest.mark.asyncio
async def test_slots_per_slot_n_ctx_wins_over_meta(router):
    # The #1156 lesson read from the runtime: a server that splits the
    # pool reports the split on /slots; it must win over the entry's
    # meta.n_ctx (no pool-level division double-applied).
    router(
        models_payload={"data": [{"id": "m", "meta": {"n_ctx": 524288}}]},
        slots={"slots": [{"id": 0, "n_ctx": 262144}, {"id": 1, "n_ctx": 262144}]},
    )
    assert await cw._from_llamacpp_router("http://h:8080/v1", "", "m") == 262144


@pytest.mark.asyncio
async def test_slots_url_strips_v1_prefix(monkeypatch):
    # /slots and /props live at the server root, not under /v1: record
    # every URL the probe fetches and assert the server-level ones are
    # root-spelled.
    seen = []

    async def fake_get(self, url, headers=None, **kw):
        seen.append(url)
        if url.endswith("/models"):
            return _FakeResp({"data": [{"id": "m"}]})
        if url == "http://h:8080/slots":
            return _FakeResp({"slots": [{"n_ctx": 65536}]})
        return _missing_resp(url)

    monkeypatch.setattr(cw.httpx.AsyncClient, "get", fake_get)
    cw._router_cache.clear()
    cw._router_cached_at.clear()
    assert cw._slots_url("http://h:8080/v1") == "http://h:8080/slots"
    assert cw._props_url("http://h:8080/v1") == "http://h:8080/props"
    assert await cw._from_llamacpp_router("http://h:8080/v1", "", "m") == 65536
    assert "http://h:8080/slots" in seen


@pytest.mark.asyncio
async def test_all_none_surfaces_stay_none(router):
    # Nothing reports: the probe stays None - the reactive #1191 path
    # keeps its role as backstop, never a guessed default.
    router(models_payload={"data": [{"id": "m"}]})
    assert await cw._from_llamacpp_router("http://h:8080/v1", "", "m") is None


@pytest.mark.asyncio
async def test_garbage_n_ctx_reads_as_unknown(router):
    # Never-guess contract: zero, negative, and garbage all fall through.
    router(
        models_payload={"data": [{"id": "m", "meta": {"n_ctx": "abc"}}]},
        slots={"slots": [{"n_ctx": 0}, {"n_ctx": -5}]},
        props={"default_generation_settings": {"n_ctx": 0}},
    )
    assert await cw._from_llamacpp_router("http://h:8080/v1", "", "m") is None


@pytest.mark.asyncio
async def test_args_path_still_wins_over_slots(router):
    # The launch-args path (#578) is unchanged: when status.args carries
    # --ctx-size, /slots never runs (the split is already applied there).
    router(
        models_payload={
            "data": [
                {
                    "id": "m",
                    "status": {"value": "loaded", "args": ["--ctx-size", "524288", "--parallel", "2"]},
                    "meta": {"n_ctx": 999999},
                }
            ]
        },
        slots={"slots": [{"n_ctx": 777777}]},
    )
    assert await cw._from_llamacpp_router("http://h:8080/v1", "", "m") == 262144


@pytest.mark.asyncio
async def test_get_context_window_end_to_end(router):
    # The full resolution chain on the owner's shape: no override, no
    # ollama (base is not :11434), status-less entry with meta.n_ctx.
    router(models_payload={"data": [{"id": "m", "meta": {"n_ctx": 262144}}]})
    assert await cw.get_context_window("m", {}, api_base="http://h:8080/v1", api_key="") == 262144