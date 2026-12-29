"""Issue #1305: hard-pin each conversation to a dedicated slot.

The slotcache's slot selection was soft (#1148): in-process memory when
it is boot-valid, otherwise the biggest-desk guess - which can land a
conversation on a SIBLING's desk. This issue makes the address stable:
every successful slot action (save/restore) banks the targeted desk as
the conversation's PIN in the ledger; the probe selects the pinned desk
(when idle) before falling back to biggest-desk. The pin lives in the
ledger file, so it survives a backend restart, and it only names a desk
that exists in the observed snapshot, so a re-spawned child with fewer
slots never targets a phantom.

Occupied-pin policy (documented in _select_slot, tested here): a busy
pin desk is left alone - the selection degrades to the biggest idle desk
exactly like a missing pin. Evicting a sibling's mid-flight state is
destructive and never happens silently.

No network: every server touch is faked (same discipline as
test_issue_1148_slotcache_targeting.py).
"""

import json
from pathlib import Path

import pytest

from backend.agent import slotcache as sc

TOOLS = [{"type": "function", "function": {"name": "bash"}}]

API = "http://h:8080/v1"
PRESET = "x4.m"
SP = "S" * 2000


def _test_incidents(monkeypatch, tmp_path):
    """Redirect the incident log into tmp_path and return the log path
    (YAAH_INCIDENTS_DIR is the supported #1444 redirect; an explicit
    workspace path keeps its own log, so pass the empty workspace)."""
    import os

    from backend.agent import incidents as inc

    monkeypatch.setenv("YAAH_INCIDENTS_DIR", str(tmp_path / "inc"))
    return Path(tmp_path / "inc" / ".yaah" / "incidents.log")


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
                "id": "x4.m",
                "status": {"value": "loaded", "args": ["--port", "1"]},
            }
        ]
    }


def _slots_4(id_task=5, n_prompts=(309, 55936, 800, 21)):
    return [
        {"id": i, "is_processing": False, "id_task": id_task,
         "n_prompt_tokens": n}
        for i, n in enumerate(n_prompts)
    ]


class _Router:
    """Scriptable stand-in for a 4-slot router: serves canned slot
    snapshots, records every action POST (url + filename), bumps only
    the targeted slot's id_task (same discipline as #1148's fake)."""

    def __init__(self, n_slots=4):
        self.models = _models_payload()
        self.slot = _slots_4()
        # Round 9: names in this set make action=restore return 500 -
        # the way the real router fails on a bin file that no longer
        # exists (the failed-conv-fallback shape).
        self.fail_restores: set[str] = set()
        self.posts: list[tuple[str, str]] = []
        # Round 10 (CodeRabbit #1447): content tracking. Each desk
        # carries a content marker (the sibling swaps it), and the
        # router records the marker the SAVE POST captured from its
        # target desk - the content evidence a save test asserts on.
        self.desk_content: dict[int, str] = {
            s["id"]: f"desk{s['id']}-content" for s in _slots_4()
        }
        self.saved_content: list[tuple[int, str]] = []
        self.ticks: list[int] = []  # slot ids each post action targeted
        self.n_saved = 120
        self.n_slots = n_slots

    async def get(self, url, **kw):
        if "/v1/models" in url:
            return _FakeResp(200, self.models)
        if "/slots?" in url:
            return _FakeResp(200, self.slot)
        return _FakeResp(404)

    async def post(self, url, json=None, **kw):
        fname = (json or {}).get("filename", "")
        self.posts.append((url, fname))
        if "action=save" in url:
            target = int(url.split("/slots/")[1].split("?")[0])
            self.saved_content.append(
                (target, self.desk_content.get(target, ""))
            )
        if "action=restore" in url and fname in self.fail_restores:
            # Round 9: the router fails the restore (a bin file that no
            # longer exists) - the restore action does not tick.
            return _FakeResp(500, {"error": "Unable to restore slot"})
        target = int(url.split("/slots/")[1].split("?")[0])
        self.ticks.append(target)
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


def _actions(posts):
    return [u.split("action=")[1] for u, _ in posts]


def _slots_of(posts):
    return [u.split("/slots/")[1].split("?")[0] for u, _ in posts]


# ---------------------------------------------------------------------------
# Pure selection: the pin sits between the memory and biggest-desk
# ---------------------------------------------------------------------------


def test_select_slot_pin_wins_over_biggest_desk():
    """The pin outranks biggest-desk: the conversation's desk is its
    own address, not the desk with the most tokens on it."""
    slots = _slots_4()
    # Pin slot 3 (21 tokens - the SMALLEST desk); slot 1 is biggest.
    assert sc._select_slot(slots, None, "", pin=3)["id"] == 3


def test_select_slot_memory_still_outranks_pin():
    """A boot-valid in-process memory is the FRESHER observation and
    still wins over the pin."""
    slots = _slots_4()
    state = {"boot": "bootA", "slot": 2}
    assert sc._select_slot(slots, state, "bootA", pin=3)["id"] == 2


def test_select_slot_busy_pin_degrades_to_biggest_desk():
    """Occupied-pin policy: the pinned desk is mid-task (a sibling's
    completion is in flight). It is NOT evicted and NOT waited on - the
    selection degrades to the biggest idle desk, exactly like a missing
    pin."""
    slots = _slots_4()
    slots[3]["is_processing"] = True
    assert sc._select_slot(slots, None, "", pin=3)["id"] == 1


def test_select_slot_missing_pin_desk_degrades():
    """A pin naming a desk the child does not have (re-spawned with
    fewer slots) is ignored - never a phantom target."""
    slots = _slots_4(n_prompts=(309, 55936))  # only slots 0-1 exist
    assert sc._select_slot(slots, None, "", pin=3)["id"] == 1


def test_select_slot_no_pin_anything_falls_back():
    """pin=None keeps the pre-#1305 behavior (biggest-desk)."""
    slots = _slots_4()
    assert sc._select_slot(slots, None, "")["id"] == 1
    assert sc._select_slot(slots, None, "", pin=None)["id"] == 1


# ---------------------------------------------------------------------------
# Bank/read round trip (pure ledger, no HTTP)
# ---------------------------------------------------------------------------


def test_bank_and_read_pin_round_trip(monkeypatch, tmp_path):
    path = tmp_path / "led.json"
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: path)
    assert sc._read_pin(API.rstrip("/"), PRESET, 42) is None
    sc._bank_pin(API.rstrip("/"), PRESET, 42, 3)
    assert sc._read_pin(API.rstrip("/"), PRESET, 42) == 3
    # Re-banking the SAME desk is a no-op (no rewrite churn)...
    before = path.read_text("utf-8")
    sc._bank_pin(API.rstrip("/"), PRESET, 42, 3)
    assert path.read_text("utf-8") == before
    # ...but a move re-banks (the pin tracks the conversation's home).
    sc._bank_pin(API.rstrip("/"), PRESET, 42, 1)
    assert sc._read_pin(API.rstrip("/"), PRESET, 42) == 1


def test_pin_survives_a_backend_restart(monkeypatch, tmp_path):
    """The pin lives in the ledger FILE: clearing the in-process state
    (a backend restart) does not lose it."""
    path = tmp_path / "led.json"
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: path)
    sc._bank_pin(API.rstrip("/"), PRESET, 42, 2)
    sc.reset_state()
    assert sc._read_pin(API.rstrip("/"), PRESET, 42) == 2


def test_read_pin_tolerates_malformed_shapes(monkeypatch, tmp_path):
    path = tmp_path / "led.json"
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: path)
    path.write_text(json.dumps({"pins": "nope"}), "utf-8")
    assert sc._read_pin(API.rstrip("/"), PRESET, 42) is None
    path.write_text(
        json.dumps({"pins": {"42": {"slot": "3"}}}), "utf-8",
    )
    assert sc._read_pin(API.rstrip("/"), PRESET, 42) == 3  # str digit ok
    path.write_text(json.dumps({"pins": {"42": "junk"}}), "utf-8")
    assert sc._read_pin(API.rstrip("/"), PRESET, 42) is None


def test_bank_pin_write_failure_never_raises(monkeypatch, tmp_path, caplog):
    """Best-effort by contract: an unwritable ledger path degrades to a
    warning, never an exception (the turn must not break)."""
    def _boom(a, m):
        raise OSError("disk gone")

    monkeypatch.setattr(sc, "_ledger_path", _boom)
    with caplog.at_level("WARNING", logger="backend.agent.slotcache"):
        sc._bank_pin(API.rstrip("/"), PRESET, 42, 1)  # must not raise


