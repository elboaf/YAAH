"""Issue #1349: the #1305 empty-reread guard never reached the other
two ledger write sites.

`read_ledger` swallows every read failure into `{}` - it never raises
(`OSError` included, documented in its own docstring). The flush path
(`_flush_inner`) learned this in the #1305 review round: an empty
reread is UNSAFE, so the checkpoint write is skipped and the on-disk
ledger (pin included) survives. Two other sites kept writing from a
failed reread:

1. `_gate_inner`'s BASE-save path: the save banks the pin via
   `_slot_action` -> `_bank_pin` BEFORE the ledger reread, so a failed
   reread (`{}`) upserts the BASE bin into an empty ledger and
   `_write_ledger` REPLACES the file - destroying the freshly banked
   pin, every sibling conversation's pin/bin/record, and the BASE
   entry itself.
2. `_record_post_task`'s ledger block: the same reread -> mutate
   `records` -> `_write_ledger` shape, which erases `pins` and `bins`
   on a failed reread.

Both sites now carry the same guard: an empty reread skips the write
outright. The BASE save itself (the slot action + pin bank) still
happened - only the ledger write is skipped, so the next gate
re-bootstraps if needed.

Test shape: the #1305 flush-path test (`test_flush_skips_checkpoint_write_
on_failed_reread`) applied to the BASE bootstrap and to the post-task
record. No network: every server touch is faked (same discipline as
test_issue_1148_slotcache_targeting.py).
"""

import json

import pytest

from backend.agent import slotcache as sc

TOOLS = [{"type": "function", "function": {"name": "bash"}}]

API = "http://h:8080/v1"
PRESET = "x2.m"
SP = "S" * 2000


class _FakeResp:
    """Minimal httpx-response stand-in (same shape as the #1148 file's)."""

    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


def _models_payload():
    return {
        "data": [
            {
                "id": "x2.m",
                "status": {"value": "loaded", "args": ["--port", "1"]},
            }
        ]
    }


def _test_boot():
    return sc.boot_fingerprint(_models_payload()["data"][0])


def _multi_slot_payload(id_task=5, n_prompts=(309, 55936)):
    return [
        {"id": i, "is_processing": False, "id_task": id_task,
         "n_prompt_tokens": n}
        for i, n in enumerate(n_prompts)
    ]


class _Router:
    """Scriptable stand-in for a 2-slot router (same discipline as the
    #1148 file's): canned slot snapshots, records every action POST,
    bumps only the targeted slot's id_task."""

    def __init__(self):
        self.models = _models_payload()
        self.slot = _multi_slot_payload()
        self.posts: list[tuple[str, str]] = []
        self.n_saved = 900  # a BASE-sized save, distinct from conv bins

    async def get(self, url, **kw):
        if "/v1/models" in url:
            return _FakeResp(200, self.models)
        if "/slots?" in url:
            return _FakeResp(200, self.slot)
        return _FakeResp(404)

    async def post(self, url, json=None, **kw):
        fname = (json or {}).get("filename", "")
        self.posts.append((url, fname))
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

        async def _post(base, id_slot, action, model, filename="",
                        api_key=None):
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


def _seed_full_ledger(tmp_path):
    """The seed the issue's repro describes: a sibling conv bin + pin
    (conv 61) and #971 records for conv 60 (the bootstrap anchor) and
    conv 61 - everything a failed-reread write would destroy."""
    boot = _test_boot()
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    prompt_key = base_name
    sc._write_ledger(API.rstrip("/"), PRESET, {
        "bins": [
            {"file": sc.conv_bin_name(61), "kind": "turn",
             "conversation_id": 61, "n_tokens": 900, "n_written": 900,
             "boot": boot, "id_task_at_save": 5,
             "prompt_key": prompt_key, "slot_target": 1, "ts": 1},
        ],
        "pins": {
            "61": {"slot": 1, "ts": 1},
            "60": {"slot": 0, "ts": 1},
        },
        "records": {
            "60": {"boot": boot, "slot_target": 0, "id_task_at_save": 5,
                   "prompt_key": prompt_key, "ts": 1},
            "61": {"boot": boot, "slot_target": 1, "id_task_at_save": 5,
                   "prompt_key": prompt_key, "ts": 1},
        },
    })


