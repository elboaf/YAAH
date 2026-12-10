"""Issue #1148: slotcache saves/restores the WRONG slot - hardcoded
slot 0 vs a multi-slot router child (--parallel 2).

The router's /slots returns ALL slots of the loaded child and the
?model= filter does not narrow them; the turn's small auxiliary
completions (title, verifier) park on slot 0 while the conversation
runs on slot 1. The fix targets the conversation's slot: remembered
in-process after each save/restore (trusted while the boot fingerprint
is unchanged), biggest-desk fallback (largest n_prompt_tokens) when the
memory is dead, plus the junk-bin sanity check on restore.

No network: every server touch is faked (same discipline as
test_slotcache.py).
"""

import asyncio
import json

import pytest

from backend.agent import slotcache as sc

# The turn's real tool list (same as test_slotcache.py): the aux
# bootstrap and every gate call carry it.
TOOLS = [{"type": "function", "function": {"name": "bash"}}]

API = "http://h:8080/v1"
PRESET = "x2.m"
SP = "S" * 2000


class _FakeResp:
    """Minimal httpx-response stand-in (the fakes only read status_code
    and .json(); same shape as test_slotcache.py's)."""

    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


# ---------------------------------------------------------------------------
# Pure slot selection
# ---------------------------------------------------------------------------


def test_select_slot_remembered_slot_wins():
    """The in-process memory (the last save/restore's slot) is trusted
    while it is valid - even when another desk is bigger."""
    slots = [
        {"id": 0, "is_processing": False, "id_task": 1, "n_prompt_tokens": 309},
        {"id": 1, "is_processing": False, "id_task": 2, "n_prompt_tokens": 55936},
    ]
    state = {"boot": "bootA", "slot": 0}
    assert sc._select_slot(slots, state, "bootA")["id"] == 0


def test_select_slot_boot_mismatch_falls_back_to_biggest():
    """A child swap invalidates the memory: the record's boot no longer
    matches the current child, so biggest-desk wins."""
    slots = [
        {"id": 0, "is_processing": False, "id_task": 1, "n_prompt_tokens": 309},
        {"id": 1, "is_processing": False, "id_task": 2, "n_prompt_tokens": 55936},
    ]
    state = {"boot": "OLD-BOOT", "slot": 0}
    assert sc._select_slot(slots, state)["id"] == 1


def test_select_slot_remembered_slot_gone_or_busy_falls_back():
    """The remembered slot missing from the snapshot (child re-spawned
    with fewer slots) or mid-task degrades to biggest-desk, never to a
    dead target."""
    slots = [
        {"id": 0, "is_processing": False, "id_task": 1, "n_prompt_tokens": 309},
        {"id": 1, "is_processing": True, "id_task": 2, "n_prompt_tokens": 55936},
    ]
    # Remembered slot 1 is busy -> only idle slot 0 remains.
    assert sc._select_slot(slots, {"boot": "b", "slot": 1})["id"] == 0
    # Remembered slot 7 does not exist -> biggest idle desk.
    assert sc._select_slot(slots, {"boot": "b", "slot": 7})["id"] == 0


def test_select_slot_all_busy_returns_none():
    """Every slot mid-task: no safe target - the caller degrades."""
    slots = [
        {"id": 0, "is_processing": True, "id_task": 1, "n_prompt_tokens": 309},
        {"id": 1, "is_processing": True, "id_task": 2, "n_prompt_tokens": 55936},
    ]
    assert sc._select_slot(slots, None) is None
    assert sc._select_slot(slots, {"boot": "b", "slot": 0}) is None


# ---------------------------------------------------------------------------
# Junk-bin sanity check (decide, pure)
# ---------------------------------------------------------------------------


def _led(*bins):
    return {"bins": list(bins)}


BASE = {
    "file": "sys-x.bin",
    "kind": "base",
    "n_tokens": 90,
    "n_written": 900,
    "boot": "bootA",
    "id_task_at_save": 6,
    "prompt_key": "sys-x.bin",
    "ts": 1,
}


def test_decide_drops_junk_conv_bin_matching_base_size():
    """A conv bin banked at the BASE's token size is the hardcoding
    bug's signature (the saved slot held the aux leftovers). It must
    never be offered for restore - the gate falls back to the BASE."""
    conv = dict(BASE, file="conv-42.bin", kind="turn", n_tokens=90,
                conversation_id=42, prompt_key="sys-x.bin")
    d = sc.decide(
        {"id_task": 99, "n_prompt_tokens": 55000},
        None, "bootA", _led(dict(BASE), conv), 42, False, "sys-x.bin",
    )
    assert d["action"] == "restore"
    assert d["bin"] == "sys-x.bin"  # base-fallback, NOT the junk conv bin