# ---------------------------------------------------------------------------
# The gate: two conversations keep their own desks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_conversations_keep_own_slots_across_turns(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """THE acceptance criterion: two conversations on a 4-slot router
    each keep their own desk. Conv 42 banks slot 3 through its own
    bootstrap; conv 77 banks slot 1 (biggest-desk attribution); after a
    simulated backend restart (memory cleared), conv 42's next gate
    restores onto slot 3 - not onto slot 1 (biggest-desk), which is the
    sibling's desk."""
    router = _Router()
    router.n_saved = 900  # a BASE-sized save, distinct from conv bins
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")

    # Seed a BASE bin so conv 42's gate takes the RESTORE path (the
    # interesting one): the pin must direct the restore.
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    sc._write_ledger(API.rstrip("/"), PRESET, {
        # Round 10 (CodeRabbit #1447): the seeded BASE carries the
        # verified post-save receipt - eligibility requires it.
        "bins": [dict(
            file=base_name, kind="base", n_tokens=900, n_written=900,
            boot=sc.boot_fingerprint(router.models["data"][0]),
            id_task_at_save=5, prompt_key=base_name,
            attrib={"id_task": 5, "n_tokens": 900, "verified": True,
                    "ts": 1},
            ts=1,
        )],
    })

    hist42 = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i} " * 20}
        for i in range(8)
    ]
    # Conv 42 is pinned to slot 3 (its desk, the smallest one).
    sc._bank_pin(API.rstrip("/"), PRESET, 42, 3)
    # Conv 77 is pinned to slot 1 (the biggest desk).
    sc._bank_pin(API.rstrip("/"), PRESET, 77, 1)

    key = sc._state_key(API.rstrip("/"), PRESET)

    # --- Conv 42's gate: erase + restore must target slot 3. ---
    router.posts.clear()
    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
        history=hist42,
    )
    assert _actions(router.posts) == ["erase", "restore"], router.posts
    assert _slots_of(router.posts) == ["3", "3"], (
        f"conv 42's erase + restore must both target ITS pin (slot 3), "
        f"got {router.posts}"
    )

    # --- Conv 77's gate: erase + restore must target slot 1. ---
    # NO reset_state() here: the in-process memory is SHARED per
    # (api_base, preset) and still names conv 42's slot 3 from the gate
    # above (consecutive gates, no restart). The memory belongs to
    # another conversation, so it must NOT outrank conv 77's pin
    # (#1305 review): conv 77 selects by its own pin (slot 1).
    router.posts.clear()
    await sc.gate(
        model="", effort="", conversation_id=77,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
        history=hist42,
    )
    assert _actions(router.posts) == ["erase", "restore"], router.posts
    assert _slots_of(router.posts) == ["1", "1"], (
        f"conv 77's erase + restore must both target ITS pin (slot 1), "
        f"got {router.posts}"
    )

    # --- Backend restart: the in-process memory dies. ---
    sc.reset_state()
    assert key not in sc._SLOT_STATE

    # --- Conv 42's next gate still lands on slot 3, never slot 1. ---
    router.posts.clear()
    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
        history=hist42,
    )
    assert _actions(router.posts) == ["erase", "restore"], router.posts
    assert _slots_of(router.posts) == ["3", "3"], (
        f"after a restart conv 42 must restore from the LEDGER pin "
        f"(slot 3), not biggest-desk (slot 1 - the sibling's), "
        f"got {router.posts}"
    )
    # The ledger still carries both pins, unmoved.
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    assert ledger["pins"]["42"]["slot"] == 3
    assert ledger["pins"]["77"]["slot"] == 1


@pytest.mark.asyncio
async def test_gate_occupied_pin_falls_back_not_evicts(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """The pinned desk is mid-task: the gate must NOT erase/restore on
    it (eviction of a sibling's in-flight state) - it degrades to the
    biggest idle desk instead."""
    router = _Router()
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    sc._write_ledger(API.rstrip("/"), PRESET, {
        # Round 10 (CodeRabbit #1447): the seeded BASE carries the
        # verified post-save receipt - eligibility requires it.
        "bins": [dict(
            file=base_name, kind="base", n_tokens=900, n_written=900,
            boot=sc.boot_fingerprint(router.models["data"][0]),
            id_task_at_save=5, prompt_key=base_name,
            attrib={"id_task": 5, "n_tokens": 900, "verified": True,
                    "ts": 1},
            ts=1,
        )],
    })
    # Conv 42 pinned to slot 3, but slot 3 is BUSY (sibling in flight).
    router.slot = _slots_4()
    router.slot[3]["is_processing"] = True
    sc._bank_pin(API.rstrip("/"), PRESET, 42, 3)

    hist = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i} " * 20}
        for i in range(8)
    ]
    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
        history=hist,
    )
    assert _slots_of(router.posts) == ["1", "1"], (
        f"a busy pin desk must never be touched; the gate degrades to "
        f"biggest-desk (slot 1) for both the erase and the restore, "
        f"got {router.posts}"
    )


@pytest.mark.asyncio
async def test_slot_action_banks_pin_on_every_action(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Every successful save/restore banks its target desk as the pin -
    the pin tracks the conversation's real home, not a one-time choice."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    await sc._slot_action(
        API.rstrip("/"), PRESET, 2, "save", filename="conv-5.bin",
        conversation_id=5,
    )
    assert sc._read_pin(API.rstrip("/"), PRESET, 5) == 2
    # A later action on another desk moves the pin.
    await sc._slot_action(
        API.rstrip("/"), PRESET, 0, "restore", filename="conv-5.bin",
        conversation_id=5,
    )
    assert sc._read_pin(API.rstrip("/"), PRESET, 5) == 0