def _arm_flaky_read(monkeypatch, skip=1):
    """Arm a read_ledger stub that returns {} (read_ledger's OWN
    swallow shape) for a read made after the arm. ``skip`` reads after
    the arm land normally first: the re-probe's pin read
    (`_read_pin`, inside `_probe`) is one of them, so the empty read
    lands on the post-task block's own reread - the read under test."""
    real_read = sc._read_ledger_strict
    state = {"armed": False, "failed": False, "seen": 0}

    def flaky_read_ledger(api_base_, model_):
        if state["armed"]:
            state["seen"] += 1
            if state["seen"] > skip and not state["failed"]:
                state["failed"] = True
                return {}
        return real_read(api_base_, model_)

    monkeypatch.setattr(sc, "_read_ledger_strict", flaky_read_ledger)
    state["armed"] = True
    return state


def _arm_flaky_read_after_action(monkeypatch):
    """Test 1's arm: the empty read lands on the FIRST read made after
    a slot action completes - the BASE-save path's post-save reread.
    The save's own pin-bank read (inside the action) reads normally."""
    real_read = sc._read_ledger_strict
    real_action = sc._slot_action
    state = {"armed": False, "failed": False}

    async def armed_slot_action(*a, **kw):
        resp = await real_action(*a, **kw)
        state["armed"] = True
        return resp

    def flaky_read_ledger(api_base_, model_):
        if state["armed"] and not state["failed"]:
            state["failed"] = True
            return {}
        return real_read(api_base_, model_)

    monkeypatch.setattr(sc, "_slot_action", armed_slot_action)
    monkeypatch.setattr(sc, "_read_ledger_strict", flaky_read_ledger)
    return state


@pytest.mark.asyncio
async def test_base_save_skips_ledger_write_on_failed_reread(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """The BASE bootstrap's post-save reread fails: the ledger write
    must be SKIPPED, so the on-disk ledger - the pin the save just
    banked, the sibling's bin/pin/record - survives untouched. The
    save action itself (and its pin bank) still ran: only the ledger
    write is skipped."""
    router = _Router()
    router.install(monkeypatch)
    led = tmp_path / "led.json"
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: led)
    _seed_full_ledger(tmp_path)
    before = led.read_text("utf-8")
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        # The aux prefill's landing REPLACES slot 0's context at
        # prefill size (1200 -> 1600, sole footprint); slot 1 keeps
        # its old context untouched. The anchor record (conv 60,
        # slot 0, current prompt key, task id held) makes the save
        # attributable.
        router.slot = _multi_slot_payload(id_task=5, n_prompts=(1600, 55936))
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    state = _arm_flaky_read_after_action(monkeypatch)

    await sc.gate(
        model="", effort="", conversation_id=60,
        is_new_conversation=True, system_prompt=SP, tools=TOOLS,
    )

    # The save really ran and the failure really landed on its reread.
    saves = [f for u, f in router.posts if "action=save" in u]
    assert saves and saves[0] == base_name, (
        f"the BASE save must have run for {base_name}, got {router.posts}"
    )
    assert state["failed"], (
        "the flaky read must have armed on the save's reread"
    )

    # The on-disk ledger is byte-identical: the empty reread skipped
    # the write, so the freshly banked pin, the sibling's bin/pin and
    # every record survive.
    assert led.read_text("utf-8") == before, (
        "a failed reread must skip the BASE ledger write - the "
        "single-entry snapshot must not replace the on-disk ledger"
    )
    ledger = json.loads(before)
    assert "60" in ledger["pins"] and "61" in ledger["pins"]
    assert any(b["conversation_id"] == 61 for b in ledger["bins"])
    assert "61" in ledger["records"]


