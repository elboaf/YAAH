"""Context-window resolution (#578, #950, #1156).

#1156 regression: a llama.cpp router serving --ctx-size 524288 --parallel 2
must report the PER-SLOT window (262144), not the total pool. The router
splits --ctx-size across its parallel slots, so a single request runs in a
slot with n_ctx = ctx-size / parallel; the compaction trigger and the UI bar
computed from the total pool fire after the session is already dead.
"""
import pytest

from backend.agent import context_window as cw


def _entry(args=None, preset=None, model="m"):
    return {
        "id": model,
        "status": {"value": "loaded", "args": args or [], "preset": preset},
    }


class _FakeResp:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200

    def json(self):
        return self._payload


@pytest.fixture
def router(monkeypatch):
    """Serve one catalog entry from a fake GET /v1/models."""

    def _serve(entry):
        async def fake_get(self, url, headers=None, **kw):
            return _FakeResp({"data": [entry]})

        monkeypatch.setattr(cw.httpx.AsyncClient, "get", fake_get)
        cw._router_cache.clear()
        cw._router_cached_at.clear()

    return _serve


@pytest.mark.asyncio
async def test_router_divides_ctx_size_by_parallel(router):
    # The live owner-server shape: 512k total pool, 2 slots -> 256k request.
    router(
        _entry(
            args=[
                "--ctx-size",
                "524288",
                "--parallel",
                "2",
                "--flash-attn",
                "on",
            ]
        )
    )
    assert await cw._from_llamacpp_router("http://h:8080/v1", "", "m") == 262144


@pytest.mark.asyncio
async def test_router_without_parallel_returns_raw_ctx_size(router):
    # A server without --parallel runs a single slot: raw value stays correct.
    router(_entry(args=["--ctx-size", "131072"]))
    assert await cw._from_llamacpp_router("http://h:8080/v1", "", "m") == 131072


@pytest.mark.asyncio
async def test_router_parallel_from_preset_only(router):
    # Preset-body shape (ini lines): parallel = 2 halves the pool.
    router(
        _entry(
            args=[],
            preset="[m]\nctx-size = 524288\nparallel = 2\n",
        )
    )
    assert await cw._from_llamacpp_router("http://h:8080/v1", "", "m") == 262144


@pytest.mark.asyncio
async def test_router_prefers_argv_parallel_over_preset(router):
    # argv wins when both carry a value (argv is the live launch state).
    router(
        _entry(
            args=["--ctx-size", "262144", "--parallel", "4"],
            preset="ctx-size = 524288\nparallel = 2\n",
        )
    )
    assert await cw._from_llamacpp_router("http://h:8080/v1", "", "m") == 65536


@pytest.mark.asyncio
async def test_router_explicit_argv_parallel_1_wins_over_preset(router):
    # #1157 review: an explicit --parallel 1 in argv is a valid slot count
    # and must NOT be overridden by a preset's parallel = 2 — the raw
    # --ctx-size is the per-request window.
    router(
        _entry(
            args=["--ctx-size", "262144", "--parallel", "1"],
            preset="ctx-size = 524288\nparallel = 2\n",
        )
    )
    assert await cw._from_llamacpp_router("http://h:8080/v1", "", "m") == 262144


@pytest.mark.asyncio
async def test_router_glued_parallel_flag(router):
    # --parallel=4 glue shape must parse too.
    router(_entry(args=["--ctx-size=262144", "--parallel=4"]))
    assert await cw._from_llamacpp_router("http://h:8080/v1", "", "m") == 65536


@pytest.mark.asyncio
async def test_router_invalid_parallel_falls_back_to_one(router):
    # A garbage --parallel value is 'no applicable value': argv says None,
    # the preset has none either, single-slot default stands.
    router(_entry(args=["--ctx-size", "65536", "--parallel", "abc"]))
    assert await cw._from_llamacpp_router("http://h:8080/v1", "", "m") == 65536


@pytest.mark.asyncio
async def test_router_tiny_pool_over_many_slots_stays_positive(router):
    # Floor-division, minimum 1: never zero, never negative.
    router(_entry(args=["--ctx-size", "3", "--parallel", "4"]))
    assert await cw._from_llamacpp_router("http://h:8080/v1", "", "m") == 1


def test_per_slot_ctx_helper():
    assert cw._per_slot_ctx(524288, 2) == 262144
    assert cw._per_slot_ctx(524288, 1) == 524288
    assert cw._per_slot_ctx(0, 2) == 0
    assert cw._per_slot_ctx(3, 4) == 1
    assert cw._per_slot_ctx(524288, 0) == 524288  # invalid parallel -> single slot


def test_parallel_from_argv_helper():
    assert cw._parallel_from_argv(["--parallel", "2"]) == 2
    assert cw._parallel_from_argv(["--parallel=3"]) == 3
    assert cw._parallel_from_argv(["--parallel", "1"]) == 1  # explicit 1 is a value
    assert cw._parallel_from_argv(["--parallel"]) is None  # dangling flag
    assert cw._parallel_from_argv(["--ctx-size", "100"]) is None  # absent
    assert cw._parallel_from_argv(["--parallel", "abc"]) is None  # invalid
    assert cw._parallel_from_argv(None) is None


def test_parallel_from_ini_helper():
    assert cw._parallel_from_ini("parallel = 2\n") == 2
    assert cw._parallel_from_ini("parallel=8") == 8
    assert cw._parallel_from_ini("-parallel = 4") == 4  # dashed key accepted
    assert cw._parallel_from_ini("parallel = 1") == 1  # explicit 1 is a value
    assert cw._parallel_from_ini("ctx-size = 1") is None  # absent
    assert cw._parallel_from_ini(None) is None
    assert cw._parallel_from_ini("parallel = abc") is None  # invalid