@pytest.mark.asyncio
async def test_action_without_conversation_id_banks_nothing(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """An action with no conversation_id (a persona-wide call) banks no
    pin - the pin is per-conversation, never global."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    await sc._slot_action(
        API.rstrip("/"), PRESET, 2, "save", filename="sys-x.bin",
    )
    assert sc._read_pin(API.rstrip("/"), PRESET, 5) is None

@pytest.mark.asyncio
async def test_flush_checkpoint_write_preserves_the_banked_pin(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1305 review: the successful save banks the target pin through
    _slot_action's OWN ledger write. _flush_inner read the ledger
    BEFORE the save; writing that stale snapshot back would erase the
    fresh pin (or restore the previous slot). The checkpoint write now
    rereads the ledger after the action, so the pin survives it."""
    router = _Router()
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    led = tmp_path / "led.json"

    # Seed: conv 42's old checkpoint (slot 3) and its OLD pin (slot 3).
    sc._write_ledger(API.rstrip("/"), PRESET, {
        "bins": [{
            "file": sc.conv_bin_name(42), "kind": "turn",
            "conversation_id": 42, "n_tokens": 900, "n_written": 900,
            "boot": sc.boot_fingerprint(router.models["data"][0]),
            "id_task_at_save": 5, "prompt_key": "old",
            "slot_target": 3, "ts": 1,
        }],
        "pins": {"42": {"slot": 3, "ts": 1}},
    })

    # The turn ran on slot 2: the in-process memory (the gate's own
    # action record for THIS conversation, THIS child) names it, and
    # the slot's observed size matches the usage measurement, so the
    # desk is attributable and the flush saves.
    key = sc._state_key(API.rstrip("/"), PRESET)
    boot = sc.boot_fingerprint(router.models["data"][0])
    sc._SLOT_STATE[key] = {
        "boot": boot, "conversation_id": 42, "id_task": 5,
        "prompt_key": None, "slot": 2,
    }
    router.slot[2]["n_prompt_tokens"] = 1234

    await sc.flush(
        model="", effort="", conversation_id=42, system_prompt=SP,
        usage={"prompt_tokens": 1234}, tools=TOOLS, history=[],
    )

    assert _slots_of(router.posts) == ["2"], (
        f"the flush must save on the conversation's desk (slot 2), "
        f"got {router.posts}"
    )
    ledger = json.loads(led.read_text("utf-8"))
    assert ledger["pins"]["42"]["slot"] == 2, (
        "the checkpoint write must not clobber the pin the save just "
        f"banked - got {ledger['pins']}"
    )
    entry = next(b for b in ledger["bins"]
                 if b["file"] == sc.conv_bin_name(42))
    assert entry["slot_target"] == 2 and entry["n_tokens"] == 900


@pytest.mark.asyncio
async def test_flush_skips_checkpoint_write_on_failed_reread(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1305 review round: read_ledger never raises - it swallows
    OSError/ValueError into {}. The except-OSError guard around the
    flush reread therefore never fired, and a failed reread (file
    unreadable at that instant) passed {} into _upsert_bin: the
    subsequent _write_ledger REPLACED the file with the single-entry
    snapshot, erasing the freshly banked pin and every other entry
    even though the file on disk still held them. The flush now
    treats an empty reread as unsafe and skips the checkpoint write:
    the banked pin and the old ledger stay untouched on disk."""
    router = _Router()
    router.n_saved = 900
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    led = tmp_path / "led.json"

    # Seed: conv 42's banked pin (slot 2) and an old entry for conv 9.
    sc._write_ledger(API.rstrip("/"), PRESET, {
        "bins": [{
            "file": sc.conv_bin_name(9), "kind": "turn",
            "conversation_id": 9, "n_tokens": 300, "n_written": 300,
            "boot": sc.boot_fingerprint(router.models["data"][0]),
            "id_task_at_save": 5, "prompt_key": "old",
            "slot_target": 1, "ts": 1,
        }],
        "pins": {"42": {"slot": 2, "ts": 1}},
    })
    before = led.read_text("utf-8")

    # The save succeeds (pin banked), but the flush's reread FAILS:
    # the read is made unreadable after the banked-pin write landed.
    key = sc._state_key(API.rstrip("/"), PRESET)
    boot = sc.boot_fingerprint(router.models["data"][0])
    sc._SLOT_STATE[key] = {
        "boot": boot, "conversation_id": 42, "id_task": 5,
        "prompt_key": None, "slot": 2,
    }
    router.slot[2]["n_prompt_tokens"] = 1234

    # Fail the FIRST ledger read that happens AFTER the save action
    # landed (the pin bank and the pre-save reads work normally):
    # that read is the flush's checkpoint-write reread.
    real_read_ledger = sc._read_ledger_strict
    state = {"armed": False, "failed": False}
    real_slot_action = sc._slot_action
    real_write_ledger = sc._write_ledger
    async def armed_slot_action(*a, **kw):
        resp = await real_slot_action(*a, **kw)
        state["armed"] = True
        return resp
    def flaky_read_ledger(api_base_, model_):
        # Simulate the strict reader's failed-read shape: a failed read
        # returns None (issue #1349 review - the flush reread went from
        # read_ledger's {} swallow to _read_ledger_strict's None).
        if state["armed"] and not state["failed"]:
            state["failed"] = True
            return None
        return real_read_ledger(api_base_, model_)
    def armed_write_ledger(api_base_, model_, ledger_):
        if state["armed"]:
            state["wrote"] = ledger_
        return real_write_ledger(api_base_, model_, ledger_)
    monkeypatch.setattr(sc, "_slot_action", armed_slot_action)
    monkeypatch.setattr(sc, "_read_ledger_strict", flaky_read_ledger)
    monkeypatch.setattr(sc, "_write_ledger", armed_write_ledger)

    await sc.flush(
        model="", effort="", conversation_id=42, system_prompt=SP,
        usage={"prompt_tokens": 1234}, tools=TOOLS, history=[],
    )

    # The ledger file is byte-identical: the failed reread skipped the
    # checkpoint write, so the pin and the conv-9 entry survive.
    assert led.read_text("utf-8") == before, (
        "a failed reread must skip the checkpoint write - the "
        "single-entry snapshot must not replace the on-disk ledger"
    )
    ledger = json.loads(before)
    assert ledger["pins"]["42"]["slot"] == 2
    assert any(b.get("conversation_id") == 9 for b in ledger["bins"])
    # The failure really landed on the flush's reread: the save
    # action ran, the armed read failed exactly once, and no ledger
    # write happened afterwards (the checkpoint write was skipped).
    assert state["armed"], "the save action never ran"
    assert state["failed"], "the armed reread never failed"
    assert state.get("wrote") is None, (
        "no ledger write may follow an empty reread"
    )


# ---------------------------------------------------------------------------
# The live router's status-less shape: the pin is the attribution
# ---------------------------------------------------------------------------


def _statusless_models_payload():
    """The live router's flat OpenAI-style /v1/models entry: NO status
    field at all (verified live 2026-12-22 against 192.168.1.170:8080).
    No child identity to fingerprint - boot_fingerprint is None."""
    return {"data": [{"id": PRESET}]}


@pytest.mark.asyncio
async def test_statusless_bootstrap_attributes_the_observed_pin(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """THE live-shape regression: on a status-less router the bootstrap
    landing used to be unattributable (two missing fingerprints are not
    same-child evidence - #1304 review), so the BASE save never fired,
    no save action ever ran, and the pin was NEVER banked - every
    turn's selection fell to biggest-desk and every massive
    conversation paid full prefill. The pin is IDENTITY-FREE desk
    evidence: when the pinned desk is observed in the post-probe
    snapshot, the conversation's desk is established and the BASE save
    lands on it, banking the pin."""
    router = _Router()
    router.models = _statusless_models_payload()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")

    # The aux bootstrap prefill is a real model call: fake it (the
    # bootstrap's landing is observed on the router's own snapshot,
    # which this test pins by hand below). The fake ALSO records the
    # prefill's footprint (review hardening #1447): the pinned desk's
    # observed size changes across the window - the way a real
    # router's /slots snapshot reports it after the aux call.
    # Review round 3 (CodeRabbit #1447): a real bootstrap completion
    # ADVANCES the landing desk's id_task (the router mints a fresh
    # task id per completion), so the fake ticks slot 3's task id
    # alongside the size change. Review round 4: the router's ids
    # need not start near zero. Review round 6 (CodeRabbit #1447):
    # the tick is exactly +1 - one completion is the whole window -
    # the round-6 single-completion shape the guard requires.
    async def _fake_chat(*a, **kw):
        router.slot = [
            dict(
                s,
                n_prompt_tokens=(900 if s.get("id") == 3
                                 else s.get("n_prompt_tokens")),
                id_task=((s.get("id_task") or 0) + 1 if s.get("id") == 3
                         else s.get("id_task")),
            )
            for s in router.slot
        ]
        return {"choices": [{"message": {"content": ""}}]}
    monkeypatch.setattr("backend.agent.model_client.chat", _fake_chat)

    # Conv 42 is pinned to slot 3 (its desk, not the biggest one).
    sc._bank_pin(API.rstrip("/"), PRESET, 42, 3)

    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt=SP, tools=TOOLS,
        history=[],
    )
    posts_before = router.posts

    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    assert (
        "http://h:8080/slots/3?action=save", base_name
    ) in posts_before, (
        f"the status-less bootstrap must save the observed pinned desk: "
        f"{posts_before}"
    )
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    assert sc._read_pin(API.rstrip("/"), PRESET, 42) == 3
    assert any(b["file"] == base_name and b["kind"] == "base"
               for b in ledger["bins"]), ledger["bins"]


@pytest.mark.asyncio
async def test_statusless_bootstrap_skips_when_sibling_moves_pinned_desk(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Review round 2 (CodeRabbit #1447): a sole size change on the
    pinned desk is not landing evidence BY ITSELF. The bootstrap could
    run on ANOTHER desk with no size change (an equal-size landing
    leaves no footprint of its own) while a sibling completion changes
    the PINNED desk's size and ticks its task id before the post-probe
    reads - the sole-change check would then accept the sibling's
    footprint as the prefill's landing and bank the sibling's state as
    the persona's BASE. The pinned desk must also be UNDISTURBED
    across the window (task id held): a moved id_task is sibling
    activity, and the save is skipped with the gate owned."""
    router = _Router()
    router.models = _statusless_models_payload()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")

    # The aux bootstrap prefill runs elsewhere and leaves NO size
    # footprint; a sibling completion changes the pinned desk's (slot
    # 3) size mid-window - before the post-probe reads the snapshot.
    # Review round 3 (CodeRabbit #1447): the sibling does NOT tick
    # id_task here - the round-2 fake ticked it, which made the
    # round-2 undisturbed check fire for the wrong reason. The
    # round-3 guard requires a POSITIVE task-id advance on the pinned
    # desk (the bootstrap's own landing); a sibling's un-ticked size
    # change must not pass.
    async def _fake_chat(*a, **kw):
        router.slot = [
            dict(s, n_prompt_tokens=999)
            if s.get("id") == 3 else dict(s)
            for s in router.slot
        ]
        return {"choices": [{"message": {"content": ""}}]}
    monkeypatch.setattr("backend.agent.model_client.chat", _fake_chat)

    # Conv 42 is pinned to the desk the sibling moved.
    sc._bank_pin(API.rstrip("/"), PRESET, 42, 3)

    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt=SP, tools=TOOLS,
        history=[],
    )
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    assert not any(
        fname == base_name and "action=save" in url
        for url, fname in router.posts
    ), (
        f"the sibling's footprint on the pinned desk was saved as "
        f"BASE: {router.posts}"
    )
    # The skip keeps the gate owned (the flush can still checkpoint),
    # same contract as the other attribution skips.
    assert (
        sc._SLOT_STATE[sc._state_key(API.rstrip("/"), PRESET)][
            "conversation_id"
        ]
        == 42
    ), "the sibling-move skip must publish gate ownership for conv 42"


@pytest.mark.asyncio
async def test_statusless_bootstrap_retains_when_pinned_desk_has_no_footprint(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Review hardening (CodeRabbit #1447): the pin names WHERE the
    conversation's desk is; it does not prove the bootstrap prefill
    LANDED there. The aux call carries no slot target (the OpenAI-style
    API has none), so a stale pin can name a desk a sibling re-served -
    the idle-pin observation alone would photograph the sibling's
    content as the persona's BASE. The pinned desk's observed size must
    CHANGE across the bootstrap window (and be the ONLY desk that
    changed): no footprint -> skip, gate owned."""
    router = _Router()
    router.models = _statusless_models_payload()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")

    # The prefill leaves NO footprint: the snapshot is unchanged across
    # the window (the fake chat does not touch the slots).
    async def _fake_chat(*a, **kw):
        return {"choices": [{"message": {"content": ""}}]}
    monkeypatch.setattr("backend.agent.model_client.chat", _fake_chat)

    # Conv 42 is pinned to slot 3 (observed idle in the post-probe).
    sc._bank_pin(API.rstrip("/"), PRESET, 42, 3)

    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt=SP, tools=TOOLS,
        history=[],
    )
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    assert not any(
        fname == base_name and "action=save" in url
        for url, fname in router.posts
    ), f"no-footprint pinned desk was photographed as BASE: {router.posts}"
    # The skip keeps the gate owned (the flush can still checkpoint).
    assert (
        sc._SLOT_STATE[sc._state_key(API.rstrip("/"), PRESET)][
            "conversation_id"
        ]
        == 42
    ), "the no-footprint skip must publish gate ownership for conv 42"


@pytest.mark.asyncio
async def test_statusless_bootstrap_skips_when_pinned_desk_is_busy(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Review finding (c1): the pin attribution needs an IDLE pinned
    desk. The slot lock does not hold other chats' model calls, so a
    desk the pin names can turn BUSY mid-window - a sibling's
    completion in flight. Photographing it as BASE publishes a
    stranger's state to every later conversation, the exact wrong-BASE
    harm the #1304 guard exists to prevent. The flush side already
    retains on a busy sibling (Round 12); the bootstrap's pin path
    must hold the same line: busy pinned desk -> skip, gate owned.
    (Review round 5: the busy check moved from the pin_desk selection
    into the attribution guard's _pin_still_busy - same skip, same
    gate ownership, and the log line now names the busy desk as its
    own unattributable evidence.)"""
    router = _Router()
    router.models = _statusless_models_payload()
    # The pinned desk (slot 3) is mid-task in the post-probe snapshot.
    router.slot = [
        dict(s, is_processing=(s["id"] == 3)) for s in router.slot
    ]
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")

    async def _fake_chat(*a, **kw):
        return {"choices": [{"message": {"content": ""}}]}
    monkeypatch.setattr("backend.agent.model_client.chat", _fake_chat)

    # Conv 42 is pinned to the busy slot 3.
    sc._bank_pin(API.rstrip("/"), PRESET, 42, 3)

    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt=SP, tools=TOOLS,
        history=[],
    )
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    assert not any(
        fname == base_name and "action=save" in url
        for url, fname in router.posts
    ), f"busy pinned desk was photographed as BASE: {router.posts}"
    # The skip must leave the gate OWNED (review nitpick): the busy-pin
    # branch calls _own_gate() before the early return, so the turn-end
    # flush can still checkpoint. Without this assertion, deleting the
    # _own_gate() call would still pass - and _flush_inner would then
    # skip the checkpoint because the state no longer names conv 42.
    assert (
        sc._SLOT_STATE[sc._state_key(API.rstrip("/"), PRESET)][
            "conversation_id"
        ]
        == 42
    ), "the busy-pin skip must publish gate ownership for conv 42"


@pytest.mark.asyncio
async def test_statusless_bootstrap_without_observed_pin_still_skips(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """The #1304 guard survives the fix: with NO pin (or a pin naming a
    desk the snapshot does not observe), the status-less bootstrap
    landing stays unattributable and the BASE save is skipped - the
    identity guard is bypassed ONLY by a positively observed pin."""
    router = _Router()
    router.models = _statusless_models_payload()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")

    async def _fake_chat(*a, **kw):
        return {"choices": [{"message": {"content": ""}}]}
    monkeypatch.setattr("backend.agent.model_client.chat", _fake_chat)
    # No pin banked at all.

    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt=SP, tools=TOOLS,
        history=[],
    )
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    assert not any(
        fname == base_name and "action=save" in url
        for url, fname in router.posts
    ), f"unattributed status-less bootstrap saved: {router.posts}"
    # Same ownership check as the busy-pin test (review nitpick): the
    # no-pin skip keeps the gate owned for the turn-end flush.
    assert (
        sc._SLOT_STATE[sc._state_key(API.rstrip("/"), PRESET)][
            "conversation_id"
        ]
        == 42
    ), "the no-pin skip must publish gate ownership for conv 42"


@pytest.mark.asyncio
async def test_statusless_bootstrap_saves_when_completion_advances_pinned_task(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Review round 3 (CodeRabbit #1447): a REAL bootstrap completion
    ADVANCES the landing desk's id_task (the router mints a fresh task
    id per completion). The round-2 undisturbed-task-id check (id_task
    must HOLD) would skip the save the pin attribution exists to make -
    the positive regression. The pinned desk's task id advancing (with
    the sole size footprint and no other mover) IS the landing
    evidence: the BASE save lands on the pinned desk and the pin
    survives. Review round 6 (CodeRabbit #1447): the advance is
    exactly +1 - ONE completion is the whole window - the shape the
    round-6 single-completion guard requires."""
    router = _Router()
    router.models = _statusless_models_payload()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")

    # The aux bootstrap prefill lands on the pinned desk (slot 3):
    # its observed size grows AND its id_task advances by exactly one
    # - the way a real router reports the desk after serving one
    # completion.
    async def _fake_chat(*a, **kw):
        router.slot = [
            dict(
                s,
                n_prompt_tokens=(900 if s.get("id") == 3
                                 else s.get("n_prompt_tokens")),
                id_task=((s.get("id_task") or 0) + 1 if s.get("id") == 3
                         else s.get("id_task")),
            )
            for s in router.slot
        ]
        return {"choices": [{"message": {"content": ""}}]}
    monkeypatch.setattr("backend.agent.model_client.chat", _fake_chat)

    # Conv 42 is pinned to slot 3 (its desk, not the biggest one).
    sc._bank_pin(API.rstrip("/"), PRESET, 42, 3)

    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt=SP, tools=TOOLS,
        history=[],
    )
    posts_before = router.posts

    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    assert (
        "http://h:8080/slots/3?action=save", base_name
    ) in posts_before, (
        f"the advancing-task pinned desk (a real completion) must still "
        f"save: {posts_before}"
    )
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    assert sc._read_pin(API.rstrip("/"), PRESET, 42) == 3
    assert any(b["file"] == base_name and b["kind"] == "base"
               for b in ledger["bins"]), ledger["bins"]


@pytest.mark.asyncio
async def test_statusless_bootstrap_skips_when_task_ids_are_missing(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Review round 3 (CodeRabbit #1447): two MISSING id_task values
    compare equal - the round-2 undisturbed check passed vacuously, so
    a sibling that changes the pinned desk's size at an equal task id
    (or with the bootstrap landing elsewhere at equal size) slipped
    past. Without an ADVANCED task id on the pinned desk there is no
    positive landing evidence: skip the BASE save, keep the gate
    owned."""
    router = _Router()
    router.models = _statusless_models_payload()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")

    # Strip every id_task: the router's snapshot carries none (the
    # status-less shape's task ids are absent/unmappable).
    router.slot = [dict(s, id_task=None) for s in router.slot]

    # The pinned desk's size grows across the window (the only size
    # change) but NO task id ever advances - the size change alone
    # cannot say the prefill landed there.
    async def _fake_chat(*a, **kw):
        router.slot = [
            dict(s, n_prompt_tokens=(999 if s.get("id") == 3
                                     else s.get("n_prompt_tokens")))
            for s in router.slot
        ]
        return {"choices": [{"message": {"content": ""}}]}
    monkeypatch.setattr("backend.agent.model_client.chat", _fake_chat)

    # Conv 42 is pinned to the desk that grew.
    sc._bank_pin(API.rstrip("/"), PRESET, 42, 3)

    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt=SP, tools=TOOLS,
        history=[],
    )
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    assert not any(
        fname == base_name and "action=save" in url
        for url, fname in router.posts
    ), (
        f"the missing-task-id pinned desk was saved as BASE without "
        f"landing evidence: {router.posts}"
    )
    # The skip keeps the gate owned (the flush can still checkpoint).
    assert (
        sc._SLOT_STATE[sc._state_key(API.rstrip("/"), PRESET)][
            "conversation_id"
        ]
        == 42
    ), "the missing-task-id skip must publish gate ownership for conv 42"


@pytest.mark.asyncio
async def test_statusless_bootstrap_skips_when_sibling_ticks_other_task(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Review round 3 (CodeRabbit #1447): the pinned desk's task id
    advancing is landing evidence ONLY while NO other desk's task id
    moved. A sibling request ticks the id of the desk it touches - a
    second mover during the window makes the pinned desk's advance
    indistinguishable from sibling activity, and the save is skipped
    with the gate owned."""
    router = _Router()
    router.models = _statusless_models_payload()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")

    # The pinned desk (slot 3) grows and its task advances, AND a
    # sibling ticks slot 0's task mid-window.
    async def _fake_chat(*a, **kw):
        router.slot = [
            dict(
                s,
                n_prompt_tokens=(900 if s.get("id") == 3
                                 else s.get("n_prompt_tokens")),
                id_task=((s.get("id_task") or 0) + 1
                         if s.get("id") in (3, 0) else s.get("id_task")),
            )
            for s in router.slot
        ]
        return {"choices": [{"message": {"content": ""}}]}
    monkeypatch.setattr("backend.agent.model_client.chat", _fake_chat)

    # Conv 42 is pinned to the desk that grew.
    sc._bank_pin(API.rstrip("/"), PRESET, 42, 3)

    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt=SP, tools=TOOLS,
        history=[],
    )
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    assert not any(
        fname == base_name and "action=save" in url
        for url, fname in router.posts
    ), (
        f"a sibling-ticked window saved the pinned desk as BASE: "
        f"{router.posts}"
    )
    assert (
        sc._SLOT_STATE[sc._state_key(API.rstrip("/"), PRESET)][
            "conversation_id"
        ]
        == 42
    ), "the sibling-mover skip must publish gate ownership for conv 42"


@pytest.mark.asyncio
async def test_statusless_flush_retains_when_pin_agrees_with_probe(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Review round 2 (CodeRabbit #1447): the pin-agreement exemption
    is RETIRED. On a status-less router _select_slot already prefers
    the idle pin, so pin agreement REPEATS the selection - it does not
    establish where the completed request ran. With no unique
    completion measurement (usage absent) the agreement is the only
    attribution, and the completion may have run on another desk:
    photographing the agreed desk can overwrite the checkpoint with a
    sibling's state. The #1304 retain stands unconditionally; a unique
    measurement still saves (the identified branch above)."""
    router = _Router()
    router.n_saved = 900
    router.models = _statusless_models_payload()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")

    # Conv 42's pin: slot 1. The probe's selection (memory dead, pin
    # idle) lands on slot 1 too - the agreement shape the exemption
    # used to save on.
    sc._bank_pin(API.rstrip("/"), PRESET, 42, 1)
    key = sc._state_key(API.rstrip("/"), PRESET)
    # Gate ownership with NO usable child identity (boot None) - the
    # shape a status-less gate publishes.
    sc._SLOT_STATE[key] = {
        "boot": None, "conversation_id": 42, "id_task": 5,
        "prompt_key": None, "slot": 1,
    }
    router.posts.clear()
    await sc.flush(
        model="", effort="", conversation_id=42, system_prompt=SP,
        usage=None,  # no measurement: the pin is the only desk evidence
        tools=TOOLS, history=[],
    )
    assert not any(
        fname == sc.conv_bin_name(42) and "action=save" in url
        for url, fname in router.posts
    ), (
        f"pin agreement alone saved the conversation checkpoint: "
        f"{router.posts}"
    )
    # The retain publishes no prompt head (round 15) and keeps the
    # pin: the conversation's home is not re-banked onto a stranger's
    # desk.
    assert sc._read_pin(API.rstrip("/"), PRESET, 42) == 1


@pytest.mark.asyncio
async def test_statusless_flush_retains_when_pin_agrees_but_measurement_unmatched(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Review hardening (CodeRabbit #1447): the pin-agreement exemption
    holds ONLY while no measurement exists. With a measurement present
    but matching ZERO desks (identified None), the selected desk does
    NOT hold the turn's measured content - photographing it overwrites
    the checkpoint with a stranger's state. The pin agreement repeats
    _select_slot's own pin preference in that shape; it is not landing
    evidence. Retain (#1304 shape)."""
    router = _Router()
    router.n_saved = 900
    router.models = _statusless_models_payload()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")

    # Conv 42's pin: slot 1. The probe's selection lands on slot 1.
    sc._bank_pin(API.rstrip("/"), PRESET, 42, 1)
    key = sc._state_key(API.rstrip("/"), PRESET)
    sc._SLOT_STATE[key] = {
        "boot": None, "conversation_id": 42, "id_task": 5,
        "prompt_key": None, "slot": 1,
    }
    router.posts.clear()
    # usage carries a measurement (99999) that matches NO desk's
    # observed size - the turn's content is not on any desk.
    await sc.flush(
        model="", effort="", conversation_id=42, system_prompt=SP,
        usage={"prompt_tokens": 99999}, tools=TOOLS, history=[],
    )
    assert not any(
        fname == sc.conv_bin_name(42) and "action=save" in url
        for url, fname in router.posts
    ), f"pin agreement with an unmatched measurement saved: {router.posts}"


@pytest.mark.asyncio
async def test_statusless_flush_retains_when_pin_disagrees(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """The guard's other half: no pin names the probe's selection - the
    conversation's desk is NOT established by the pin, and the retain
    stands exactly as before (the #1304 shape)."""
    router = _Router()
    router.models = _statusless_models_payload()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    # A pin for ANOTHER conversation (slot 1) - conv 42 has none, and
    # the probe's selection is slot 1 (biggest desk): the pin-agreement
    # check reads conv 42's own pin (None), never the sibling's.
    sc._bank_pin(API.rstrip("/"), PRESET, 77, 1)
    key = sc._state_key(API.rstrip("/"), PRESET)
    sc._SLOT_STATE[key] = {
        "boot": None, "conversation_id": 42, "id_task": 5,
        "prompt_key": None, "slot": 1,
    }
    router.posts.clear()
    await sc.flush(
        model="", effort="", conversation_id=42, system_prompt=SP,
        usage=None, tools=TOOLS, history=[],
    )
    assert not any(
        fname == sc.conv_bin_name(42) and "action=save" in url
        for url, fname in router.posts
    ), f"unpinned status-less flush saved: {router.posts}"


@pytest.mark.asyncio
async def test_statusless_bootstrap_two_completions_on_pinned_slot_skip(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Review round 4 (CodeRabbit #1447): the round-3 guard checks the
    pinned desk's id_task CHANGED and no OTHER desk's id_task moved -
    but it never says which request last used the pinned slot. A
    sibling can finish ON the pinned slot before the post-probe: the
    router mints a fresh id_task per completion, so the sibling's
    advance satisfies the "advanced" check even though the sibling,
    not the bootstrap, last touched the desk. The round-3 guard then
    saves the sibling's state as the persona's BASE.

    The regression the bot asked for: TWO sequential completions on
    the pinned slot touching the bootstrap window. Review round 6
    (CodeRabbit #1447) moved this test to the shape the round-5
    landing probe closes: the sibling finishes AFTER the prefill's
    own advance but BEFORE the landing probe's snapshot is served, so
    the probe photographs the CUMULATIVE state - the window's total
    advance is two, proving a second request shared the desk with the
    prefill. The BASE save is skipped and gate ownership is published -
    a missing BASE costs one prefill; a wrong BASE costs every later
    conversation.

    Review round 5 (CodeRabbit #1447) superseded the old bounded
    limit: the LANDING PROBE (a /slots read taken right after the aux
    prefill, inside the window's slot lock) separates the window's own
    landing from a sibling's post-prefill completion. The pinned desk
    must hold the landing probe's task id AND size at the post-probe."""
    router = _Router()
    router.models = _statusless_models_payload()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")

    # The aux bootstrap prefill lands on the pinned desk (slot 3):
    # size footprint + exactly ONE task advance - the prefill's own
    # completion (each completion advances id_task by exactly one).
    async def _fake_chat(*a, **kw):
        # The bootstrap's own landing: size footprint + task advance.
        router.slot = [
            dict(
                s,
                n_prompt_tokens=(900 if s.get("id") == 3
                                 else s.get("n_prompt_tokens")),
                id_task=((s.get("id_task") or 0) + 1
                         if s.get("id") == 3 else s.get("id_task")),
            )
            for s in router.slot
        ]
        return {"choices": [{"message": {"content": ""}}]}
    monkeypatch.setattr("backend.agent.model_client.chat", _fake_chat)

    # Conv 42 is pinned to the slot both completions touch.
    sc._bank_pin(API.rstrip("/"), PRESET, 42, 3)

    # The sibling's REAL completion finishes on the SAME pinned desk
    # AFTER the window's opening observation (the pre-call probe) but
    # BEFORE the prefill's own advance is observed: the tick fires on
    # the gate's LANDING-PROBE read - taken right after the prefill
    # returned - no: the prefill lands FIRST (the fake chat applies
    # it), then the sibling's tick lands BEFORE the landing probe
    # serves its snapshot. The window's TOTAL advance is two, not
    # one: the desk served another request in the same breath as the
    # prefill, and the landing probe photographs the CUMULATIVE state
    # (prefill's footprint + the sibling's tick) - indistinguishable
    # from a clean window in every observation the guard collects.
    reads = {"n": 0}
    _orig_get = router.get

    async def _get_with_sibling_before_landing(url, **kw):
        if "/slots?" in url:
            reads["n"] += 1
            if reads["n"] == 2:
                # Read order inside the gate: pre-call probe (1 -
                # serves the CLEAN opening, id_task 5), landing probe
                # (2 - the sibling's tick fires BEFORE this read is
                # served: the prefill has landed at id_task 6, and
                # the tick carries it to 7 before the probe sees it).
                router.slot = [
                    dict(
                        s,
                        id_task=((s.get("id_task") or 0) + 1
                                 if s.get("id") == 3
                                 else s.get("id_task")),
                    )
                    for s in router.slot
                ]
        return await _orig_get(url, **kw)

    monkeypatch.setattr(router, "get", _get_with_sibling_before_landing)

    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt=SP, tools=TOOLS,
        history=[],
    )
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    # Round 6: the window carried TWO completions on the pinned desk
    # (advance of two), and the landing probe - a separate HTTP read -
    # photographed the cumulative state. The guard cannot attribute
    # the landing: the save skips and gate ownership is published.
    assert not any(
        fname == base_name and "action=save" in url
        for url, fname in router.posts
    ), f"pre-landing-probe sibling was photographed as BASE: {router.posts}"
    assert (
        sc._SLOT_STATE[sc._state_key(API.rstrip("/"), PRESET)][
            "conversation_id"
        ]
        == 42
    ), "the pre-landing-probe skip must publish gate ownership for conv 42"
    assert sc._read_pin(API.rstrip("/"), PRESET, 42) == 3
@pytest.mark.asyncio
async def test_statusless_bootstrap_during_window_sibling_skip(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Review round 5 (CodeRabbit #1447) - the demanded regression:
    TWO completions during the bootstrap window. The aux prefill lands
    on the pinned slot first (size footprint + task advance), then a
    sibling finishes on the SAME pinned slot AFTER the prefill but
    BEFORE the post-probe: a second task advance at an unchanged size.

    The cumulative post-probe snapshot carries both advances and the
    round-4 checks cannot tell which advance was the prefill's - the
    pre-window tick shape and this shape look identical in it. The
    LANDING PROBE separates them: the /slots read taken right after the
    aux prefill (inside the window's slot lock) observes the desk's
    state BEFORE the sibling's completion lands. The pinned desk must
    hold the landing probe's task id AND size at the post-probe; the
    sibling's post-prefill tick breaks the match, so the BASE save is
    skipped and the gate ownership published - the sibling's state is
    never photographed as the persona's BASE."""
    router = _Router()
    router.models = _statusless_models_payload()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")

    # The aux bootstrap prefill lands on the pinned desk (slot 3):
    # size footprint + task advance.
    async def _fake_chat(*a, **kw):
        router.slot = [
            dict(
                s,
                n_prompt_tokens=(900 if s.get("id") == 3
                                 else s.get("n_prompt_tokens")),
                id_task=((s.get("id_task") or 0) + 7
                         if s.get("id") == 3 else s.get("id_task")),
            )
            for s in router.slot
        ]
        return {"choices": [{"message": {"content": ""}}]}
    monkeypatch.setattr("backend.agent.model_client.chat", _fake_chat)

    # Conv 42 is pinned to the slot both completions touch.
    sc._bank_pin(API.rstrip("/"), PRESET, 42, 3)

    # The SIBLING's completion lands AFTER the prefill: a second task
    # advance on the same desk at an unchanged size. The landing probe
    # (the gate's own /slots read right after the aux prefill) must
    # observe the desk BEFORE this tick - so the fake chat schedules
    # the sibling tick to fire when the gate reads /slots AFTER the
    # prefill completed. The _Router.get hook below applies it on the
    # FIRST /slots read that follows the prefill.
    # Read order of /slots inside the gate: pre-call probe (1),
    # landing probe (2), post-probe (3). The sibling's tick fires
    # between read 2 (the landing probe - it observes the prefill-only
    # state) and read 3 (the post-probe - it sees the cumulative
    # state with both advances).
    reads = {"n": 0}
    _orig_get = router.get

    async def _get_with_sibling(url, **kw):
        if "/slots?" in url:
            reads["n"] += 1
            if reads["n"] == 3:
                # The post-probe read: apply the sibling's tick FIRST
                # (it lands between the landing probe and the
                # post-probe), then serve the cumulative snapshot.
                router.slot = [
                    dict(
                        s,
                        id_task=((s.get("id_task") or 0) + 9
                                 if s.get("id") == 3 else s.get("id_task")),
                    )
                    for s in router.slot
                ]
        return await _orig_get(url, **kw)

    monkeypatch.setattr(router, "get", _get_with_sibling)

    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt=SP, tools=TOOLS,
        history=[],
    )
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    assert not any(
        fname == base_name and "action=save" in url
        for url, fname in router.posts
    ), f"during-window sibling was photographed as BASE: {router.posts}"
    assert (
        sc._SLOT_STATE[sc._state_key(API.rstrip("/"), PRESET)][
            "conversation_id"
        ]
        == 42
    ), "the during-window skip must publish gate ownership for conv 42"


@pytest.mark.asyncio
async def test_statusless_bootstrap_landing_probe_read_failure_skips(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Review round 5 (CodeRabbit #1447): the landing probe's read is
    load-bearing evidence. When it fails (transport blip), the window
    has NO landing observation - the guard skips the BASE save rather
    than attributing the cumulative post-probe snapshot to the
    bootstrap. A missing BASE costs one prefill; a wrong BASE costs
    every later conversation."""
    router = _Router()
    router.models = _statusless_models_payload()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")

    async def _fake_chat(*a, **kw):
        router.slot = [
            dict(
                s,
                n_prompt_tokens=(900 if s.get("id") == 3
                                 else s.get("n_prompt_tokens")),
                id_task=((s.get("id_task") or 0) + 7
                         if s.get("id") == 3 else s.get("id_task")),
            )
            for s in router.slot
        ]
        return {"choices": [{"message": {"content": ""}}]}
    monkeypatch.setattr("backend.agent.model_client.chat", _fake_chat)

    sc._bank_pin(API.rstrip("/"), PRESET, 42, 3)

    # The landing probe's /slots read FAILS (the post-probe still
    # works - only the probe taken right after the aux prefill fails).
    _orig_get = router.get
    failed = {"n": 0}

    async def _get_with_blip(url, **kw):
        if "/slots?" in url:
            failed["n"] += 1
            if failed["n"] == 2:
                # Read order: pre-call probe (1), landing probe (2 -
                # fails), post-probe (3 - succeeds).
                raise sc._Degraded("blip")
        return await _orig_get(url, **kw)

    monkeypatch.setattr(router, "get", _get_with_blip)

    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt=SP, tools=TOOLS,
        history=[],
    )
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    assert not any(
        fname == base_name and "action=save" in url
        for url, fname in router.posts
    ), f"a failed landing probe must skip the save: {router.posts}"

@pytest.mark.asyncio
async def test_statusless_bootstrap_sibling_after_postprobe_skips_at_reval(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Review round 7 (CodeRabbit #1447) - the demanded regression: a
    sibling completion lands on the pinned desk AFTER the post-probe
    but BEFORE the save POST (inside the gate's model identity reads).
    Every attribution observation was taken BEFORE the sibling moved -
    the round-6 guard holds on all of them - and the save would then
    photograph the sibling's state as BASE. The revalidation read at
    the save catches it: the desk no longer holds the attributed state
    (id_task moved), so the save skips and gate ownership is
    published."""
    router = _Router()
    router.models = _statusless_models_payload()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")

    # The aux bootstrap prefill lands on the pinned desk with the
    # window's single task advance (+1, the round-6 shape).
    async def _fake_chat(*a, **kw):
        router.slot = [
            dict(
                s,
                n_prompt_tokens=(900 if s.get("id") == 3
                                 else s.get("n_prompt_tokens")),
                id_task=((s.get("id_task") or 0) + 1
                         if s.get("id") == 3 else s.get("id_task")),
            )
            for s in router.slot
        ]
        return {"choices": [{"message": {"content": ""}}]}
    monkeypatch.setattr("backend.agent.model_client.chat", _fake_chat)

    # Conv 42 is pinned to the slot the completions touch.
    sc._bank_pin(API.rstrip("/"), PRESET, 42, 3)

    # The SIBLING's completion fires between the post-probe and the
    # save: it ticks the pinned desk AFTER every attribution read.
    # Read order: pre-call probe (1), landing probe (2), post-probe
    # (3), REVALIDATION (4). The tick fires before read 4 is served -
    # exactly the gap the revalidation read exists to cover.
    reads = {"n": 0}
    _orig_get = router.get

    async def _get_with_postprobe_sibling(url, **kw):
        if "/slots?" in url:
            reads["n"] += 1
            if reads["n"] == 4:
                router.slot = [
                    dict(
                        s,
                        id_task=((s.get("id_task") or 0) + 1
                                 if s.get("id") == 3
                                 else s.get("id_task")),
                    )
                    for s in router.slot
                ]
        return await _orig_get(url, **kw)

    monkeypatch.setattr(router, "get", _get_with_postprobe_sibling)

    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt=SP, tools=TOOLS,
        history=[],
    )
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    assert not any(
        fname == base_name and "action=save" in url
        for url, fname in router.posts
    ), f"post-probe sibling was photographed as BASE: {router.posts}"
    assert (
        sc._SLOT_STATE[sc._state_key(API.rstrip("/"), PRESET)][
            "conversation_id"
        ]
        == 42
    ), "the revalidation skip must publish gate ownership for conv 42"


@pytest.mark.asyncio

async def test_statusless_bootstrap_verifies_save_and_ledgers(

    monkeypatch, tmp_path, clean_env, router_cfg,

):

    """Review round 8 (CodeRabbit #1447): the clean single-completion

    window saves, the post-save verification read confirms the desk

    (the save's own bump moves id_task ABOVE the revalidation value,

    the size still matches the attribution), and the ledger entry

    records the verified desk state. The ledgered bin IS the verified

    bin - the receipt check is at the save, not at the restore."""

    router = _Router()

    router.models = _statusless_models_payload()

    router.install(monkeypatch)

    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")



    async def _fake_chat(*a, **kw):

        router.slot = [

            dict(

                s,

                n_prompt_tokens=(900 if s.get("id") == 3

                                 else s.get("n_prompt_tokens")),

                id_task=((s.get("id_task") or 0) + 1

                         if s.get("id") == 3 else s.get("id_task")),

            )

            for s in router.slot

        ]

        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", _fake_chat)



    sc._bank_pin(API.rstrip("/"), PRESET, 42, 3)



    await sc.gate(

        model="", effort="", conversation_id=42,

        is_new_conversation=True, system_prompt=SP, tools=TOOLS,

        history=[],

    )

    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)

    assert (

        "http://h:8080/slots/3?action=save", base_name

    ) in router.posts, f"the clean window must save: {router.posts}"

    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))

    entry = next(b for b in ledger["bins"] if b["file"] == base_name)

    attrib = entry.get("attrib")

    assert attrib and attrib.get("verified") is True, entry

    # The verification read saw the save's OWN bump: id_task above the

    # revalidation value (6), size still the attribution's 900.

    assert attrib["id_task"] > 6, attrib

    assert attrib["n_tokens"] == 900, attrib





@pytest.mark.asyncio

async def test_statusless_bootstrap_sibling_between_reval_and_save_no_ledger(

    monkeypatch, tmp_path, clean_env, router_cfg,

):

    """Review round 8 (CodeRabbit #1447) - the round-7 objection, now

    closed: a sibling completion lands between the revalidation read

    and the save POST. The pre-save receipt was true when taken; the

    bot is right that it does not establish what the save WROTE. The

    POST-SAVE verification read does: the desk's size no longer

    matches the attribution (the sibling's content is on it), so the

    ledger write is SKIPPED - the bin stays on the router's disk but

    is never a restore candidate, and gate ownership is published."""

    router = _Router()

    router.models = _statusless_models_payload()

    router.install(monkeypatch)

    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")



    async def _fake_chat(*a, **kw):

        router.slot = [

            dict(

                s,

                n_prompt_tokens=(900 if s.get("id") == 3

                                 else s.get("n_prompt_tokens")),

                id_task=((s.get("id_task") or 0) + 1

                         if s.get("id") == 3 else s.get("id_task")),

            )

            for s in router.slot

        ]

        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", _fake_chat)



    sc._bank_pin(API.rstrip("/"), PRESET, 42, 3)



    # The SIBLING fires between the revalidation read and the save

    # POST: it swaps the pinned desk's content to a sibling size while

    # the save is in flight. Read order: pre-call probe (1), landing

    # probe (2), post-probe (3), revalidation (4), VERIFICATION (5) -

    # the tick fires after read 5 is served (i.e. the router applies

    # it while the save POST is in flight; the verification read still

    # sees the post-save state INCLUDING the sibling's swap - which is

    # the point: the verification read observes what the desk holds

    # after the save, and the sibling's swap breaks the size match).

    reads = {"n": 0}

    _orig_get = router.get



    async def _get_with_sibling_in_save_gap(url, **kw):

        if "/slots?" in url:

            reads["n"] += 1

            if reads["n"] == 5:

                router.slot = [

                    dict(

                        s,

                        n_prompt_tokens=(55936 if s.get("id") == 3

                                         else s.get("n_prompt_tokens")),

                        id_task=((s.get("id_task") or 0) + 1

                                 if s.get("id") == 3

                                 else s.get("id_task")),

                    )

                    for s in router.slot

                ]

        return await _orig_get(url, **kw)



    monkeypatch.setattr(router, "get", _get_with_sibling_in_save_gap)



    await sc.gate(

        model="", effort="", conversation_id=42,

        is_new_conversation=True, system_prompt=SP, tools=TOOLS,

        history=[],

    )

    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)

    assert (

        "http://h:8080/slots/3?action=save", base_name

    ) in router.posts, "the save POST still ran (no conditional save)"

    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))

    assert not any(

        b["file"] == base_name for b in ledger.get("bins", [])

    ), f"the unverified bin must NOT be ledgered: {ledger}"

    assert (

        sc._SLOT_STATE[sc._state_key(API.rstrip("/"), PRESET)][

            "conversation_id"

        ]

        == 42

    ), "the unverified skip must publish gate ownership for conv 42"


@pytest.mark.asyncio
async def test_statusless_bootstrap_same_size_replacement_before_save_no_ledger(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Review round 9 (CodeRabbit #1447) - the demanded regression: a
    sibling replaces the pinned desk's contents with DIFFERENT content
    of the SAME token count inside the revalidation→save gap. The size
    check alone cannot see it; the task-id COUNT does: the sibling's
    completion adds its own bump on top of the save's own +1, so the
    verification read shows an advance of two, not exactly one - the
    bin is not ledgered and gate ownership is published."""
    router = _Router()
    router.models = _statusless_models_payload()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")

    async def _fake_chat(*a, **kw):
        router.slot = [
            dict(
                s,
                n_prompt_tokens=(900 if s.get("id") == 3
                                 else s.get("n_prompt_tokens")),
                id_task=((s.get("id_task") or 0) + 1
                         if s.get("id") == 3 else s.get("id_task")),
            )
            for s in router.slot
        ]
        return {"choices": [{"message": {"content": ""}}]}
    monkeypatch.setattr("backend.agent.model_client.chat", _fake_chat)

    sc._bank_pin(API.rstrip("/"), PRESET, 42, 3)

    # The SIBLING's completion fires inside the revalidation→save gap:
    # it swaps the pinned desk to a DIFFERENT context at the SAME
    # token count (900) and adds its own id_task bump. The swap runs
    # from the router's SAVE-POST handler - BEFORE the save's own
    # tick lands - so the sibling is ON the desk while the save
    # writes, and the verification read observes the desk after both.
    _orig_post = router.post

    async def _post_with_swap_in_save_gap(url, json=None, **kw):
        fname = (json or {}).get("filename", "")
        if "action=save" in url and fname:
            # The sibling lands WHILE the save is in flight: different
            # content, same token count, plus its own task bump. The
            # content marker moves with it (round 10: the test tracks
            # WHAT the save POST captured, not just task ids).
            router.desk_content[3] = "sibling-content"
            router.slot = [
                dict(
                    s,
                    # Same size the attribution photographed...
                    n_prompt_tokens=(900 if s.get("id") == 3
                                     else s.get("n_prompt_tokens")),
                    # ...plus its own bump on top of the save's.
                    id_task=((s.get("id_task") or 0) + 1
                             if s.get("id") == 3 else s.get("id_task")),
                )
                for s in router.slot
            ]
        return await _orig_post(url, json=json, **kw)

    monkeypatch.setattr(router, "post", _post_with_swap_in_save_gap)

    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt=SP, tools=TOOLS,
        history=[],
    )
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    assert (
        "http://h:8080/slots/3?action=save", base_name
    ) in router.posts, "the save POST still ran (no conditional save)"
    # Round 10: CONTENT assertion. The sibling's swap landed inside the
    # save POST handler, so the desk's marker was the sibling's at the
    # capture: the save POST took the sibling's content - exactly why
    # the ledger must never record this bin.
    assert (3, "sibling-content") in router.saved_content, (
        f"the save must capture the sibling's content at the POST: "
        f"{router.saved_content}"
    )
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    assert not any(
        b["file"] == base_name for b in ledger.get("bins", [])
    ), f"the same-size-replaced bin must NOT be ledgered: {ledger}"
    assert (
        sc._SLOT_STATE[sc._state_key(API.rstrip("/"), PRESET)][
            "conversation_id"
        ]
        == 42
    ), "the unverified skip must publish gate ownership for conv 42"


@pytest.mark.asyncio
async def test_receipt_guard_holds_on_failed_conv_fallback_path(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Review round 9 (CodeRabbit #1447) - the demanded regression for
    the failed-conversation-bin fallback: a conversation whose conv-bin
    restore FAILS falls back to the persona BASE candidate (the
    line-1727 path). The BASE here was LEDGERED by an earlier window
    whose post-save verification read confirmed the desk - the only
    way a BASE entry exists at all. Membership in the ledger IS the
    verification, so the fallback restores the verified bin; the test
    pins that the fallback fires and lands the restore."""
    router = _Router()
    router.models = _statusless_models_payload()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")

    async def _fake_chat(*a, **kw):
        router.slot = [
            dict(
                s,
                n_prompt_tokens=(900 if s.get("id") == 3
                                 else s.get("n_prompt_tokens")),
                id_task=((s.get("id_task") or 0) + 1
                         if s.get("id") == 3 else s.get("id_task")),
            )
            for s in router.slot
        ]
        return {"choices": [{"message": {"content": ""}}]}
    monkeypatch.setattr("backend.agent.model_client.chat", _fake_chat)

    # Turn 1: the clean bootstrap banks a VERIFIED BASE (the post-save
    # verification read confirms the desk) and banks conv 42's pin.
    sc._bank_pin(API.rstrip("/"), PRESET, 42, 3)
    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt=SP, tools=TOOLS,
        history=[],
    )
    base_name = sc.base_bin_name(API.rstrip("/"), PRESET, SP, TOOLS)
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    entry = next(b for b in ledger["bins"] if b["file"] == base_name)
    assert entry.get("attrib", {}).get("verified") is True, entry

    # Turn 2: conv 42 continues. The replayed history carries a
    # MATCHING chain (keyed exactly as #1179 computes it), so decide()
    # selects the CONV bin - and the router 500s that restore. The
    # fallback then tries the persona BASE - the exact line the
    # round-7 objection names. The BASE candidate is
    # ledgered-and-verified, so the fallback restores it.
    history = [
        {"role": "user", "content": f"turn message {i}"} for i in range(10)
    ]
    key, n = sc.chain_key_of(history)
    ledger_path = tmp_path / "led.json"
    led = json.loads(ledger_path.read_text("utf-8"))
    conv_entry = {
        "file": sc.conv_bin_name(42), "kind": "turn",
        # 60000 tokens: above the junk guard's soft check (the desk
        # observes 900 - the check needs conv_tokens >= observed // 4,
        # and 60000 clears it easily), so decide() selects the conv
        # bin for the restore.
        "n_tokens": 60000, "n_written": 5000, "boot": None,
        "id_task_at_save": entry["attrib"]["id_task"],
        "conversation_id": 42, "prompt_key": base_name,
        "slot_target": 3, "ts": 2,
        "chain_key": key, "chain_len": n,
    }
    ledger_path.write_text(
        json.dumps({"bins": led["bins"] + [conv_entry]}), encoding="utf-8"
    )
    router.fail_restores.add(sc.conv_bin_name(42))
    router.posts.clear()

    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=False, system_prompt=SP, tools=TOOLS,
        history=history,
    )
    actions = [u.rsplit("action=", 1)[1] for u, _ in router.posts]
    # The conversation-bin restore was ATTEMPTED first (the chain
    # matched), failed, and only then did the BASE fallback fire.
    assert (
        "http://h:8080/slots/1?action=restore", sc.conv_bin_name(42)
    ) in router.posts, f"the conv restore must be attempted first: {router.posts}"
    assert "restore" in actions, f"the fallback must restore the BASE: {router.posts}"
    # The BASE the fallback landed is the verified persona bin (on the
    # desk the conversation's pin names at THIS turn - slot 1 here,
    # the selection the turn's own probe made; the pin's desk was
    # busy-free but the probe prefers the in-process memory's desk).
    assert ("http://h:8080/slots/1?action=restore", base_name) in router.posts


def _legacy_bin_entry():
    """A pre-redesign BASE ledger entry: no attrib receipt block."""
    return {
        "file": "sys-x.bin",
        "kind": "base",
        "n_tokens": 90,
        "n_written": 900,
        "boot": "bootA",
        "id_task_at_save": 6,
        "prompt_key": "sys-x.bin",
        "ts": 1,
    }


def _ledger_of(*bins):
    return {"bins": list(bins)}


def test_legacy_base_without_receipt_is_never_a_restore_candidate():
    """Review round 10 (CodeRabbit #1447) - the demanded eligibility
    rule: ledger membership alone does not verify a BASE. An entry
    WITHOUT the post-save receipt (``attrib.verified``) - a pre-
    redesign legacy bin - is never a restore candidate in EITHER
    decide() path (the seed and the base-fallback): the turn
    bootstraps a fresh BASE, the conservative direction #1179 applies
    to unverifiable conv bins. A receipted entry still restores - the
    mutation control that keeps the test honest in both directions."""
    verified = dict(_legacy_bin_entry(), attrib={"id_task": 6,
                                                 "verified": True, "ts": 1})
    legacy = _legacy_bin_entry()  # no attrib block at all
    corrupt = dict(_legacy_bin_entry(),
                   attrib={"id_task": 6, "verified": False})

    # Seed path (new conversation): verified restores, legacy/corrupt
    # bootstrap.
    d = sc.decide(
        {"id_task": 9}, None, "bootA", _ledger_of(verified), 77, True,
        "sys-x.bin",
    )
    assert d == {"action": "restore", "bin": "sys-x.bin", "reason": "seed"}
    d = sc.decide(
        {"id_task": 9}, None, "bootA", _ledger_of(legacy), 77, True,
        "sys-x.bin",
    )
    assert d == {
        "action": "bootstrap", "bin": "sys-x.bin", "reason": "need-base",
    }
    d = sc.decide(
        {"id_task": 9}, None, "bootA", _ledger_of(corrupt), 77, True,
        "sys-x.bin",
    )
    assert d["action"] == "bootstrap"

    # Base-fallback path (existing conversation, no conv bin): same rule.
    d = sc.decide(
        {"id_task": 9}, None, "bootA", _ledger_of(verified), 42, False,
        "sys-x.bin",
    )
    assert d == {
        "action": "restore", "bin": "sys-x.bin", "reason": "base-fallback",
    }
    d = sc.decide(
        {"id_task": 9}, None, "bootA", _ledger_of(legacy), 42, False,
        "sys-x.bin",
    )
    assert d["action"] == "bootstrap"

    # The helper itself: only a verified receipt passes.
    assert sc._base_entry_verified(verified) is True
    assert sc._base_entry_verified(legacy) is False
    assert sc._base_entry_verified(corrupt) is False
    assert sc._base_entry_verified(None) is False