@pytest.mark.asyncio
async def test_record_post_task_skips_ledger_write_on_failed_reread(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """`_record_post_task`'s ledger block (reread -> mutate records ->
    write) carries the same guard: a failed reread skips the write, so
    the pins and bins already on disk survive."""
    router = _Router()
    router.install(monkeypatch)
    led = tmp_path / "led.json"
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: led)
    _seed_full_ledger(tmp_path)
    before = led.read_text("utf-8")

    # The in-process memory anchors the record: _record_post_task
    # returns None when there is no prior record to refresh (the
    # next gate treats the slot as cold - conservative), so the
    # ledger block is only reached with the memory populated.
    key = sc._state_key(API.rstrip("/"), PRESET)
    sc._SLOT_STATE[key] = {
        "boot": _test_boot(), "conversation_id": 60, "id_task": 5,
        "prompt_key": "sys-old.bin", "slot": 0,
    }

    # A save action lands first (the same shape as the gate/flush
    # call sites): it banks conv 60's pin in the ledger.
    await sc._slot_action(
        API.rstrip("/"), PRESET, 1, "save", filename="conv-60.bin",
        api_key="", conversation_id=60,
    )
    # Arm AFTER the action: the empty read lands on the post-task
    # block's reread - the read under test. The contract is
    # byte-identity from HERE: the failed reread must skip the
    # block's write, so nothing after the arm lands.
    state = _arm_flaky_read(monkeypatch)
    after_save = led.read_text("utf-8")

    recorded = await sc._record_post_task(
        API.rstrip("/"), PRESET, 60, "sys-x.bin",
        slot_target=1, api_key="",
    )

    assert state["failed"], (
        "the flaky read must have armed on the post-task block's reread"
    )
    assert recorded is not None
    # The on-disk ledger is untouched SINCE the save action: the empty
    # reread skipped the block's write, so no single-entry snapshot
    # replaced the file (the seed's pins and bins plus the pin the
    # save banked all survive). The in-process record still published
    # (the record itself is memory, not the ledger).
    assert led.read_text("utf-8") == after_save, (
        "a failed reread must skip the post-task ledger write"
    )
    ledger = json.loads(after_save)
    assert "60" in ledger["pins"] and "61" in ledger["pins"]
    assert any(b["conversation_id"] == 61 for b in ledger["bins"])

