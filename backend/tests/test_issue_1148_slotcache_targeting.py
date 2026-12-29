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
    # Round 10 (CodeRabbit #1447): the post-redesign BASE shape carries
    # the post-save attribution receipt - restore eligibility requires
    # ``attrib.verified`` (#1447 review round 10).
    "attrib": {"id_task": 6, "n_tokens": 90, "verified": True, "ts": 1},
    "ts": 1,
}


# Issue #1179: a replayed history + the chain fields a flush would have
# recorded for it, so a conv entry can pass the content check.
def _hist(n=8):
    return [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i} " * 20}
        for i in range(n)
    ]


CHAIN = dict(zip(("chain_key", "chain_len"), sc.chain_key_of(_hist(8))))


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
    """A size-distinct conv bin with a recorded chain (#1179) matching
    the replay is a real checkpoint and restores."""
    conv = dict(BASE, file="conv-42.bin", kind="turn", n_tokens=55000,
                conversation_id=42, prompt_key="sys-x.bin", **CHAIN)
    d = sc.decide(
        {"id_task": 99, "n_prompt_tokens": 55000},
        None, "bootA", _led(dict(BASE), conv), 42, False, "sys-x.bin",
        history=_hist(8),
    )
    assert d["action"] == "restore"
    assert d["bin"] == "conv-42.bin"


def _seed_record(tmp_path, conversation_id, slot_id, boot=None, ts=1,
                 prompt_key=None, id_task_at_save=5):
    """Seed the ledger with a #971 post-task record for THIS
    conversation on ``slot_id`` - the corroboration the no-memory
    bootstrap attribution requires (round 7). Round 8: the record
    defaults to the CURRENT prompt head (a real same-tool-set record);
    ``prompt_key="sys-x.bin"`` seeds a STALE-tool-set anchor (the
    finding-2 shape) and ``id_task_at_save`` overrides the anchor's
    task id."""
    if boot is None:
        boot = _test_boot()
    if prompt_key is None:
        prompt_key = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    ledger_path = tmp_path / "led.json"
    ledger_path.write_text(
        json.dumps({"bins": [{
            "file": sc.conv_bin_name(conversation_id), "kind": "turn",
            "n_tokens": 900, "n_written": 900, "boot": boot,
            "id_task_at_save": id_task_at_save,
            "conversation_id": conversation_id,
            "prompt_key": prompt_key, "slot_target": slot_id, "ts": ts,
        }]}),
        encoding="utf-8",
    )

# ---------------------------------------------------------------------------
# Fixtures (same shape as test_slotcache.py)
# ---------------------------------------------------------------------------


def _models_payload(args=None):
    # Round 7: the seeded ledger records must carry THIS fingerprint,
    # so the fixture's default args are part of the test contract.
    return {
        "data": [
            {
                "id": "x2.m",
                "status": {"value": "loaded", "args": args or ["--port", "1"]},
            }
        ]
    }


def _test_boot():
    """The boot fingerprint the router_cfg fixture's models serve."""
    return sc.boot_fingerprint(_models_payload()["data"][0])


def _slot_payload(id_task=5, n_prompt=1000):
    return [{"id": 0, "is_processing": False, "id_task": id_task,
             "n_prompt_tokens": n_prompt}]


def _multi_slot_payload(id_task=5, n_prompts=(309, 55936),
                        id_tasks=None):
    """#1148 live shape: slot 0 holds the aux leftovers (309 tokens),
    slot 1 holds the conversation (55936). ``id_tasks`` overrides the
    per-slot task ids (a sibling bootstrap moves ONE desk's id_task
    while the other keeps its anchor - review round 5)."""
    tasks = id_tasks if id_tasks is not None else [id_task] * len(n_prompts)
    return [
        {"id": i, "is_processing": False, "id_task": tasks[i],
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
        # The router bumps ONLY the targeted slot's id_task: a uniform
        # bump would fabricate sibling activity the router does not
        # produce (and the attribution reads size changes).
        target = int(url.split("/slots/")[1].split("?")[0])
        self.slot = [
            dict(s, id_task=(s.get("id_task") or 0) + 1)
            if s.get("id") == target else dict(s)
            for s in self.slot
        ]
        return _FakeResp(200, {"id_slot": target, "n_saved": self.n_saved,
                               "n_written": 4096})

    def install(self, monkeypatch):
        async def _get(base, path, timeout, api_key=None):
            resp = await self.get(f"{base}{path}")
            if resp.status_code != 200:
                raise sc._Degraded(f"HTTP {resp.status_code} for {path}")
            return resp.json()

        async def _post(base, id_slot, action, model, filename="", api_key=None):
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
    # Round 7: the no-memory bootstrap attribution needs a #971 record
    # corroborating the desk - seed one for conv 42 on slot 1.
    _seed_record(tmp_path, 42, 1)
    chats: list = []

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        # The prefill lands on the biggest desk (slot 1): its context
        # is REPLACED at prefill size - the single attributable
        # landing. Slot 0 keeps its leftovers untouched.
                # Round 14: the prefill's landing desk keeps its task id
        # (a uniform bump would fabricate sibling activity); the
        # anchor must hold across the window for the save.
        router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 800))
        chats.append({"messages": messages, "tools": tools})

    monkeypatch.setattr("backend.agent.model_client.chat", chat)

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
    # #1179: the seeded conv entry carries the chain recorded over the
    # turn's replayed history, and the gate verifies against the same
    # replay.
    router.posts.clear()
    router.slot = _multi_slot_payload()  # fresh id_tasks for the turn
    sc.reset_state()  # worker restart: memory dead, biggest-desk fallback
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    turn_history = _hist(8)
    chain = dict(zip(("chain_key", "chain_len"), sc.chain_key_of(turn_history)))
    sc._write_ledger(
        API.rstrip("/"), PRESET,
        {"bins": [
            dict(BASE, file=base_name, prompt_key=base_name, n_tokens=900),
            dict(BASE, file="conv-42.bin", kind="turn", prompt_key=base_name,
                 n_tokens=55000, conversation_id=42, **chain),
        ]},
    )
    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
        history=turn_history,
    )
    assert _actions(router.posts) == ["erase", "restore"]
    assert _slots_of(router.posts) == ["1"]
    assert router.posts[-1][1] == "conv-42.bin"
    assert sc._SLOT_STATE[key]["slot"] == 1

    # Turn-end flush: the conv save targets slot 1 too.
    router.posts.clear()
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt=SP, tools=TOOLS, history=turn_history,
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
    # Round 7: seed the #971 record corroborating the biggest desk.
    _seed_record(tmp_path, 7, 1)
    chats: list = []

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        # The prefill lands ON the biggest desk (slot 1): its context
        # is REPLACED at prefill size - the single attributable landing.
        # Slot 0 keeps its leftovers untouched.
                # Round 14: anchor task id holds across the window.
        router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 800))
        chats.append({"messages": messages, "tools": tools})

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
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

# ---------------------------------------------------------------------------
# Review round 2: ordering, soft size check, observed bootstrap slot,
# forced save on unreliable baseline, same-desk task record
# ---------------------------------------------------------------------------


def test_decide_rejects_conv_bin_far_below_observed_size():
    """#1148 review round 2 (soft half): a conv bin far below the
    conversation's last-known size is aux leftovers even when its size
    differs from the BASE's. The gate must fall back to the BASE.
    A legitimate SMALL conversation (bin matches what the slot observes)
    stays eligible. (#1179: every eligible entry here carries its chain
    so the content check is not the thing under test.)"""
    base = dict(BASE, n_tokens=900)
    hist = _hist(8)
    chain = dict(zip(("chain_key", "chain_len"), sc.chain_key_of(hist)))
    # Junk shape from the review: BASE 900, conv bin 309, slot observes
    # 55936 -> 309 < 55936/4 -> reject.
    junk = dict(base, file="conv-50.bin", kind="turn", n_tokens=309,
                conversation_id=50, prompt_key="sys-x.bin", **chain)
    d = sc.decide(
        {"id_task": 99, "n_prompt_tokens": 55936},
        None, "bootA", _led(base, junk), 50, False, "sys-x.bin",
        history=hist,
    )
    assert d["action"] == "restore" and d["bin"] == "sys-x.bin"
    # Legit small conversation: bin 309, slot observes 400 -> keep.
    small = dict(base, file="conv-51.bin", kind="turn", n_tokens=309,
                 conversation_id=51, prompt_key="sys-x.bin", **chain)
    d = sc.decide(
        {"id_task": 99, "n_prompt_tokens": 400},
        None, "bootA", _led(base, small), 51, False, "sys-x.bin",
        history=hist,
    )
    assert d["action"] == "restore" and d["bin"] == "conv-51.bin"
    # No observation (slot size unknown): the soft check stays silent.
    d = sc.decide(
        {"id_task": 99},
        None, "bootA", _led(base, junk), 50, False, "sys-x.bin",
        history=hist,
    )
    assert d["action"] == "restore" and d["bin"] == "conv-50.bin"