def test_decide_keeps_legit_conv_bin():
    """A size-distinct conv bin is a real checkpoint and restores."""
    conv = dict(BASE, file="conv-42.bin", kind="turn", n_tokens=55000,
                conversation_id=42, prompt_key="sys-x.bin")
    d = sc.decide(
        {"id_task": 99, "n_prompt_tokens": 55000},
        None, "bootA", _led(dict(BASE), conv), 42, False, "sys-x.bin",
    )
    assert d["action"] == "restore"
    assert d["bin"] == "conv-42.bin"


# ---------------------------------------------------------------------------
# Fixtures (same shape as test_slotcache.py)
# ---------------------------------------------------------------------------


def _models_payload(args=None):
    return {
        "data": [
            {
                "id": "x2.m",
                "status": {"value": "loaded", "args": args or ["--port", "1"]},
            }
        ]
    }


def _slot_payload(id_task=5, n_prompt=1000):
    return [{"id": 0, "is_processing": False, "id_task": id_task,
             "n_prompt_tokens": n_prompt}]


def _multi_slot_payload(id_task=5, n_prompts=(309, 55936)):
    """#1148 live shape: slot 0 holds the aux leftovers (309 tokens),
    slot 1 holds the conversation (55936)."""
    return [
        {"id": i, "is_processing": False, "id_task": id_task,
         "n_prompt_tokens": n}
        for i, n in enumerate(n_prompts)
    ]


class _Router:
    """Scriptable stand-in for the router: serves canned slot snapshots,
    records every action POST (url + filename), bumps every slot's
    id_task on each action."""

    def __init__(self):
        self.models = _models_payload()
        self.slot = _slot_payload()
        self.gets: list[str] = []
        self.posts: list[tuple[str, str]] = []
        self.n_saved = 120

    async def get(self, url, **kw):
        self.gets.append(url)
        if "/v1/models" in url:
            return _FakeResp(200, self.models)
        if "/slots?" in url:
            return _FakeResp(200, self.slot)
        return _FakeResp(404)

    async def post(self, url, json=None, **kw):
        fname = (json or {}).get("filename", "")
        self.posts.append((url, fname))
        self.slot = [
            dict(s, id_task=(s.get("id_task") or 0) + 1) for s in self.slot
        ]
        return _FakeResp(200, {"id_slot": 0, "n_saved": self.n_saved,
                               "n_written": 4096})

    def install(self, monkeypatch):
        async def _get(base, path, timeout):
            resp = await self.get(f"{base}{path}")
            if resp.status_code != 200:
                raise sc._Degraded(f"HTTP {resp.status_code} for {path}")
            return resp.json()

        async def _post(base, id_slot, action, model, filename=""):
            resp = await self.post(
                f"{base}/slots/{id_slot}?action={action}",
                json={"model": model, "filename": filename},
            )
            if resp.status_code != 200:
                raise sc._Degraded(f"HTTP {resp.status_code} for {action}")
            return resp.json()

        monkeypatch.setattr(sc, "_get_json", _get)
        monkeypatch.setattr(sc, "_post_action", _post)


@pytest.fixture
def clean_env(monkeypatch):
    sc.reset_state()
    yield
    sc.reset_state()


@pytest.fixture
def router_cfg(monkeypatch):
    cfg = {
        "api_base": API,
        "api_key": "",
        "model": PRESET,
        "reasoning_effort": "",
        "active_provider": "llamacpp",
        "providers": {
            "llamacpp": {"api_base": API, "api_key": "", "model": PRESET}
        },
    }
    monkeypatch.setattr("backend.agent.config.load_config", lambda: cfg)
    monkeypatch.setattr("backend.agent.model_client.load_config", lambda: cfg)


def _fake_chat(monkeypatch, calls: list):
    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        calls.append({"messages": messages, "tools": tools})
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)


def _actions(posts):
    return [u.rsplit("action=", 1)[1] for u, _ in posts]


def _slots_of(posts):
    return sorted({u.split("/slots/")[1].split("?")[0] for u, _ in posts})


