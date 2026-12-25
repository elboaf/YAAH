"""_slots_n_ctx must read the router's REAL /slots payload shape (#1336).

The llama.cpp router's /slots endpoint answers with a bare JSON LIST of
slot objects - the same shape slotcache._probe consumes from the same
endpoint (test_slotcache.py: "_slot_payload() is itself a LIST of slots
(the router's /slots shape)"). The #1307 fixture in
test_issue_1307_context_window_statusless_probes.py serves the wrapped
{"slots": [...]} dict shape instead, so the suite stayed green while the
per-slot n_ctx tier was dead against a live router: _slots_n_ctx's
isinstance(payload, dict) guard made a bare list read as a miss, and the
probe fell through to the less-authoritative sources.

The fix accepts both shapes: a list payload iterates directly, the
wrapped dict path is kept for tolerance. These tests pin the bare-list
shape so the two modules' fixture disagreement cannot silently return.
"""
import pytest

from backend.agent import context_window as cw


class _FakeResp:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


def _missing_resp():
    return _FakeResp({"error": "not found"}, status_code=404)


@pytest.fixture
def router(monkeypatch):
    def _serve(models_payload=None, slots=None, props=None):
        async def fake_get(self, url, headers=None, **kw):
            if url.endswith("/models"):
                return _FakeResp(
                    models_payload if models_payload is not None else {"data": []}
                )
            if url == "http://h:8080/slots" and slots is not None:
                return _FakeResp(slots)
            if url == "http://h:8080/props" and props is not None:
                return _FakeResp(props)
            return _missing_resp()

        monkeypatch.setattr(cw.httpx.AsyncClient, "get", fake_get)
        cw._router_cache.clear()
        cw._router_cached_at.clear()

    return _serve


@pytest.mark.asyncio
async def test_slots_bare_list_shape_reads_n_ctx(router):
    # The router's real /slots payload: a bare JSON list (the slotcache
    # shape). The per-slot n_ctx must be read from it directly.
    real_shape = [
        {"id": 0, "n_ctx": 262144, "is_processing": False, "id_task": 7,
         "n_prompt_tokens": 100},
        {"id": 1, "n_ctx": 262144, "is_processing": False, "id_task": 8,
         "n_prompt_tokens": 50000},
    ]
    router(models_payload={"data": [{"id": "m"}]}, slots=real_shape)
    assert await cw._from_llamacpp_router("http://h:8080/v1", "", "m") == 262144


@pytest.mark.asyncio
async def test_slots_bare_list_slot_split_wins(router):
    # The #1156 shape on the real payload: a pool split across slots is
    # reported per-slot on the bare list, and it must outrank meta.n_ctx.
    router(
        models_payload={"data": [{"id": "m", "meta": {"n_ctx": 524288}}]},
        slots=[{"id": 0, "n_ctx": 262144}, {"id": 1, "n_ctx": 262144}],
    )
    assert await cw._from_llamacpp_router("http://h:8080/v1", "", "m") == 262144


@pytest.mark.asyncio
async def test_slots_non_finite_n_ctx_reads_as_miss(router):
    # The #1336 review finding: a bare-list slot whose n_ctx decodes to
    # Infinity (JSON permits it; int(inf) raises OverflowError, which the
    # probe's except tuple never caught) must read as 'unknown' and fall
    # through to the next source - not escape and kill the readout.
    router(
        models_payload={"data": [{"id": "m", "meta": {"n_ctx": 131072}}]},
        slots=[{"id": 0, "n_ctx": float("inf")}],
    )
    assert await cw._from_llamacpp_router("http://h:8080/v1", "", "m") == 131072


@pytest.mark.asyncio
async def test_slots_wrapped_dict_shape_still_tolerated(router):
    # Tolerance path: the wrapped {"slots": [...]} shape the #1307
    # fixture serves keeps working.
    router(
        models_payload={"data": [{"id": "m"}]},
        slots={"slots": [{"id": 0, "n_ctx": 131072}]},
    )
    assert await cw._from_llamacpp_router("http://h:8080/v1", "", "m") == 131072


def test_slots_n_ctx_accepts_both_shapes_and_rejects_garbage():
    assert cw._slots_n_ctx([{"n_ctx": 65536}]) == 65536
    assert cw._slots_n_ctx({"slots": [{"n_ctx": 65536}]}) == 65536
    # A list of non-dicts, a list with no positive n_ctx, non-list/dict
    # payloads: all read as misses, never raise.
    assert cw._slots_n_ctx(["x", 1]) is None
    assert cw._slots_n_ctx([{"n_ctx": 0}, {"n_ctx": -5}]) is None
    assert cw._slots_n_ctx(None) is None
    assert cw._slots_n_ctx("slots") is None
    # A non-finite n_ctx (Infinity/NaN survive JSON parsing as floats;
    # int(inf) raises OverflowError, not ValueError) reads as a miss
    # too - the never-guess contract, not a raise past the probe.
    assert cw._slots_n_ctx([{"n_ctx": float("inf")}]) is None
    assert cw._slots_n_ctx([{"n_ctx": float("nan")}]) is None