@pytest.mark.asyncio
async def test_bootstrap_saves_the_observed_slot_not_the_pre_call_guess(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 2: the aux bootstrap prefill can park on a
    DIFFERENT slot than the pre-call probe selected. The BASE save must
    target the slot observed AFTER the call, not the guess."""
    router = _Router()
    # Pre-call: biggest desk is slot 1 (55936) - the probe selects it.
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    # Round 7: seed the #971 record corroborating slot 0 (the landing).
    _seed_record(tmp_path, 60, 0)

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        # The router parked the prefill on slot 0: slot 0's context is
        # REPLACED at prefill size (the bootstrap's landing), while
        # slot 1 keeps the old conversation untouched. The save must
        # follow the attributable landing, not the untouched big desk.
                # Round 14: anchor task id holds across the window.
        router.slot = _multi_slot_payload(id_task=5, n_prompts=(800, 309))
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    await sc.gate(
        model="", effort="", conversation_id=60,
        is_new_conversation=True, system_prompt=SP, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves, "the BASE save must have run"
    assert saves[0][0].startswith("http://h:8080/slots/0?"), (
        f"the BASE must be saved from the OBSERVED slot, got {saves[0][0]}"
    )


@pytest.mark.asyncio
async def test_flush_forces_save_when_baseline_unreliable(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 2: the ledger's conv entry says 6000 but the
    slot observes 5000 (the bin is AHEAD of what the slot holds). The
    dangerous shape: measured against the record the growth is negative
    or zero and the skip guard would keep the stale bin forever while
    later turns repeat the trick. The disagreement forces the save."""
    router = _Router()
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 5000))
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    # Round 7: seed the #971 record corroborating the bootstrap landing
    # (slot 1); the test's own bins overwrite it right after the gate.
    _seed_record(tmp_path, 61, 1)
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    bins = {
        "bins": [
            dict(BASE, file=base_name, prompt_key=base_name),
            dict(BASE, file="conv-61.bin", kind="turn", prompt_key=base_name,
                 n_tokens=6000, conversation_id=61),
        ]
    }
    # Establish the record for this conversation (gate). The bootstrap
    # prefill replaces the biggest desk at prefill size - the single
    # attributable landing. The flush test below is about the baseline,
    # not the attribution.
    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        router.slot = _multi_slot_payload(id_task=6, n_prompts=(309, 800))
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    await sc.gate(
        model="", effort="", conversation_id=61,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    sc._write_ledger(API.rstrip("/"), PRESET, bins)
    router.posts.clear()
    # The turn's last call observed 6000 - the SAME number the ledger
    # recorded: against the record the growth is 0 (< 512, would skip),
    # but the slot observes 5000 - the baseline is unreliable, so the
    # save is forced.
    await sc.flush(
        model="", effort="", conversation_id=61, system_prompt=SP,
        usage={"prompt_tokens": 6000}, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves and saves[0][1] == "conv-61.bin", (
        "an unreliable baseline (ledger vs slot disagreement) must force "
        "the save instead of comparing the prompt with itself"
    )


@pytest.mark.asyncio
async def test_record_post_task_never_mixes_slots(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 2: when the explicit slot_target went busy and
    the re-probe fell back to another desk, the record must NOT publish
    the fallback slot's id_task under the target's id. Either the
    target is observed (record follows it) or the prior record stays."""
    router = _Router()
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    key = sc._state_key(API.rstrip("/"), PRESET)
    # Prior record: the conversation owns slot 1.
    sc._SLOT_STATE[key] = {"boot": "bootX", "conversation_id": 62,
                           "id_task": 7, "prompt_key": "pk", "slot": 1}
    # The re-probe sees slot 1 BUSY: _select_slot falls back to slot 0.
    router.slot = [
        {"id": 0, "is_processing": False, "id_task": 11, "n_prompt_tokens": 309},
        {"id": 1, "is_processing": True, "id_task": 8, "n_prompt_tokens": 55936},
    ]
    rec = await sc._record_post_task(
        API.rstrip("/"), PRESET, 62, "pk", slot_target=1,
    )
    assert rec is None, "the target slot is not observable - keep the prior record"
    assert sc._SLOT_STATE[key]["id_task"] == 7, (
        "the record must not publish another desk's id_task"
    )
    # Same-desk case: the target IS in the snapshot -> record follows it.
    # (The prior record's boot must match the snapshot's child, or the
    # child-change invalidation fires first - that is #971's rule.)
    models = router.models["data"][0]
    sc._SLOT_STATE[key]["boot"] = sc.boot_fingerprint(models)
    router.slot = _multi_slot_payload(id_task=9, n_prompts=(309, 55936))
    rec = await sc._record_post_task(
        API.rstrip("/"), PRESET, 62, "pk", slot_target=1,
    )
    assert rec is not None
    assert rec["slot"] == 1 and rec["id_task"] == 9


@pytest.mark.asyncio
async def test_flush_save_precedes_aux_completions(
    tmp_path, monkeypatch,
):
    """#1148 review round 2 (loop.py ordering): the turn-end checkpoint
    must run BEFORE the verifier and the title call - a remembered slot
    id does not preserve its contents, so an aux completion that reuses
    the conversation's slot would corrupt a save made after it."""
    import json as _json

    from backend.agent import loop
    from backend.db.database import create_conversation, update_conversation

    class FakeStream:
        """Async iterator over preset stream events."""

        def __init__(self, events):
            self._events = list(events)

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._events:
                raise StopAsyncIteration
            return self._events.pop(0)

    async def collect(agent_gen):
        out = []
        async for e in agent_gen:
            out.append(_json.loads(e))
        return out

    cid = await create_conversation("ordering check")
    await update_conversation(cid, session_goal="do the thing")
    # A real (non-"New chat") title makes the title path skip the model
    # call; patch the meta read so the ordering test observes the title
    # step's call site deterministically.
    _real_meta = loop.get_conversation_meta

    async def _meta_with_title(conversation_id):
        meta = dict(await _real_meta(conversation_id) or {})
        meta["title"] = "Fix bug A"
        return meta

    monkeypatch.setattr(loop, "get_conversation_meta", _meta_with_title)
    ws = str(tmp_path)

    order: list[str] = []

    async def fake_flush(**kwargs):
        order.append("flush")

    async def fake_verifier(*a, **k):
        order.append("verifier")
        return {"passed": True, "error": None, "usage": None}

    monkeypatch.setattr(loop.slotcache, "flush", fake_flush)
    monkeypatch.setattr(loop.verify, "run_completion_verifier", fake_verifier)

    async def fake_chat(messages, tools=None, stream=True, model="",
                        effort=None, max_tokens=None):
        if not stream:
            order.append("title")
            return {"choices": [{"message": {"content": "Order Check"}}]}
        return FakeStream(
            [{"type": "content", "text": "Done"}, {"type": "finish"}]
        )

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)

    events = await collect(loop.run_agent(cid, "Fix bug A", ws))
    assert [e["type"] for e in events].count("done") == 1
    assert order == ["flush", "verifier", "title"], (
        f"the checkpoint must precede the aux completions, got {order}"
    )


# ---------------------------------------------------------------------------
# Review round 3: bootstrap slot attribution from observable evidence
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bootstrap_saves_the_small_changed_slot_not_the_big_untouched(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 3: the bootstrap prefill parks on a SMALL desk
    while a bigger, UNTOUCHED desk sits idle. The old code's re-probe
    fell back to biggest-desk and would have saved the wrong one; the
    save must instead target the single desk whose size CHANGED to a
    prefill-sized context (attributable growth)."""
    router = _Router()
    # Pre-call: no memory, slot 1 is the biggest desk (55936) - the
    # pre-call probe selects it, but the router may park the prefill
    # anywhere.
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    router.n_saved = 900  # a BASE-sized save
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    # Round 7: seed the #971 record corroborating slot 0 (the landing).
    _seed_record(tmp_path, 70, 0)

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        # The router parked the prefill on slot 0: slot 0 grows to the
        # system prompt's size, slot 1 (the conversation) is UNCHANGED.
                # Round 14: anchor task id holds across the window.
        router.slot = _multi_slot_payload(id_task=5, n_prompts=(800, 55936))
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    await sc.gate(
        model="", effort="", conversation_id=70,
        is_new_conversation=True, system_prompt=SP, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves, "the BASE save must have run"
    assert saves[0][0].startswith("http://h:8080/slots/0?"), (
        f"the BASE must be saved from the changed prefill-sized desk, "
        f"not the untouched biggest desk - got {saves[0][0]}"
    )
    # The save is a BASE-sized one: the untouched 55936 desk was not
    # saved as the BASE.
    assert saves[0][1].startswith("sys-"), f"expected a BASE bin, got {saves[0][1]}"


@pytest.mark.asyncio
async def test_bootstrap_prefix_match_saves_tracked_slot(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 3: the router's prefix-match shortcut - the
    bootstrap prefill matched the content the tracked desk already
    holds, so NO desk's size changed across the call. Round 4 tightened
    the attribution: the memory alone is not enough, the #971 post-task
    record must corroborate it (the conversation's id_task pinned on
    that desk, unmoved across the call) - with the anchor in place the
    save targets the tracked slot."""
    router = _Router()
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    key = sc._state_key(API.rstrip("/"), PRESET)
    models = router.models["data"][0]
    # Trusted memory: the conversation owns slot 1 under THIS child.
    sc._SLOT_STATE[key] = {"boot": sc.boot_fingerprint(models),
                           "conversation_id": 71, "id_task": 5,
                           "prompt_key": None, "slot": 1}

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        # The prefill matched the tracked desk's existing content:
        # NO desk changes size across the call.
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    await sc.gate(
        model="", effort="", conversation_id=71,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves and saves[0][0].startswith("http://h:8080/slots/1?"), (
        f"the tracked desk holds the conversation - the save must "
        f"target it, got {saves}"
    )


@pytest.mark.asyncio
async def test_bootstrap_skips_save_when_prefill_landed_elsewhere(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 3: the tracked desk is unchanged but ANOTHER
    desk's context changed - the prefill landed elsewhere and the
    memory cannot tell which desk holds it now. Attribution is
    uncertain and the save must be SKIPPED."""
    router = _Router()
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    key = sc._state_key(API.rstrip("/"), PRESET)
    models = router.models["data"][0]
    # Trusted memory: the conversation owns slot 1 under THIS child.
    sc._SLOT_STATE[key] = {"boot": sc.boot_fingerprint(models),
                           "conversation_id": 75, "id_task": 5,
                           "prompt_key": None, "slot": 1}

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        # The tracked desk (slot 1) is UNCHANGED; slot 0 changed to a
        # prefill size - the prefill landed on the untracked desk.
        router.slot = _multi_slot_payload(id_task=6, n_prompts=(800, 55936))
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    await sc.gate(
        model="", effort="", conversation_id=75,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves == [], (
        f"the prefill changed an untracked desk - attribution is "
        f"uncertain, the save must be skipped, got {saves}"
    )


@pytest.mark.asyncio
async def test_bootstrap_tracked_slot_attributable_when_it_grew(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 3: the attributable case for a tracked slot -
    it CHANGED to a prefill-sized context across the call, so the
    bootstrap landed where the memory says the conversation lives, even
    though another desk is bigger."""
    router = _Router()
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    key = sc._state_key(API.rstrip("/"), PRESET)
    models = router.models["data"][0]
    # Round 6: the memory carries the #971 anchor (id_task 5) - the
    # round-6 rule requires the ledger anchor to corroborate the sole
    # footprint before the save.
    sc._SLOT_STATE[key] = {"boot": sc.boot_fingerprint(models),
                           "conversation_id": 72, "id_task": 5,
                           "prompt_key": "pk", "slot": 1}

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        # The prefill landed ON the tracked desk (slot 1 -> 800); slot 0
        # is untouched. Biggest-desk (slot 1) and attribution agree.
        # The task id stays put - a task-id move reads as sibling
        # activity under the round-6 attribution, and this test
        # isolates the size-change case.
        router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 800))
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    await sc.gate(
        model="", effort="", conversation_id=72,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves and saves[0][0].startswith("http://h:8080/slots/1?"), (
        f"the tracked desk changed to a prefill size - the save must "
        f"target it, got {saves}"
    )


@pytest.mark.asyncio
async def test_bootstrap_skips_save_when_attribution_ambiguous(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 3: two desks changed, no trusted memory - the
    prefill cannot have touched both, so attribution is ambiguous and
    the save must be SKIPPED."""
    router = _Router()
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        # BOTH desks changed to prefill-sized contexts: ambiguous.
        router.slot = _multi_slot_payload(id_task=6, n_prompts=(800, 900))
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    await sc.gate(
        model="", effort="", conversation_id=73,
        is_new_conversation=True, system_prompt=SP, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves == [], (
        f"two changed desks, no memory - attribution is ambiguous, the "
        f"save must be skipped, got {saves}"
    )


@pytest.mark.asyncio
async def test_bootstrap_skips_save_when_tracked_slot_not_observable(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 3: the tracked (remembered) slot is missing
    from the post-call snapshot (the child re-spawned with fewer
    slots): no observation says where the prefill landed - the save
    must be SKIPPED, not aimed at another desk."""
    router = _Router()
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    key = sc._state_key(API.rstrip("/"), PRESET)
    models = router.models["data"][0]
    # Trusted memory: the conversation owns slot 1 under THIS child.
    sc._SLOT_STATE[key] = {"boot": sc.boot_fingerprint(models),
                           "conversation_id": 74, "id_task": 5,
                           "prompt_key": None, "slot": 1}

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        # The child re-spawned with a single slot: the tracked desk is
        # gone from the snapshot.
        router.slot = _slot_payload(id_task=6, n_prompt=800)
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    await sc.gate(
        model="", effort="", conversation_id=74,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves == [], (
        f"the tracked slot is not observable - the save must be "
        f"skipped, got {saves}"
    )


@pytest.mark.asyncio
async def test_bootstrap_equal_size_on_untracked_slot_skips_save(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 5: the router runs an equal-size bootstrap on
    the UNTRACKED slot 0 while the remembered slot 1 RETAINS its
    recorded anchor (id_task unchanged on slot 1, moved on slot 0). An
    unchanged anchor on the remembered desk does not prove the
    bootstrap ran there - the sibling's moved task id is the evidence
    the prefill landed elsewhere - so the save must be SKIPPED, not
    aimed at the remembered slot."""
    router = _Router()
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    key = sc._state_key(API.rstrip("/"), PRESET)
    models = router.models["data"][0]
    # Trusted memory + anchor: the conversation owns slot 1, pinned at
    # id_task 5 by the post-task record.
    sc._SLOT_STATE[key] = {"boot": sc.boot_fingerprint(models),
                           "conversation_id": 76, "id_task": 5,
                           "prompt_key": "pk", "slot": 1}

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        # ONLY slot 0's task id moves (5 -> 6): the sibling bootstrap
        # ran there. Slot 1 keeps its anchor at 5 - but that unchanged
        # anchor proves nothing while another desk moved.
        router.slot = _multi_slot_payload(
            n_prompts=(309, 55936), id_tasks=(6, 5),
        )
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    await sc.gate(
        model="", effort="", conversation_id=76,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves == [], (
        "an equal-size bootstrap on an untracked slot is not "
        "attributable to the remembered slot even though the "
        "remembered slot keeps its anchor - the save must be "
        f"skipped, got {saves}"
    )


@pytest.mark.asyncio
async def test_bootstrap_equal_size_prefix_match_with_ledger_anchor_saves(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 5: the complementary case - no desk's size
    changed AND no desk's task id moved across the call, while the
    #971 post-task record pins the conversation on the remembered desk
    with an id_task that did not move. That unchanged, undisturbed
    anchor is attributable evidence the router's prefix-match shortcut
    ran on the tracked desk, so the save targets the remembered slot.
    (Round 4's version had BOTH slots' task ids move - that shape is
    the sibling-bootstrap case and now skips; see the test above.)"""
    router = _Router()
    # Pre-call: no BASE bin in the ledger (a fresh worker) - the gate
    # bootstraps; the conversation's desk is remembered (slot 1) with
    # its id_task pinned by the post-task record.
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    key = sc._state_key(API.rstrip("/"), PRESET)
    models = router.models["data"][0]
    # Trusted memory + anchor: the post-task record pins conversation
    # 77 on slot 1 at id_task 5 - and slot 1 still sits at id_task 5.
    sc._SLOT_STATE[key] = {"boot": sc.boot_fingerprint(models),
                           "conversation_id": 77, "id_task": 5,
                           "prompt_key": "pk", "slot": 1}

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        # The prefill matched the tracked desk's existing content:
        # NO desk changes size, and NO desk's task id moves across the
        # call (the snapshot is untouched - a pure prefix match).
        # Round 6: pin the task ids AFTER any action POST - the router
        # fixture bumps the save target's id_task on every POST, and a
        # task-id move reads as sibling activity under the round-6
        # attribution. What the snapshot shows at the gate's next
        # observation is the call window, not the save's bookkeeping.
        router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)

    observed = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))

    async def get_no_bump(base, path, timeout, api_key=None):
        # Pin the observed window at read time: the fixture's POST
        # bump belongs to the save's own bookkeeping, not to the call
        # window the attribution reads.
        if "/slots?" in path:
            return observed
        resp = await router.get(f"{base}{path}")
        if resp.status_code != 200:
            raise sc._Degraded(f"HTTP {resp.status_code} for {path}")
        return resp.json()

    monkeypatch.setattr(sc, "_get_json", get_no_bump)
    await sc.gate(
        model="", effort="", conversation_id=77,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves and saves[0][0].startswith("http://h:8080/slots/1?"), (
        "the unchanged post-task anchor attributes the desk - the save "
        f"must target the remembered slot, got {saves}"
    )


@pytest.mark.asyncio
async def test_bootstrap_concurrent_sibling_size_change_skips_save(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 6 (+ round 8 strengthening): the concurrent
    case. A sibling request moves the UNTRACKED slot's id_task AND the
    tracked slot changes size during the bootstrap interval. The
    round-5 check saw "the tracked desk changed" and saved it as BASE
    - but with a sibling moving on another desk, the tracked desk's
    change carries no landing evidence (the cache lock does not hold
    sibling model calls), so the observations cannot say where the
    bootstrap ran. The save must be SKIPPED even though the tracked
    slot is the sole REPLACEMENT - the sibling's task-id move makes the
    whole window unattributable."""
    router = _Router()
    # Pre-call: slot 0 holds the aux leftovers (309), the tracked
    # conversation sits on slot 1 (55936), both at id_task 5.
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    key = sc._state_key(API.rstrip("/"), PRESET)
    models = router.models["data"][0]
    # Trusted memory + anchor: the post-task record pins conversation
    # 78 on slot 1 at id_task 5.
    sc._SLOT_STATE[key] = {"boot": sc.boot_fingerprint(models),
                           "conversation_id": 78, "id_task": 5,
                           "prompt_key": "pk", "slot": 1}

    # The sibling moved slot 0's task id DURING the interval AND the
    # tracked slot changed size: the pre-call probe reads the pre-window,
    # every later read the post-window. Round 8 (review): slot 1 keeps
    # its task id 5 but changes size too - the assertion must
    # distinguish the sole-footprint branch that REJECTS sibling
    # movement from one that would save the tracked slot (with both
    # snapshots equal the test only reached the no-size-change branch).
    pre_window = _multi_slot_payload(
        id_task=5, n_prompts=(309, 55936),
    )
    post_window = _multi_slot_payload(
        id_tasks=(6, 5), n_prompts=(309, 56836),
    )
    moved = {"v": False}

    async def get_moved(base, path, timeout, api_key=None):
        if "/slots?" in path:
            return post_window if moved["v"] else pre_window
        resp = await router.get(f"{base}{path}")
        if resp.status_code != 200:
            raise sc._Degraded(f"HTTP {resp.status_code} for {path}")
        return resp.json()

    monkeypatch.setattr(sc, "_get_json", get_moved)

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        # The bootstrap ran and left NO footprint (equal size landing);
        # the sibling's task-id move on the untracked desk becomes
        # visible to the post-call probe from here on.
        moved["v"] = True
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    await sc.gate(
        model="", effort="", conversation_id=78,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves == [], (
        "a sibling task-id move during the bootstrap interval is not "
        "attributable - the save must be skipped, got "
        f"{saves}"
    )


@pytest.mark.asyncio
async def test_bootstrap_tracked_changed_alone_saves(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 6, the positive control: the tracked desk is
    the ONLY desk that moves across the call (one footprint, no sibling
    activity anywhere, ledger anchor unchanged and undisturbed) -
    memory and observation agree, so the save targets the tracked
    slot."""
    router = _Router()
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    key = sc._state_key(API.rstrip("/"), PRESET)
    models = router.models["data"][0]
    sc._SLOT_STATE[key] = {"boot": sc.boot_fingerprint(models),
                           "conversation_id": 79, "id_task": 5,
                           "prompt_key": "pk", "slot": 1}

    # The pre-call probe reads the pre-window; every later read the
    # post-window (the tracked desk is the only desk that grows).
    pre_window = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    post_window = _multi_slot_payload(id_task=5, n_prompts=(309, 55936 + 900))
    grown = {"v": False}

    async def get_grown(base, path, timeout, api_key=None):
        if "/slots?" in path:
            return post_window if grown["v"] else pre_window
        resp = await router.get(f"{base}{path}")
        if resp.status_code != 200:
            raise sc._Degraded(f"HTTP {resp.status_code} for {path}")
        return resp.json()

    monkeypatch.setattr(sc, "_get_json", get_grown)

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        # Only the tracked desk changed size; slot 0 and both task ids
        # are untouched - a single footprint on the tracked desk.
        grown["v"] = True
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    await sc.gate(
        model="", effort="", conversation_id=79,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves and saves[0][0].startswith("http://h:8080/slots/1?"), (
        "the tracked desk is the only desk that moved - the save must "
        f"target it, got {saves}"
    )


@pytest.mark.asyncio
async def test_bootstrap_no_memory_concurrent_sibling_size_change_skips_save(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 7: the no-memory concurrent case. Slot 0
    stays at its aux-leftovers size (309) while a sibling request grows
    the untracked slot 1 (55936 -> 56836) during the bootstrap
    interval. With NO remembered slot and NO ledger post-task record,
    the untracked-desk branch has no corroboration for the landing -
    a sole size change is a footprint, not an attribution (the
    sibling's growth is indistinguishable from the bootstrap's) - so
    the save must be SKIPPED."""
    router = _Router()
    # Pre-call: slot 0 holds the aux leftovers (309), slot 1 the
    # conversation (55936), both at id_task 5.
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    # NO _SLOT_STATE entry: this worker has no memory of the
    # conversation's slot (fresh process / boot-fingerprint mismatch).
    key = sc._state_key(API.rstrip("/"), PRESET)
    assert key not in sc._SLOT_STATE

    # Pre-call probe reads the pre-window; every later read the
    # post-window: the sibling grew slot 1 by the bootstrap's size.
    pre_window = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    post_window = _multi_slot_payload(id_task=5, n_prompts=(309, 56836))
    moved = {"v": False}

    async def get_moved(base, path, timeout, api_key=None):
        if "/slots?" in path:
            return post_window if moved["v"] else pre_window
        resp = await router.get(f"{base}{path}")
        if resp.status_code != 200:
            raise sc._Degraded(f"HTTP {resp.status_code} for {path}")
        return resp.json()

    monkeypatch.setattr(sc, "_get_json", get_moved)

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        # The bootstrap ran and left NO footprint on slot 0 (equal-size
        # landing); the sibling's growth on slot 1 becomes visible to
        # the post-call probe from here on.
        moved["v"] = True
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    await sc.gate(
        model="", effort="", conversation_id=80,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves == [], (
        "with no memory, a sole size change on the untracked desk is "
        "indistinguishable from a sibling's footprint - the save must "
        f"be skipped, got {saves}"
    )


@pytest.mark.asyncio
async def test_bootstrap_no_memory_ledger_anchor_on_replaced_desk_saves(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 7, positive control: the no-memory case with
    a #971 post-task record pinning the replaced desk. The bootstrap
    grew slot 1 into a size no other desk holds (replaced), and the
    ledger's last conv record for THIS conversation names slot 1 -
    memory-free but corroborated, so the save is attributable and
    must target slot 1."""
    router = _Router()
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    # A prior conv checkpoint for conv 81 pinned slot 1 (the #971
    # record): the corroboration the untracked-desk branch needs.
    _seed_record(tmp_path, 81, 1)
    key = sc._state_key(API.rstrip("/"), PRESET)
    assert key not in sc._SLOT_STATE

    pre_window = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    post_window = _multi_slot_payload(id_task=5, n_prompts=(309, 56836))
    moved = {"v": False}

    async def get_moved(base, path, timeout, api_key=None):
        if "/slots?" in path:
            return post_window if moved["v"] else pre_window
        resp = await router.get(f"{base}{path}")
        if resp.status_code != 200:
            raise sc._Degraded(f"HTTP {resp.status_code} for {path}")
        return resp.json()

    monkeypatch.setattr(sc, "_get_json", get_moved)

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        moved["v"] = True
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    await sc.gate(
        model="", effort="", conversation_id=81,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves and saves[0][0].startswith("http://h:8080/slots/1?"), (
        "the ledger anchor names the replaced desk - the save is "
        f"attributable and must target slot 1, got {saves}"
    )


@pytest.mark.asyncio
async def test_bootstrap_no_memory_ledger_anchor_on_other_desk_skips_save(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 7, negative control: the no-memory case whose
    ledger record names a DIFFERENT desk than the one that changed.
    The corroboration contradicts the footprint (the record says the
    conversation's last checkpoint landed on slot 0 while slot 1 grew)
    - the landing is not attributable and the save must be SKIPPED.
    The pre-window's slot 0 keeps the aux leftovers' size (309) so the
    post-window's slot 0 (56836) is a REPLACEMENT: without the anchor
    gate the sole-replacement path would save slot 1."""
    router = _Router()
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    # The record pins slot 0 - a DIFFERENT desk than the one that grew.
    _seed_record(tmp_path, 82, 0)
    key = sc._state_key(API.rstrip("/"), PRESET)
    assert key not in sc._SLOT_STATE

    pre_window = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    post_window = _multi_slot_payload(id_task=5, n_prompts=(309, 56836))
    moved = {"v": False}

    async def get_moved(base, path, timeout, api_key=None):
        if "/slots?" in path:
            return post_window if moved["v"] else pre_window
        resp = await router.get(f"{base}{path}")
        if resp.status_code != 200:
            raise sc._Degraded(f"HTTP {resp.status_code} for {path}")
        return resp.json()

    monkeypatch.setattr(sc, "_get_json", get_moved)

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        moved["v"] = True
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    await sc.gate(
        model="", effort="", conversation_id=82,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves == [], (
        "the ledger anchor names a different desk than the one that "
        "changed - the save must be skipped, got "
        f"{saves}"
    )


# ---------------------------------------------------------------------------
# Review round 8: replacement-child guard, prior-checkpoint anchor,
# gate ownership on attribution skips, growth baseline vs the completed
# prompt, and the main completion's slot at flush
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bootstrap_child_replacement_drops_observations(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 8: the router REPLACES the child after the
    bootstrap prefill. The post-probe reports the same numeric slot ids
    under a NEW fingerprint: slot 1 is the sole replacement by size and
    the stale ledger anchor names slot 1 - but the size change is the
    replacement's own load, never the prefill's landing. The BASE save
    must be SKIPPED (and the gate ownership still recorded, so the
    turn-end flush can checkpoint)."""
    router = _Router()
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    # The stale #971 record names slot 1 (the conversation's last desk
    # under the OLD child).
    _seed_record(tmp_path, 84, 1)
    key = sc._state_key(API.rstrip("/"), PRESET)
    assert key not in sc._SLOT_STATE

    pre_window = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    # The replacement child reloaded: the same slot ids, new content.
    post_window = _multi_slot_payload(id_task=5, n_prompts=(800, 56836))
    moved = {"v": False}
    replaced_models = {
        "data": [{
            "id": PRESET,
            "status": {"value": "loaded", "args": ["--port", "2"]},
        }]
    }

    async def get_moved(base, path, timeout, api_key=None):
        if "/slots?" in path:
            return post_window if moved["v"] else pre_window
        if "/v1/models" in path and moved["v"]:
            # The child was replaced: a different spawn -> a different
            # boot fingerprint.
            return replaced_models
        resp = await router.get(f"{base}{path}")
        if resp.status_code != 200:
            raise sc._Degraded(f"HTTP {resp.status_code} for {path}")
        return resp.json()

    monkeypatch.setattr(sc, "_get_json", get_moved)

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        moved["v"] = True
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    await sc.gate(
        model="", effort="", conversation_id=84,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves == [], (
        "the child was replaced during the bootstrap - the size change "
        "is the replacement's load, not the prefill's landing; the save "
        f"must be skipped, got {saves}"
    )
    # The gate ownership IS recorded: the turn-end flush can still
    # checkpoint this conversation (round 8, gate-ownership fix).
    assert sc._SLOT_STATE[key]["conversation_id"] == 84


@pytest.mark.asyncio
async def test_bootstrap_prior_checkpoint_anchor_with_sibling_does_not_save(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 8: with empty in-process memory, a same-child
    checkpoint from a PREVIOUS tool set still names slot 1. The
    bootstrap replaces slot 0 at an equal size while a sibling changes
    slot 1 - the prior checkpoint must NOT identify the current
    bootstrap: the observations fit a sibling request (slot 1 changed,
    slot 0's equal-size landing left no footprint), so the save must be
    SKIPPED."""
    router = _Router()
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    # The prior checkpoint (previous tool set, same child) names slot 1:
    # a STALE prompt_key - the record was banked under an older tool set,
    # so it identifies where a PREVIOUS save targeted, never where THIS
    # bootstrap landed.
    _seed_record(tmp_path, 85, 1, prompt_key="sys-x.bin")
    key = sc._state_key(API.rstrip("/"), PRESET)
    assert key not in sc._SLOT_STATE

    # Pre-call: slot 0 at 309, slot 1 at 55936, both id_task 5. The
    # bootstrap replaces slot 0 AT AN EQUAL SIZE (309 -> 309, no size
    # change) while the sibling grows slot 1 to 56836.
    pre_window = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    post_window = _multi_slot_payload(id_task=5, n_prompts=(309, 56836))
    moved = {"v": False}

    async def get_moved(base, path, timeout, api_key=None):
        if "/slots?" in path:
            return post_window if moved["v"] else pre_window
        resp = await router.get(f"{base}{path}")
        if resp.status_code != 200:
            raise sc._Degraded(f"HTTP {resp.status_code} for {path}")
        return resp.json()

    monkeypatch.setattr(sc, "_get_json", get_moved)

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        moved["v"] = True
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    await sc.gate(
        model="", effort="", conversation_id=85,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves == [], (
        "a prior checkpoint names where a PREVIOUS save targeted, not "
        "where THIS bootstrap landed - with a sibling changing slot 1 "
        f"the save must be skipped, got {saves}"
    )


@pytest.mark.asyncio
async def test_bootstrap_current_key_anchor_with_sibling_does_not_save(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 13: the prior checkpoint banked under the
    CURRENT prompt head still names slot 1. The bootstrap replaces slot
    0 AT AN EQUAL SIZE (no footprint of its own) while a sibling grows
    slot 1 and moves its task id - the current-key tie alone is not
    landing evidence, so the save must be SKIPPED. What separates this
    shape from the round-7 positive control is the record's banked
    id_task: the sibling moved the anchored desk's task id across the
    call, so the record no longer describes this window and the sole
    footprint can BE the sibling's."""
    router = _Router()
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    # The prior checkpoint was banked under the CURRENT tool set (the
    # round-8 prompt-key tie passes) and names slot 1 at id_task 5.
    _seed_record(tmp_path, 86, 1)
    key = sc._state_key(API.rstrip("/"), PRESET)
    assert key not in sc._SLOT_STATE

    # Pre-call: slot 0 at 309, slot 1 at 55936, both id_task 5. The
    # bootstrap replaces slot 0 AT AN EQUAL SIZE (no size footprint)
    # while the sibling grows slot 1 AND moves its task id (5 -> 6).
    # The sibling's task-id move lands BEFORE the prefill (the sibling
    # is mid-flight when the bootstrap runs): the record banked slot 1
    # at id_task 5, and the pre-window already shows slot 1 at 6 - the
    # record does not describe the desk entering this window.
    pre_window = _multi_slot_payload(
        n_prompts=(309, 55936), id_tasks=[5, 6]
    )
    post_window = _multi_slot_payload(
        n_prompts=(309, 56836), id_tasks=[5, 6]
    )
    moved = {"v": False}

    async def get_moved(base, path, timeout, api_key=None):
        if "/slots?" in path:
            return post_window if moved["v"] else pre_window
        resp = await router.get(f"{base}{path}")
        if resp.status_code != 200:
            raise sc._Degraded(f"HTTP {resp.status_code} for {path}")
        return resp.json()

    monkeypatch.setattr(sc, "_get_json", get_moved)

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        moved["v"] = True
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    await sc.gate(
        model="", effort="", conversation_id=86,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves == [], (
        "a current-key record is not landing evidence while a sibling "
        "moved the anchored desk's task id before the prefill - the "
        "record does not describe the desk entering the window, the "
        "equal-size bootstrap left no footprint of its own, so the "
        f"save must be skipped, got {saves}"
    )


@pytest.mark.asyncio
async def test_bootstrap_anchor_moved_during_window_skips_save(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 14 (concurrent DURING-window sibling): the
    record's banked id_task matches the anchored desk's PRE-window
    observation (round 13's separation passes), but a sibling grows
    the anchored desk DURING the bootstrap window (its id_task moves
    5 -> 6 with the request) while the bootstrap lands at an equal size
    on the other desk - the sole size change in the window IS the
    sibling's, and without independent attribution the landing is
    uncertain, so the BASE save must be SKIPPED."""
    router = _Router()
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    # The record banked slot 0 (the conversation's desk) at id_task 5
    # under the CURRENT prompt head: the round-13 separation passes.
    _seed_record(tmp_path, 87, 0)
    key = sc._state_key(API.rstrip("/"), PRESET)
    assert key not in sc._SLOT_STATE

    # Pre-window: slot 0 at 309/id_task 5, slot 1 at 55936/id_task 5.
    # During the window the sibling grows the ANCHORED desk (slot 0
    # 309 -> 56836, id_task 5 -> 6 - the sibling's request ran there);
    # the bootstrap lands at an equal size on slot 1 (55936 -> 55936,
    # no footprint of its own). The sole size change is the sibling's.
    pre_window = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    post_window = _multi_slot_payload(
        n_prompts=(56836, 55936), id_tasks=[6, 5]
    )
    moved = {"v": False}

    async def get_moved(base, path, timeout, api_key=None):
        if "/slots?" in path:
            return post_window if moved["v"] else pre_window
        resp = await router.get(f"{base}{path}")
        if resp.status_code != 200:
            raise sc._Degraded(f"HTTP {resp.status_code} for {path}")
        return resp.json()

    monkeypatch.setattr(sc, "_get_json", get_moved)

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        moved["v"] = True
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    await sc.gate(
        model="", effort="", conversation_id=87,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves == [], (
        "the anchored desk moved DURING the window (sibling request, "
        "id_task 5 -> 6) and the equal-size bootstrap left no footprint "
        "of its own - the sole size change can be the sibling's, the "
        f"landing is uncertain and the save must be skipped, got {saves}"
    )


@pytest.mark.asyncio
async def test_bootstrap_anchor_desk_grew_during_window_saves(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 14, positive control: the anchored desk is
    the SOLE size change across the window and its id_task HOLDS from
    the pre-window through the post-probe - the footprint and the
    undisturbed anchor agree on the landing, the save is attributable
    and must target the anchored desk (the during-window rule rejects
    only a DISTURBED anchor, never this shape)."""
    router = _Router()
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    _seed_record(tmp_path, 88, 0)
    key = sc._state_key(API.rstrip("/"), PRESET)
    assert key not in sc._SLOT_STATE

    # Pre-window: slot 0 at 309/id_task 5, slot 1 at 55936/id_task 5.
    # During the window the bootstrap grows the anchored desk (slot 0
    # 309 -> 56836) into a size no other desk holds - the round-7
    # positive control shape: the anchor's id_task HOLDS across the
    # window and the anchored desk is the sole size change.
    pre_window = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    post_window = _multi_slot_payload(id_task=5, n_prompts=(56836, 55936))
    moved = {"v": False}

    async def get_moved(base, path, timeout, api_key=None):
        if "/slots?" in path:
            return post_window if moved["v"] else pre_window
        resp = await router.get(f"{base}{path}")
        if resp.status_code != 200:
            raise sc._Degraded(f"HTTP {resp.status_code} for {path}")
        return resp.json()

    monkeypatch.setattr(sc, "_get_json", get_moved)

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        moved["v"] = True
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    await sc.gate(
        model="", effort="", conversation_id=88,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves and saves[0][0].startswith("http://h:8080/slots/0?"), (
        "the anchored desk grew during the window and is the sole size "
        "change - the footprint and the anchor agree, the save is "
        f"attributable and must target slot 0, got {saves}"
    )


@pytest.mark.asyncio
async def test_two_turns_single_slot_empty_ledger_saves_conv_bin(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 8: two turns from an EMPTY ledger with no
    seeded record on a single-slot child. The first turn's bootstrap
    attribution fails (no corroboration) and skips the BASE save - but
    the gate ownership must still be recorded, so the turn-end flush
    checkpoints the conversation. Without the ownership record the
    conversation has NO checkpoint after the first turn, and the second
    turn bootstraps the same prefix again (attribution failing
    identically every turn)."""
    from backend.agent import model_client

    router = _Router()
    # The conv save records n_saved tokens; keep it at or above the
    # conversation's observed size so the junk check (bin far below the
    # last-known size) does not reject the banked bin on turn 2.
    router.n_saved = 1200
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    chats: list = []

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        chats.append(messages)
        if len(chats) == 1:
            # The bootstrap prefill lands on the single desk at prefill
            # size - a sole replacement, but with NO ledger record there
            # is no corroboration, so the attribution skips the save.
            router.slot = [{"id": 0, "is_processing": False,
                            "id_task": (router.slot[0].get("id_task") or 0) + 1,
                            "n_prompt_tokens": 300}]
        else:
            # The main completion (round 10): the turn's real call grows
            # the desk's prompt to the completed prompt's size.
            router.slot = [{"id": 0, "is_processing": False,
                            "id_task": (router.slot[0].get("id_task") or 0) + 1,
                            "n_prompt_tokens": 1200}]
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)

    # Turn 1: bootstrap attribution fails, the BASE save is skipped,
    # but the gate ownership is recorded. The MAIN COMPLETION then runs
    # (round 10: the bot asked for the completion to be simulated - the
    # chat call grows the desk's prompt, the way a real turn does).
    turn_history = _hist(6)
    await sc.gate(
        model="", effort="", conversation_id=90,
        is_new_conversation=True, system_prompt=SP, tools=TOOLS,
        history=turn_history,
    )
    key = sc._state_key(API.rstrip("/"), PRESET)
    assert sc._SLOT_STATE[key]["conversation_id"] == 90, (
        "the attribution skip must still record the gate ownership so "
        "the turn-end flush can checkpoint"
    )
    # The main completion: a real model call on the conversation's desk.
    await model_client.chat(
        messages=[{"role": "user", "content": "hello"}],
        tools=TOOLS, stream=False, model="", effort="",
    )
    # measured 1200 matches the desk's post-completion observation -
    # the completion's slot IS identifiable.
    await sc.flush(
        model="", effort="", conversation_id=90, system_prompt=SP,
        usage={"prompt_tokens": 1200}, tools=TOOLS, history=turn_history,
    )
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    assert any(b["file"] == "conv-90.bin" for b in ledger["bins"]), (
        "a conversation bin must be saved after the first turn even "
        "when the bootstrap's BASE attribution skipped, got "
        f"{ledger['bins']}"
    )
    # #1179: the saved entry carries the chain so turn 2 can verify it.
    conv_entry = next(b for b in ledger["bins"] if b["file"] == "conv-90.bin")
    assert conv_entry.get("chain_key") and conv_entry.get("chain_len"), (
        f"the conv entry must record the chain hash, got {conv_entry}"
    )

    # Turn 2 (round 10): the second turn must NOT bootstrap the same
    # prefix again. The desk's id_task moved on (the main completion
    # advanced it), so the hot-check cannot match - the gate must
    # RESTORE the conv bin turn 1 banked instead of bootstrapping.
    # #1179: the gate verifies the recorded chain against the same
    # replay (the conversation only grew by the exempt tail).
    router.slot = [{"id": 0, "is_processing": False,
                    "id_task": (router.slot[0].get("id_task") or 0) + 1,
                    "n_prompt_tokens": 1200}]
    router.posts.clear()
    await sc.gate(
        model="", effort="", conversation_id=90,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
        history=turn_history,
    )
    restores = [(u, f) for u, f in router.posts if "action=restore" in u]
    bootstraps = [(u, f) for u, f in router.posts if "action=save" in u]
    assert restores and restores[0][1] == "conv-90.bin" and not bootstraps, (
        "turn 2 must restore the conversation bin the first turn "
        f"banked, not bootstrap the prefix again, got {router.posts}"
    )


@pytest.mark.asyncio
async def test_flush_growth_baseline_agrees_with_completed_prompt(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 8: on a llama.cpp build whose idle /slots
    entry reports the last request's prompt size, the slot's observation
    right after the turn IS the completed prompt's size. Comparing it
    with the saved bin's recorded size made every growing turn
    "unreliable" and rewrote the full bin inline forever. When the
    observation matches the measured prompt, the ledger's recorded size
    is a valid baseline and the growth gate still skips a sub-threshold
    growth."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    _seed_record(tmp_path, 91, 0)
    sc._write_ledger(
        API.rstrip("/"), PRESET,
        {"bins": [
            dict(BASE, file=base_name, prompt_key=base_name),
            dict(BASE, file="conv-91.bin", kind="turn", prompt_key=base_name,
                 n_tokens=5000, conversation_id=91, **CHAIN),
        ]},
    )
    # The gate establishes the record for this conversation. The turn's
    # replay rides along so the flush can record the chain (#1179) - the
    # #1123 skip under test must see a USABLE prior entry.
    _fake_chat(monkeypatch, [])
    turn_history = _hist(6)
    await sc.gate(
        model="", effort="", conversation_id=91,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
        history=turn_history,
    )
    router.posts.clear()
    # The turn grew the prompt: measured 5100, and the slot's idle
    # observation ADVANCED with the completed prompt (5100) - the
    # llama.cpp shape the review flagged. The baseline (5000) is valid:
    # the growth is 100 (< 512), so the rewrite must be SKIPPED.
    router.slot = _slot_payload(
        (router.slot[0].get("id_task") or 0) + 1, 5100,
    )
    await sc.flush(
        model="", effort="", conversation_id=91, system_prompt=SP,
        usage={"prompt_tokens": 5100}, tools=TOOLS, history=turn_history,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves == [], (
        "the slot's observation matches the completed prompt - the "
        "baseline is valid and the sub-threshold growth must still skip "
        f"the rewrite, got {saves}"
    )


@pytest.mark.asyncio
async def test_flush_saves_the_main_completion_slot_not_the_probe_pick(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 8: the gate restored BASE into slot 1 (the
    record's target) while the flush's own probe selects idle slot 0
    (biggest-desk fallback with dead memory). The main completion ran
    on slot 1; saving the probe's pick overwrites conv-<id>.bin with a
    stranger's state. The save must target the record's desk."""
    router = _Router()
    # Slot 0 is the biggest (9000) - the probe's biggest-desk fallback
    # picks slot 0; the conversation's desk is slot 1.
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(9000, 5000))
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    # The #971 record pins the conversation on slot 1 - the desk the
    # gate's restore targeted and the main completion ran on. The
    # in-process memory is DEAD (fresh worker): the flush's probe falls
    # back to biggest-desk and picks slot 0.
    _seed_record(tmp_path, 92, 1)
    sc._write_ledger(
        API.rstrip("/"), PRESET,
        {"bins": [dict(BASE, file=base_name, prompt_key=base_name)]},
    )
    _fake_chat(monkeypatch, [])
    await sc.gate(
        model="", effort="", conversation_id=92,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    # The gate may have written its own record; re-seed so the ledger's
    # #971 record for the conversation names slot 1 (the desk the main
    # completion ran on) and the flush must follow it. Round 10: the
    # in-process memory is ALSO cleared - a stale in-process record
    # naming slot 0 (the probe's selection) would make the flush save
    # the wrong desk even when the LEDGER record names slot 1.
    _seed_record(tmp_path, 92, 1)
    router.posts.clear()
    await sc.flush(
        model="", effort="", conversation_id=92, system_prompt=SP,
        usage={"prompt_tokens": 5000}, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves, "the flush must save the conversation's bin"
    assert saves[0][0].startswith("http://h:8080/slots/1?"), (
        "the save must target the record's desk (the main completion's "
        f"slot), not the probe's biggest-desk pick, got {saves}"
    )


# ---------------------------------------------------------------------------
# Review round 9: identity-check failure on the post-probe, an anchor with
# the CURRENT prompt key under sibling activity, and the flush's
# unidentifiable-completion fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bootstrap_post_probe_identity_failure_skips_save(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 9: the router REPLACES the child after the
    bootstrap prefill, and the separate /v1/models re-read FAILS - the
    old code degraded to the OLD fingerprint, attributed the
    replacement child's observations to the old child, and saved the
    replacement's context as BASE. The re-read's failure must skip the
    save (the gate ownership is still recorded, so the turn-end flush
    can checkpoint). The post-probe's OWN models entry still carries
    the NEW fingerprint, so the replacement is detected either way -
    the test pins that a FAILED identity read never falls back to the
    old fingerprint and saves."""
    router = _Router()
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    _seed_record(tmp_path, 93, 1)
    key = sc._state_key(API.rstrip("/"), PRESET)
    assert key not in sc._SLOT_STATE

    pre_window = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    # The replacement child reloaded: the same slot ids, new content.
    post_window = _multi_slot_payload(id_task=5, n_prompts=(800, 56836))
    moved = {"v": False}
    replaced_models = {
        "data": [{
            "id": PRESET,
            "status": {"value": "loaded", "args": ["--port", "2"]},
        }]
    }

    async def get_moved(base, path, timeout, api_key=None):
        if "/slots?" in path:
            return post_window if moved["v"] else pre_window
        if "/v1/models" in path and moved["v"]:
            # The probe's OWN models read (first post-bootstrap call):
            # the replacement's NEW fingerprint.
            if not readd_failed["v"]:
                readd_failed["v"] = True
                return replaced_models
            # The separate identity re-read FAILS: the old code fell
            # back to the OLD fingerprint here.
            raise sc._Degraded("models re-read failed")
        resp = await router.get(f"{base}{path}")
        if resp.status_code != 200:
            raise sc._Degraded(f"HTTP {resp.status_code} for {path}")
        return resp.json()

    readd_failed = {"v": False}
    monkeypatch.setattr(sc, "_get_json", get_moved)

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        moved["v"] = True
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    await sc.gate(
        model="", effort="", conversation_id=93,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves == [], (
        "the identity re-read failed during a child replacement - the "
        "save must be skipped, never fall back to the old "
        f"fingerprint, got {saves}"
    )
    assert sc._SLOT_STATE[key]["conversation_id"] == 93, (
        "the identity-skip must still record the gate ownership"
    )


@pytest.mark.asyncio
async def test_flush_retains_checkpoint_when_completion_slot_unidentifiable(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 9: the turn's measurement does not match any
    desk (the slot moved on after the turn), and the record names slot
    1 while the probe selects slot 0. Neither is evidence of where the
    main completion ran - the flush must RETAIN the previous checkpoint
    instead of overwriting the record's desk."""
    router = _Router()
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(9000, 5000))
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    _seed_record(tmp_path, 95, 1)
    sc._write_ledger(
        API.rstrip("/"), PRESET,
        {"bins": [dict(BASE, file=base_name, prompt_key=base_name)]},
    )
    _fake_chat(monkeypatch, [])
    await sc.gate(
        model="", effort="", conversation_id=95,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    # Round 10: the bot flagged the reset_state() that followed the
    # gate - the flush's ownership guard then returned early and the
    # test never reached the save decision (vacuous). The shape is
    # rebuilt WITHOUT killing the memory: the gate restored the BASE
    # into slot 0 (its record names slot 0), then slot 0 goes BUSY -
    # the flush's probe cannot select a busy desk even with trusted
    # memory, so it falls back to biggest-desk and picks slot 1 while
    # the record names slot 0. measured 7777 matches NO desk: the
    # completion's slot is unidentifiable and the record DISAGREES
    # with the probe's selection - the checkpoint must be retained.
    router.slot = [
        {"id": 0, "is_processing": True, "id_task": 7,
         "n_prompt_tokens": 3000},
        {"id": 1, "is_processing": False, "id_task": 5,
         "n_prompt_tokens": 5000},
    ]
    router.posts.clear()
    # measured 7777 matches NO desk (3000, 5000): unidentifiable.
    await sc.flush(
        model="", effort="", conversation_id=95, system_prompt=SP,
        usage={"prompt_tokens": 7777}, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves == [], (
        "the completion's slot cannot be identified, the record names "
        "slot 0 while the probe selects slot 1, and no desk matches the "
        "measurement - the previous checkpoint must be retained, not "
        f"overwritten, got {saves}"
    )


@pytest.mark.asyncio
async def test_flush_measurement_outranks_disagreeing_record(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 9: the unique measurement match is slot 0
    while the record names slot 1 - the record only names where an
    EARLIER action targeted, so it cannot override the measurement.
    The save must target the measured desk."""
    router = _Router()
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(9000, 5000))
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    # Round 10: the bot flagged that the old test never established a
    # disagreeing record (the gate selected slot 0, so the record
    # agreed and the override branch never ran). The shape is rebuilt
    # to isolate the override: the gate restores the BASE into slot 1
    # (slot 1 is the biggest at gate time) and its record pins the
    # conversation on slot 1; then the desks change - slot 0 becomes
    # the biggest - so the flush's probe picks slot 0, and measured
    # 9000 matches slot 0 EXACTLY: the unique match IS the probe's
    # pick while the record names slot 1. The record must NOT override
    # the match: the save targets slot 0. (The pre-round-10 code
    # entered the record branch here and retargeted the save to slot
    # 1 - the exact override the bot flagged.)
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(5000, 9000))
    sc._write_ledger(
        API.rstrip("/"), PRESET,
        {"bins": [dict(BASE, file=base_name, prompt_key=base_name)]},
    )
    _fake_chat(monkeypatch, [])
    await sc.gate(
        model="", effort="", conversation_id=96,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    # Slot 1 (the record's desk) goes BUSY: the flush's probe cannot
    # select it, falls back to biggest idle and picks slot 0 - the desk
    # the measurement matches. The record names slot 1 and must NOT
    # override the match.
    router.slot = [
        {"id": 0, "is_processing": False, "id_task": 5,
         "n_prompt_tokens": 9000},
        {"id": 1, "is_processing": True, "id_task": 7,
         "n_prompt_tokens": 5000},
    ]
    router.posts.clear()
    await sc.flush(
        model="", effort="", conversation_id=96, system_prompt=SP,
        usage={"prompt_tokens": 9000}, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves, "the flush must save the conversation's bin"
    assert saves[0][0].startswith("http://h:8080/slots/0?"), (
        "the measurement's unique match (the probe's pick) must NOT be "
        f"overridden by the disagreeing record - save slot 0, got {saves}"
    )


# ---------------------------------------------------------------------------
# Review round 10: the post-probe fingerprint is compared BEFORE the
# re-read can overwrite it, and the flush's record-vs-match routing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bootstrap_stale_reread_cannot_launder_replacement(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 10: the router REPLACES the child after the
    bootstrap prefill. The post-probe carries the NEW fingerprint, but
    the separate /v1/models re-read then reports the ORIGINAL
    fingerprint (a stale or lying read). The old code let the
    successful re-read OVERWRITE the probe's fingerprint before the
    comparison, so the window matched and the replacement child's slot
    observations were laundered as the old child's. The post-probe's
    fingerprint must be compared FIRST: the replacement is detected and
    the save skipped, no matter what the re-read says. Isolated per the
    bot's demand: ONE changed slot (the sole footprint) and a matching
    old-child ledger anchor - the attribution guard alone would SAVE,
    so only the identity check can skip."""
    router = _Router()
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    # The old-child ledger anchor names slot 1 (the sole footprint).
    _seed_record(tmp_path, 97, 1)
    key = sc._state_key(API.rstrip("/"), PRESET)
    assert key not in sc._SLOT_STATE

    pre_window = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    # The replacement child reloaded: the same slot ids, slot 1 grown
    # (the sole size change) under a NEW fingerprint.
    post_window = _multi_slot_payload(id_task=5, n_prompts=(309, 56836))
    moved = {"v": False}
    replaced_models = {
        "data": [{
            "id": PRESET,
            "status": {"value": "loaded", "args": ["--port", "2"]},
        }]
    }
    # The re-read reports the ORIGINAL fingerprint even after the
    # replacement: a stale cache or a lying read.
    stale_models = _models_payload()  # args ["--port", "1"] -> old boot

    async def get_moved(base, path, timeout, api_key=None):
        if "/slots?" in path:
            return post_window if moved["v"] else pre_window
        if "/v1/models" in path and moved["v"]:
            # Call order after the bootstrap: the POST-PROBE's own
            # models read comes first (inside _probe), then the
            # separate identity re-read. The probe must see the NEW
            # fingerprint; the re-read lies with the OLD one.
            if not moved["probe_seen"]:
                moved["probe_seen"] = True
                return replaced_models
            return stale_models
        resp = await router.get(f"{base}{path}")
        if resp.status_code != 200:
            raise sc._Degraded(f"HTTP {resp.status_code} for {path}")
        return resp.json()

    moved["probe_seen"] = False
    monkeypatch.setattr(sc, "_get_json", get_moved)

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        moved["v"] = True
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    await sc.gate(
        model="", effort="", conversation_id=97,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves == [], (
        "the post-probe carried the replacement's fingerprint but the "
        "re-read reported the old one - the probe's fingerprint must "
        f"win the comparison and the save must be skipped, got {saves}"
    )
    assert sc._SLOT_STATE[key]["conversation_id"] == 97, (
        "the identity-skip must still record the gate ownership"
    )


@pytest.mark.asyncio
async def test_flush_retains_checkpoint_when_record_and_probe_agree_without_measurement(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 11 (thread re-flag, rebuilt round 12): the
    agreeing shape with a BUSY SIBLING and no measurement. The gate
    restores into slot 1 (the biggest desk at gate time), so the record
    names slot 1; the main completion then ran on slot 0 (the router's
    placement) and slot 0 is STILL BUSY at flush (a sibling request is
    mid-flight there). The flush's probe selects the remembered slot 1
    (idle), so record and probe AGREE - but a busy sibling means the
    completion's desk is not attributable, and usage is ABSENT (no
    measurement at all). The flush must RETAIN the previous checkpoint
    instead of saving the agreed desk. Round 11's guard checked
    is_processing on the probe's SELECTED slot, which _select_slot can
    never return busy - dead code; the guard now inspects the FULL
    snapshot. The test asserts the gate and probe targets so the shape
    is provably the agreeing one (round 11's test hit the
    record-vs-probe disagreement branch instead and never exercised the
    guard)."""
    router = _Router()
    # Gate-time snapshot: slot 1 is the biggest (9000) - the gate's
    # probe selects slot 1 and restores the BASE into it, so the record
    # names slot 1. Slot 0 holds small leftovers (5000).
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(5000, 9000))
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    sc._write_ledger(
        API.rstrip("/"), PRESET,
        {"bins": [dict(BASE, file=base_name, prompt_key=base_name)]},
    )
    _fake_chat(monkeypatch, [])
    await sc.gate(
        model="", effort="", conversation_id=98,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    # The gate targeted slot 1: every restore POST went to /slots/1.
    gate_restores = [u for u, f in router.posts if "action=restore" in u]
    assert gate_restores and all(
        u.startswith("http://h:8080/slots/1?") for u in gate_restores
    ), f"the gate must restore into slot 1 (the biggest desk), got {router.posts}"
    # The main completion ran on slot 0 (the router's placement) and
    # slot 0 is STILL BUSY at flush - a sibling request is mid-flight
    # there. Slot 1 (the record's desk) stays idle with the leftover
    # size. usage is ABSENT: no measurement exists.
    router.slot = [
        {"id": 0, "is_processing": True, "id_task": 7,
         "n_prompt_tokens": 200},
        {"id": 1, "is_processing": False, "id_task": 5,
         "n_prompt_tokens": 5000},
    ]
    router.posts.clear()
    await sc.flush(
        model="", effort="", conversation_id=98, system_prompt=SP,
        usage=None, tools=TOOLS,
    )
    # The flush's probe selected slot 1 (the remembered, idle desk): the
    # only POSTs are the retain path's bookkeeping - no save. (With the
    # round-11 dead guard this shape SAVED slot 1: the agreeing idle
    # desk was photographed while a sibling was busy.)
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves == [], (
        "no measurement, the record and probe agree on slot 1, but a "
        "sibling is busy on slot 0 - the completion's desk is not "
        "attributable and the previous checkpoint must be retained, "
        f"not overwritten, got {saves}"
    )


@pytest.mark.asyncio
async def test_bootstrap_child_swap_between_models_and_slots_reads_skips_save(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 15 (finding 2): the router REPLACES the child
    BETWEEN the pre-call probe's /v1/models read and its /slots read.
    The window's boot carries the OLD fingerprint while the slot
    snapshot is the NEW child's - and the post-probe reads the new
    child consistently, so the post_boot vs boot comparison cannot see
    the swap. The gate's own identity re-check (a /v1/models re-read
    before the attribution) must catch it: the re-read reports the NEW
    fingerprint, the window is dropped, and the save is skipped (gate
    ownership still recorded)."""
    router = _Router()
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    # The stale #971 record names slot 1 (the sole footprint under the
    # NEW child) - the attribution alone would SAVE, so only the
    # identity re-check can skip.
    _seed_record(tmp_path, 89, 1)
    key = sc._state_key(API.rstrip("/"), PRESET)
    assert key not in sc._SLOT_STATE

    pre_window = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    # The replacement child: same slot ids, slot 1 grown (the sole
    # size change) - under a NEW fingerprint.
    post_window = _multi_slot_payload(id_task=5, n_prompts=(309, 56836))
    replaced_models = {
        "data": [{
            "id": PRESET,
            "status": {"value": "loaded", "args": ["--port", "2"]},
        }]
    }
    moved = {"v": False}
    models_reads = {"n": 0}

    async def get_swapped(base, path, timeout, api_key=None):
        if "/slots?" in path:
            return post_window if moved["v"] else pre_window
        if "/v1/models" in path:
            models_reads["n"] += 1
            if models_reads["n"] == 1:
                # The pre-call probe's models read: the OLD child.
                resp = await router.get(f"{base}{path}")
                return resp.json()
            # Every later models read (the gate's identity re-check,
            # the post-probe): the NEW child.
            return replaced_models
        resp = await router.get(f"{base}{path}")
        if resp.status_code != 200:
            raise sc._Degraded(f"HTTP {resp.status_code} for {path}")
        return resp.json()

    monkeypatch.setattr(sc, "_get_json", get_swapped)

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        moved["v"] = True
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    await sc.gate(
        model="", effort="", conversation_id=89,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves == [], (
        "the child was swapped between the pre-call models and slots "
        "reads - the window's slot data belongs to the new child while "
        "the boot carries the old fingerprint; the identity re-check "
        f"must drop the window and skip the save, got {saves}"
    )
    assert sc._SLOT_STATE[key]["conversation_id"] == 89, (
        "the identity-skip must still record the gate ownership"
    )


@pytest.mark.asyncio
async def test_flush_growth_baseline_reads_the_matched_slot(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 15 (finding 4): the growth-skip baseline must
    read the COMPLETED PROMPT's size from the desk the measurement
    NAMES, not from whichever desk the flush's probe selected. Shape:
    the conversation completed 5100 tokens on slot 1; the probe's
    biggest-desk pick is slot 0 (9000 - a sibling's desk). The old code
    read slot 0's 9000, marked the 5000-token baseline unreliable, and
    forced a full bin rewrite for a 100-token growth. The matched-slot
    baseline (5100 == measured) is honest: the sub-threshold growth
    must still SKIP the rewrite."""
    router = _Router()
    # Slot 0 is the biggest (9000): the flush's probe picks it. The
    # conversation's desk is slot 1 at the completed prompt's size.
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(9000, 5100))
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    _seed_record(tmp_path, 94, 1)
    sc._write_ledger(
        API.rstrip("/"), PRESET,
        {"bins": [
            dict(BASE, file=base_name, prompt_key=base_name),
            dict(BASE, file="conv-94.bin", kind="turn", prompt_key=base_name,
                 n_tokens=5000, conversation_id=94, **CHAIN),
        ]},
    )
    _fake_chat(monkeypatch, [])
    turn_history = _hist(6)
    await sc.gate(
        model="", effort="", conversation_id=94,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
        history=turn_history,
    )
    router.posts.clear()
    # measured 5100 matches slot 1 uniquely - the baseline reads slot
    # 1's observation (5100), agrees with the measurement, and the
    # 100-token growth (< 512) skips the rewrite.
    await sc.flush(
        model="", effort="", conversation_id=94, system_prompt=SP,
        usage={"prompt_tokens": 5100}, tools=TOOLS, history=turn_history,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves == [], (
        "the measurement uniquely names slot 1 (5100) - the baseline "
        "must read the matched desk, not the probe's 9000-token pick; "
        "the 100-token growth is sub-threshold and the rewrite must "
        f"be skipped, got {saves}"
    )


@pytest.mark.asyncio
async def test_flush_unattributed_retain_does_not_mark_a_desk_hot(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 15 (finding 5): on an unattributed retain the
    record must NOT publish a prompt head. Shape: the gate restored the
    BASE into slot 1, then slot 0 goes BUSY and usage is ABSENT - the
    round-12 retain branch fires (the record and probe agree on slot 1,
    but a busy sibling makes the completion's desk unattributable).
    The old retain recorded base_name, so the record marked the
    agreed desk HOT for this prompt head; the tail refresh preserved
    it and the next gate could skip restoring the bin the conversation
    still needs. The retain now records prompt_key None: the next
    gate's hot-check cannot match, and the bin is restored."""
    router = _Router()
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(9000, 5000))
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    _seed_record(tmp_path, 96, 1)
    sc._write_ledger(
        API.rstrip("/"), PRESET,
        {"bins": [dict(BASE, file=base_name, prompt_key=base_name)]},
    )
    _fake_chat(monkeypatch, [])
    await sc.gate(
        model="", effort="", conversation_id=96,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    # The gate restored into slot 1 (the biggest desk). Now: slot 0
    # busy (a sibling mid-flight), slot 1 idle at the leftover size,
    # usage ABSENT - the round-12 retain branch.
    router.slot = [
        {"id": 0, "is_processing": True, "id_task": 7,
         "n_prompt_tokens": 3000},
        {"id": 1, "is_processing": False, "id_task": 5,
         "n_prompt_tokens": 5000},
    ]
    router.posts.clear()
    await sc.flush(
        model="", effort="", conversation_id=96, system_prompt=SP,
        usage=None, tools=TOOLS,
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves == [], (
        "the sibling is busy and usage is absent - the completion's "
        f"desk is not attributable and the checkpoint must be retained, got {saves}"
    )
    key = sc._state_key(API.rstrip("/"), PRESET)
    rec = sc._SLOT_STATE.get(key) or {}
    assert rec.get("prompt_key") is None, (
        "the unattributed retain must not publish a prompt head - the "
        "record must not mark any desk hot for this prompt head, got "
        f"{rec}"
    )
    # And the NEXT gate must NOT read the record as hot: with no
    # prompt head the hot-check cannot match, so the gate restores
    # instead of skipping.
    router.slot = [
        {"id": 0, "is_processing": False, "id_task": 8,
         "n_prompt_tokens": 3000},
        {"id": 1, "is_processing": False, "id_task": 5,
         "n_prompt_tokens": 5000},
    ]
    router.posts.clear()
    await sc.gate(
        model="", effort="", conversation_id=96,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    restores = [u for u, f in router.posts if "action=restore" in u]
    assert restores, (
        "the retain's record carries no prompt head, so the next gate "
        "must restore the bin instead of reading the record as hot, "
        f"got {router.posts}"
    )


async def test_bootstrap_failed_first_reread_then_replacement_skips_save(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1148 review round 16 (finding 2 follow-up), test rebuilt per the
    review: the window must REACH ATTRIBUTION if the second-read guard is
    removed - so the test pins the exact read sequence the review named:
    the post-bootstrap probe reports A (both its reads serve A), the
    FIRST identity re-read FAILS, and the SECOND re-read reports B.
    Only after both re-reads may the child flip. With the round-16
    guard the second read rejects the mismatching fingerprint, the
    window is dropped and the save skipped (gate ownership still
    recorded); without it the window (A's models entry + B's slot
    data) would flow into the attribution and save B's slot as BASE."""
    router = _Router()
    router.slot = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    # The stale #971 record names slot 1 (the sole footprint under the
    # NEW child) - the attribution alone would SAVE, so only the
    # identity re-check can skip.
    _seed_record(tmp_path, 98, 1)
    key = sc._state_key(API.rstrip("/"), PRESET)
    assert key not in sc._SLOT_STATE

    pre_window = _multi_slot_payload(id_task=5, n_prompts=(309, 55936))
    # The replacement child: same slot ids, slot 1 grown (the sole
    # size change) - under a NEW fingerprint.
    post_window = _multi_slot_payload(id_task=5, n_prompts=(309, 56836))
    replaced_models = {
        "data": [{
            "id": PRESET,
            "status": {"value": "loaded", "args": ["--port", "2"]},
        }]
    }
    # Read script, one entry per /v1/models read in gate order:
    #   1. the pre-call probe's models read      -> A (old child)
    #   2. the post-bootstrap probe's read       -> A (the probe REPORTS
    #      A, as the review requires)
    #   3. the post-bootstrap probe's /slots read -> served via `moved`
    #   4. the gate's FIRST identity re-read     -> FAILS (read #2 of
    #      this counter: no identity, carries nothing)
    #   5. the gate's SECOND identity re-read    -> B: the mismatch the
    #      round-16 guard must reject
    # The flip happens only AFTER the second re-read, so every read the
    # old code made still saw A: with the second-read guard removed the
    # window reaches attribution (the assertions below fail there).
    models_reads = {"n": 0}
    moved = {"v": False}

    async def get_swapped(base, path, timeout, api_key=None):
        if "/slots?" in path:
            return post_window if moved["v"] else pre_window
        if "/v1/models" in path:
            models_reads["n"] += 1
            n = models_reads["n"]
            if n == 1:
                # The pre-call probe's models read: the OLD child.
                resp = await router.get(f"{base}{path}")
                return resp.json()
            if n == 2:
                # The post-bootstrap probe's models read: the probe
                # REPORTS A (fingerprint matches the window's boot).
                resp = await router.get(f"{base}{path}")
                return resp.json()
            if n == 3:
                # The gate's FIRST identity re-read: FAILS - the router
                # is momentarily unreachable. No identity; carries
                # nothing; can never launder a replacement.
                raise sc._Degraded("models re-read failed")
            # n >= 4: the gate's SECOND identity re-read - the
            # replacement child B. This is the read the round-16
            # guard must reject against the probe's fingerprint.
            return replaced_models
        resp = await router.get(f"{base}{path}")
        if resp.status_code != 200:
            raise sc._Degraded(f"HTTP {resp.status_code} for {path}")
        return resp.json()

    monkeypatch.setattr(sc, "_get_json", get_swapped)

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        # The aux prefill ran; from here on the router is B: every
        # /slots read reports the new child's snapshot (slot 1 grown).
        moved["v"] = True
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    await sc.gate(
        model="", effort="", conversation_id=98,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
    )
    assert models_reads["n"] >= 4, (
        "the sequence under test never ran: the probe's two models "
        "reads, the failing first re-read, and the replacement "
        f"second re-read - got {models_reads['n']} reads"
    )
    saves = [(u, f) for u, f in router.posts if "action=save" in u]
    assert saves == [], (
        "the first identity re-read failed and the second reported the "
        "replacement child - the window pairs the old child's models "
        "entry with the new child's slot data and must be dropped "
        f"before attribution; the save must be skipped, got {saves}"
    )
    assert sc._SLOT_STATE[key]["conversation_id"] == 98, (
        "the identity-skip must still record the gate ownership"
    )