@pytest.mark.asyncio
async def test_bank_pin_skips_write_on_failed_ledger_read(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Issue #1349 review (finding 1): `_bank_pin`'s read-modify-write
    used `read_ledger`, whose failed read (OSError) is indistinguishable
    from a missing file - both yield {}. A transient failure there made
    the bank persist a pins-only snapshot, REPLACING the on-disk ledger
    (bins, records, every other pin) BEFORE the empty-reread guard could
    see anything; the guard then passed on the non-empty pin-only file.

    The bank now reads via `_read_ledger_strict`: a failed read (None)
    skips the write outright, so the seeded ledger survives byte-identical.
    A genuinely missing file still creates the ledger from nothing
    (first-pin creation preserved)."""
    router = _Router()
    router.install(monkeypatch)
    led = tmp_path / "led.json"
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: led)
    _seed_full_ledger(tmp_path)
    before = led.read_text("utf-8")

    # The failed read lands on the bank's OWN reread: _read_ledger_strict
    # returns None (the strict read's failed-read shape).
    real_strict = sc._read_ledger_strict
    state = {"failed": False}

    def strict_failing(api_base_, model_):
        if not state["failed"]:
            state["failed"] = True
            return None
        return real_strict(api_base_, model_)

    monkeypatch.setattr(sc, "_read_ledger_strict", strict_failing)

    sc._bank_pin(API.rstrip("/"), PRESET, 60, 0)

    assert state["failed"], "the strict read must have been called"
    # The on-disk ledger is byte-identical: the failed read skipped the
    # write, so the pins-only snapshot never replaced the file.
    assert led.read_text("utf-8") == before, (
        "a failed ledger read must skip the pin-bank write - the "
        "pins-only snapshot must not replace the on-disk ledger"
    )
    ledger = json.loads(before)
    assert "60" in ledger["pins"] and "61" in ledger["pins"]
    assert any(b["conversation_id"] == 61 for b in ledger["bins"])
    assert "61" in ledger["records"]


@pytest.mark.asyncio
async def test_bank_pin_creates_ledger_on_missing_file(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """The first-pin creation path is preserved: a GENUINELY missing
    ledger file (FileNotFoundError) still creates it from nothing - the
    strict read returns {} there, not None."""
    router = _Router()
    router.install(monkeypatch)
    led = tmp_path / "led.json"
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: led)
    assert not led.exists()

    sc._bank_pin(API.rstrip("/"), PRESET, 60, 1)

    assert led.exists(), "a missing ledger file must be created on first pin"
    ledger = json.loads(led.read_text("utf-8"))
    assert ledger["pins"]["60"] == {"slot": 1, "ts": ledger["pins"]["60"]["ts"]}


@pytest.mark.asyncio
async def test_empty_reread_publishes_confirmed_boot_slot_in_memory(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Issue #1349 review (finding 2): the empty-reread return used
    _own_gate(), which publishes the PRE-CALL PROBE's desk - but the
    save banked the pin for boot_slot, the CONFIRMED landing. Memory
    and pin disagreed; the next gate's probe prefers memory over the
    pin (boot + conversation match), so a restore could erase a
    sibling's desk and re-bank the wrong pin.

    The return now publishes boot_slot explicitly: memory names the
    confirmed desk, prompt_key stays None (no hot decision follows from
    an empty reread), and the ledger write stays skipped."""
    router = _Router()
    router.install(monkeypatch)
    led = tmp_path / "led.json"
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: led)
    # Seed WITHOUT a pin for conv 60: the pre-call probe then has no
    # memory and no pin, so biggest-desk selects slot 1 (55936) - the
    # probe's desk. The anchor record (conv 60, slot 0) still carries
    # the attribution, so the save lands on slot 0 (the sole footprint
    # after the aux prefill). Probe desk (1) != confirmed landing (0):
    # the exact disagreement this finding is about.
    boot = _test_boot()
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    sc._write_ledger(API.rstrip("/"), PRESET, {
        "bins": [
            {"file": sc.conv_bin_name(61), "kind": "turn",
             "conversation_id": 61, "n_tokens": 900, "n_written": 900,
             "boot": boot, "id_task_at_save": 5,
             "prompt_key": base_name, "slot_target": 1, "ts": 1},
        ],
        "pins": {"61": {"slot": 1, "ts": 1}},
        "records": {
            "60": {"boot": boot, "slot_target": 0, "id_task_at_save": 5,
                   "prompt_key": base_name, "ts": 1},
            "61": {"boot": boot, "slot_target": 1, "id_task_at_save": 5,
                   "prompt_key": base_name, "ts": 1},
        },
    })

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        # The aux prefill REPLACES slot 0's context at prefill size
        # (1200 -> 1600, sole footprint); slot 1 keeps its old context.
        # The anchor record (conv 60, slot 0) makes the save
        # attributable -> boot_slot == 0, while the PRE-CALL probe
        # selected slot 1 (biggest desk, no pin/memory for conv 60).
        router.slot = _multi_slot_payload(id_task=5, n_prompts=(1600, 55936))
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    state = _arm_flaky_read_after_action(monkeypatch)

    await sc.gate(
        model="", effort="", conversation_id=60,
        is_new_conversation=True, system_prompt=SP, tools=TOOLS,
    )

    assert state["failed"], "the flaky read must have armed on the save's reread"
    key = sc._state_key(API.rstrip("/"), PRESET)
    rec = sc._SLOT_STATE.get(key)
    assert rec is not None, "the empty-reread return must publish a record"
    assert rec["slot"] == 0, (
        f"memory must name the CONFIRMED boot slot (0), got {rec['slot']}"
    )
    assert rec["prompt_key"] is None, (
        "no hot decision may follow from an empty reread"
    )
    # The ledger write is still skipped: the seed survives plus the
    # pin the save banked (slot 0 - the confirmed landing), and NO
    # single-entry snapshot replaced the file: the sibling's bin,
    # record and pin are all still there.
    ledger = json.loads(led.read_text("utf-8"))
    assert ledger["pins"]["60"]["slot"] == 0, (
        "the save's pin bank must name the confirmed landing (0)"
    )
    assert "61" in ledger["pins"] and "61" in ledger["records"]
    assert any(b["conversation_id"] == 61 for b in ledger["bins"])