# ---------------------------------------------------------------------------
# End-to-end: the conversation's slot is targeted, not slot 0
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gate_and_flush_target_conversation_slot(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 THE fix: on a --parallel 2 child the conversation lives on
    the biggest desk (slot 1, 55936 tokens) while slot 0 holds the aux
    leftovers (309). The bootstrap's BASE save, the erase/restore, and
    the turn-end conv save must ALL target slot 1 - and the slot memory
    must carry across the gate -> flush boundary."""
    router = _Router()
    router.slot = _multi_slot_payload()
    router.n_saved = 900  # a BASE-sized save, distinct from the conv bin's
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    chats: list = []
    _fake_chat(monkeypatch, chats)

    # Turn 1: new conversation, no bins -> bootstrap the BASE.
    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt=SP, tools=TOOLS,
    )
    assert chats, "the bootstrap aux prefill must have run"
    saves = [f for u, f in router.posts if "action=save" in u]
    assert saves, "the BASE save must have run"
    assert _slots_of(router.posts) == ["1"], (
        f"every action must target the conversation's slot, got {router.posts}"
    )
    key = sc._state_key(API.rstrip("/"), PRESET)
    assert sc._SLOT_STATE[key]["slot"] == 1, (
        "the save must re-anchor the slot memory on the conversation's desk"
    )

    # Turn 2: the conversation's bin exists -> erase + restore, still
    # slot 1, even though the memory now says 1 and slot 0 is smaller.
    router.posts.clear()
    router.slot = _multi_slot_payload()  # fresh id_tasks for the turn
    sc.reset_state()  # worker restart: memory dead, biggest-desk fallback
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    sc._write_ledger(
        API.rstrip("/"), PRESET,
        {"bins": [
            dict(BASE, file=base_name, prompt_key=base_name, n_tokens=900),
            dict(BASE, file="conv-42.bin", kind="turn", prompt_key=base_name,
                 n_tokens=55000, conversation_id=42),
        ]},
    )
    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    assert _actions(router.posts) == ["erase", "restore"]
    assert _slots_of(router.posts) == ["1"]
    assert router.posts[-1][1] == "conv-42.bin"
    assert sc._SLOT_STATE[key]["slot"] == 1

    # Turn-end flush: the conv save targets slot 1 too.
    router.posts.clear()
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt=SP, tools=TOOLS,
    )
    assert ("http://h:8080/slots/1?action=save", "conv-42.bin") in router.posts
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    assert any(
        b["file"] == "conv-42.bin" and b["id_task_at_save"] is not None
        for b in ledger["bins"]
    )


@pytest.mark.asyncio
async def test_biggest_desk_fallback_when_memory_dead(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """No in-process memory (worker restart): the probe falls back to
    biggest-desk - the conversation's slot - instead of snapshot[0]."""
    router = _Router()
    router.slot = _multi_slot_payload()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    chats: list = []
    _fake_chat(monkeypatch, chats)
    assert sc._SLOT_STATE == {}  # memory dead

    await sc.gate(
        model="", effort="", conversation_id=7,
        is_new_conversation=True, system_prompt=SP, tools=TOOLS,
    )
    assert _slots_of(router.posts) == ["1"], (
        "the bootstrap save must target the biggest desk, not slot 0"
    )


@pytest.mark.asyncio
async def test_junk_conv_bin_not_restored_falls_back_to_base(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """End-to-end junk guard: a conv bin banked at the BASE's token size
    (the hardcoding bug's signature) is never restored - the gate falls
    back to the BASE, and no conv restore is attempted."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    chats: list = []
    _fake_chat(monkeypatch, chats)
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    sc._write_ledger(
        API.rstrip("/"), PRESET,
        {"bins": [
            dict(BASE, file=base_name, prompt_key=base_name, n_tokens=309),
            dict(BASE, file="conv-43.bin", kind="turn", prompt_key=base_name,
                 n_tokens=309, conversation_id=43),  # junk: base-sized
        ]},
    )
    sc.reset_state()  # cold gate: no record, so the junk guard is exercised

    await sc.gate(
        model="", effort="", conversation_id=43,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    restores = [(u, f) for u, f in router.posts if "action=restore" in u]
    assert restores and restores[0][1] == base_name, (
        "the junk conv bin must not be a restore candidate"
    )
    assert chats == []  # no aux prefill: the BASE fallback sufficed


@pytest.mark.asyncio
async def test_flush_growth_baseline_follows_slot_observation(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 growth-gate integrity: the ledger's conv entry says 100
    tokens but the conversation's slot observes 55000 (the entry is
    stale - the bin was banked under the old hardcoding). The growth
    baseline must be the SLOT's observation, so the save is NOT skipped
    on a fake small growth."""
    router = _Router()
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55000))
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    sc._write_ledger(
        API.rstrip("/"), PRESET,
        {"bins": [dict(BASE, file=base_name, prompt_key=base_name)]},
    )
    # Gate establishes the record for this conversation.
    _fake_chat(monkeypatch, [])
    await sc.gate(
        model="", effort="", conversation_id=44,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    # A stale conv entry at the BASE's size (junk) + a stale growth
    # baseline: measured 600 vs recorded 100 grows 500 (< 512) - the
    # stale baseline would SKIP the save. The slot observes 55000, so
    # the baseline becomes 55000, growth is negative (compaction shape)
    # and the save runs (conservative direction).
    sc._write_ledger(
        API.rstrip("/"), PRESET,
        {"bins": [
            dict(BASE, file=base_name, prompt_key=base_name),
            dict(BASE, file="conv-44.bin", kind="turn", prompt_key=base_name,
                 n_tokens=100, conversation_id=44),
        ]},
    )
    router.posts.clear()
    await sc.flush(
        model="", effort="", conversation_id=44, system_prompt=SP,
        usage={"prompt_tokens": 600}, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves and saves[0][1] == "conv-44.bin", (
        "the stale ledger baseline must not suppress the save when the "
        "slot observes a far bigger conversation"
    )
    assert saves[0][0].startswith("http://h:8080/slots/1?")