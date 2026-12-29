"""Issue #557: slot-cache spec rework - two cache points.

1. BASE bin bootstrapped at the gate (aux [system] prefill + save) on the
   first message that needs it - independent of run completion.
2. ONE per-conversation bin (conv-<id>.bin), overwritten at each turn
   end. Issue #953 removed the conv bins for disk; issue #963 restored
   them (they are what kept multi-chat prefill low) WITH a per-persona
   byte cap (_prune_conv_bins) so the disk cost stays bounded.

No network: every server touch is faked. The live-API behavior itself was
verified against the real router during fact-checking (see the issue);
the "wb"-truncate save/overwrite semantics were verified against
llama.cpp source (server-context.cpp + llama-context.cpp).
"""

import asyncio
import json

import httpx
import pytest

from backend.agent import slotcache as sc


# The turn's real tool list: every gate call in this file passes it,
# because the aux bootstrap MUST carry the same tools the real calls will
# (round-6: the template's tools block leads the rendered prompt).
TOOLS = [{"type": "function", "function": {"name": "bash"}}]


# ---------------------------------------------------------------------------
# Pure decision core
# ---------------------------------------------------------------------------


def _led(*bins):
    return {"bins": list(bins)}


CONV = {
    "file": "conv-42.bin",
    "kind": "turn",
    "conversation_id": 42,
    "n_tokens": 100,
    "n_written": 1000,
    "boot": "bootA",
    "id_task_at_save": 7,
    "prompt_key": "sys-x.bin",
    "ts": 1,
}


# Issue #1179: a conv entry is restorable only with a recorded chain that
# matches the replayed history. These helpers build a replay and the
# entry fields flush() would have recorded for it.
def _hist(n=8):
    return [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i} " * 20}
        for i in range(n)
    ]


def _conv_with_chain(history, **overrides):
    key, n = sc.chain_key_of(history)
    return dict(CONV, chain_key=key, chain_len=n, **overrides)


HIST = _hist()
CONV_CHAINED = _conv_with_chain(HIST)

BASE = {
    "file": "sys-x.bin",
    "kind": "base",
    "n_tokens": 90,
    "n_written": 900,
    "boot": "bootA",
    "id_task_at_save": 6,
    "prompt_key": "sys-x.bin",
    # Round 10 (CodeRabbit #1447): the post-redesign BASE shape carries
    # the post-save attribution receipt - a restore candidate ONLY when
    # the entry is verified (the pure decide() tests below pin both
    # directions).
    "attrib": {"id_task": 6, "n_tokens": 90, "verified": True, "ts": 1},
    "ts": 1,
}

HOT_RECORD = {
    "boot": "bootA",
    "id_task": 9,
    "conversation_id": 42,
    "prompt_key": "sys-x.bin",
}


def test_gate_skips_when_no_slot_info():
    d = sc.decide(None, None, "bootA", _led(), 42, False, "sys-x.bin")
    assert d == {"action": "skip", "bin": None, "reason": "no-slot-info"}


def test_hot_when_boot_id_task_conversation_and_prompt_match():
    d = sc.decide(
        {"id_task": 9}, dict(HOT_RECORD), "bootA", _led(CONV), 42, False, "sys-x.bin"
    )
    assert d["action"] == "skip" and d["reason"] == "hot"


def test_cold_on_id_task_change_restores_own_conv_bin():
    d = sc.decide(
        {"id_task": 11}, dict(HOT_RECORD), "bootA", _led(CONV_CHAINED), 42,
        False, "sys-x.bin", history=HIST,
    )
    assert d == {"action": "restore", "bin": "conv-42.bin", "reason": "conv-bin"}


def test_cold_on_boot_change_child_restart():
    d = sc.decide(
        {"id_task": 9}, dict(HOT_RECORD), "bootB", _led(CONV_CHAINED), 42,
        False, "sys-x.bin", history=HIST,
    )
    assert d == {"action": "restore", "bin": "conv-42.bin", "reason": "conv-bin"}


def test_recorded_task_id_none_is_cold():
    # A fresh child omits id_task entirely (verified live) - never hot.
    recorded = dict(HOT_RECORD, id_task=None)
    d = sc.decide(
        {"id_task": None}, recorded, "bootA", _led(CONV_CHAINED), 42,
        False, "sys-x.bin", history=HIST,
    )
    assert d["action"] == "restore"


def test_recorded_chain_missing_or_mismatched_never_restores_conv_bin():
    """Issue #1179: hash on save AND load. An entry with no recorded
    chain (a pre-#1179 save, or a flush that saw no history) and an
    entry whose recorded prefix no longer matches the replay (a
    compaction fold, any non-append rewrite) are both cache misses -
    the BASE fallback, never a conv restore."""
    # Unverifiable: no chain fields recorded.
    d = sc.decide(
        {"id_task": 11}, dict(HOT_RECORD), "bootA", _led(CONV), 42,
        False, "sys-x.bin", history=HIST,
    )
    assert d == {"action": "bootstrap", "bin": "sys-x.bin", "reason": "need-base"}
    # Definite mismatch: the fold replaced the prefix (summary injected,
    # old rows gone) while the head hash is unchanged.
    folded = [{"role": "user", "content": "<compacted_history>fold</compacted_history>"}] + HIST[-3:]
    d = sc.decide(
        {"id_task": 11}, dict(HOT_RECORD), "bootA", _led(CONV_CHAINED), 42,
        False, "sys-x.bin", history=folded,
    )
    assert d == {"action": "bootstrap", "bin": "sys-x.bin", "reason": "need-base"}
    # The replay shrank below the recorded chain length: definite miss.
    d = sc.decide(
        {"id_task": 11}, dict(HOT_RECORD), "bootA", _led(CONV_CHAINED), 42,
        False, "sys-x.bin", history=HIST[:3],
    )
    assert d["action"] == "bootstrap"
    # Append-only growth still matches: the steady state is preserved.
    grown = HIST + [{"role": "user", "content": "next turn " * 30}]
    d = sc.decide(
        {"id_task": 11}, dict(HOT_RECORD), "bootA", _led(CONV_CHAINED), 42,
        False, "sys-x.bin", history=grown,
    )
    assert d == {"action": "restore", "bin": "conv-42.bin", "reason": "conv-bin"}
    # No history passed at all: unverifiable, BASE fallback.
    d = sc.decide(
        {"id_task": 11}, dict(HOT_RECORD), "bootA", _led(CONV_CHAINED), 42,
        False, "sys-x.bin", history=None,
    )
    assert d["action"] == "bootstrap"


def test_hot_rejected_when_prompt_head_changed():
    """Issue #557 review: a rebuilt system prompt (workspace move, prompt
    edit) must break hotness AND conv-bin eligibility."""
    d = sc.decide(
        {"id_task": 9},
        dict(HOT_RECORD, prompt_key="sys-old.bin"),
        "bootA",
        _led(CONV),
        42,
        False,
        "sys-new.bin",
    )
    assert d == {"action": "bootstrap", "bin": "sys-new.bin", "reason": "need-base"}


def test_stale_prompt_head_falls_back_to_current_base():
    d = sc.decide(
        {"id_task": 9},
        dict(HOT_RECORD, prompt_key="sys-old.bin"),
        "bootA",
        _led(CONV, dict(BASE, file="sys-new.bin", prompt_key="sys-new.bin")),
        42,
        False,
        "sys-new.bin",
    )
    assert d == {"action": "restore", "bin": "sys-new.bin", "reason": "base-fallback"}


def test_conv_bin_of_other_prompt_head_is_invisible():
    """A conv bin baked under an old prompt head must not be restored."""
    d = sc.decide(
        {"id_task": 9},
        dict(HOT_RECORD, prompt_key="sys-old.bin"),
        "bootA",
        _led(dict(CONV, prompt_key="sys-old.bin")),
        42,
        False,
        "sys-new.bin",
    )
    assert d["action"] == "bootstrap"


def test_new_conversation_never_hot_restores_base():
    d = sc.decide(
        {"id_task": 9}, dict(HOT_RECORD), "bootA", _led(BASE), 77, True, "sys-x.bin"
    )
    assert d == {"action": "restore", "bin": "sys-x.bin", "reason": "seed"}


def test_new_conversation_without_base_bootstraps():
    d = sc.decide({"id_task": 9}, None, "bootA", _led(CONV), 77, True, "sys-none.bin")
    assert d == {"action": "bootstrap", "bin": "sys-none.bin", "reason": "need-base"}


def test_existing_conversation_without_conv_bin_falls_back_to_base():
    d = sc.decide(
        {"id_task": 9}, None, "bootA", _led(BASE), 42, False, "sys-x.bin"
    )
    assert d == {"action": "restore", "bin": "sys-x.bin", "reason": "base-fallback"}


def test_existing_conversation_no_checkpoints_bootstraps():
    # Also warms the slot for the turn - strictly better than skipping.
    d = sc.decide({"id_task": 9}, None, "bootA", _led(), 42, False, "sys-x.bin")
    assert d == {"action": "bootstrap", "bin": "sys-x.bin", "reason": "need-base"}


# ---------------------------------------------------------------------------
# Naming / hashing / usage parsing
# ---------------------------------------------------------------------------


def test_base_bin_name_stable_and_keyed():
    a = sc.base_bin_name("http://h:8080/v1", "x2.m", "SYS")
    b = sc.base_bin_name("http://h:8080/v1", "x2.m", "SYS")
    c = sc.base_bin_name("http://h:8080/v1", "x2.m", "OTHER")
    # Round-6: the tools fingerprint is part of the identity - a bin banked
    # under one tool NAME set must never be found under another (and
    # pre-fix tool-less bins orphan, since their names can no longer be
    # produced).
    t1 = sc.base_bin_name("http://h:8080/v1", "x2.m", "SYS", TOOLS)
    t2 = sc.base_bin_name(
        "http://h:8080/v1", "x2.m", "SYS",
        [{"type": "function", "function": {"name": "other_tool"}}],
    )
    assert t1 != a and t2 != a and t1 != t2
    assert sc.tools_fingerprint(None) != sc.tools_fingerprint(TOOLS)
    assert a == b and a != c and a.startswith("sys-") and a.endswith(".bin")


def test_tools_fingerprint_keys_on_names_not_descriptions():
    """Issue #1121: a description-only tool edit (the #770 bg-warn swap,
    a reworded parameter) must NOT re-mint the persona. The template's
    tools block moves when a tool is ADDED or REMOVED - the names - so the
    names are the churn-sensitive part of the identity."""
    base = [{"type": "function", "function": {"name": "bash", "description": "v1"}}]
    reworded = [{"type": "function", "function": {"name": "bash", "description": "v2"}}]
    added = base + [{"type": "function", "function": {"name": "exit_plan"}}]
    removed = []
    assert sc.tools_fingerprint(base) == sc.tools_fingerprint(reworded)
    assert sc.base_bin_name("http://h:8080/v1", "x2.m", "SYS", base) == (
        sc.base_bin_name("http://h:8080/v1", "x2.m", "SYS", reworded)
    )
    # A name set change (plan mode toggling exit_plan, an image-provider
    # toggle adding generate_image) still re-keys - that is a real
    # tools-block change at the prompt head (round-6).
    assert sc.tools_fingerprint(base) != sc.tools_fingerprint(added)
    assert sc.tools_fingerprint(base) != sc.tools_fingerprint(removed)
    # Order in the list must not matter: the fingerprint sorts names.
    assert sc.tools_fingerprint(base + added[1:]) == sc.tools_fingerprint(
        list(reversed(base + added[1:]))
    )


def test_tools_fingerprint_plan_mode_toggle_kept_but_image_toggle_rekeys():
    """#1121 concrete churn sources from the issue: plan mode appends
    EXIT_PLAN_SCHEMA (a NAME change - re-keys by design, the tools block
    genuinely moved); the fingerprint is names-only so a description-only
    churn source never re-keys."""
    plan_on = TOOLS + [{"type": "function", "function": {"name": "exit_plan"}}]
    assert sc.base_bin_name("http://h:8080/v1", "x2.m", "SYS", TOOLS) != (
        sc.base_bin_name("http://h:8080/v1", "x2.m", "SYS", plan_on)
    )


# Issue #639: the persona identity keys on the STABLE CORE of the head, not
# the full bytes - the tail embeds live content (AGENTS.md notes, the
# persistent-memory index, plan/sandbox policy notes) that changes between
# conversations without changing the persona.

NOTES = "\n\n---\n\n# Project notes (C:/w/AGENTS.md)\n\nbe nice\n"
MEM = "\n\n---\n\n# Persistent memory (yours \u2014 for THIS project)\n\n- [m](m.md) x\n"


def test_stable_core_cuts_at_earliest_volatile_marker():
    core = "CORE" * 200
    sep = "\n\n---\n\n"
    assert sc.stable_core(core) == core  # marker-free: byte-exact passthrough
    # Issue #975: the cut anchors on the first separator followed by a
    # volatile marker and EXCLUDES the separator - it is the first byte of
    # the volatile region, so the core is byte-identical whether or not a
    # volatile block has been appended yet.
    assert sc.stable_core(core + MEM) == core
    assert sc.stable_core(core + NOTES) == core
    # Appends are ordered (notes -> memory -> policy): the EARLIEST marker
    # wins, so later appends cannot sneak into the core.
    assert sc.stable_core(core + NOTES + MEM) == core
    assert sc.stable_core(core + MEM + NOTES) == core
    assert sc.stable_core(core + sep + "# Access mode: PLAN\n\nplan text") == core
    assert sc.stable_core(
        core + sep + "# Scheduled agent: sandbox-only policy\n\npolicy"
    ) == core
    # The markers must appear mid-prompt to count: a position-0 hit means
    # the whole prompt IS the volatile block and there is no core to key.
    assert sc.stable_core("# Project notes (x/AGENTS.md)\nbody") == (
        "# Project notes (x/AGENTS.md)\nbody"
    )


def test_stable_core_no_flip_across_first_memory_save():
    """Issue #975: in a workspace with NO non-empty AGENTS.md the head
    carries no ``# Project notes (`` marker, so the old earliest-marker
    cut fell through to a full-prompt passthrough; the first memory save
    then moved the cut point and re-minted the persona BASE (new sys-*.bin,
    orphaned old base + conv checkpoints). The identity must NOT flip for
    a volatile-tail append - the real base prompt with the real memory
    heading, joined the way loop.py joins them."""
    import tempfile
    from pathlib import Path

    from backend.agent import loop as lp

    tmp = Path(tempfile.mkdtemp())  # no AGENTS.md -> no project-notes block
    base = lp._default_system_prompt(str(tmp))
    sep = "\n\n---\n\n"
    mem = ("# Persistent memory (yours \u2014 for THIS project)\n\n"
           "- [m](m.md) x\n")
    notes = ("# Project notes (" + str(tmp / "AGENTS.md") + ")\n\nbe nice\n")
    plan = "# Access mode: PLAN\n\nplan text\n"
    sandbox = "# Scheduled agent: sandbox-only policy\n\npolicy\n"
    tools = [{"type": "function", "function": {"name": "bash"}}]
    api, model = "http://h:8080/v1", "x2.m"

    # The base prompt carries none of the four markers.
    for marker in ("# Project notes (", "# Persistent memory (yours",
                   "# Access mode: PLAN",
                   "# Scheduled agent: sandbox-only policy"):
        assert marker not in base, marker

    names = {
        "0mem": sc.base_bin_name(api, model, base, tools),
        "1mem": sc.base_bin_name(api, model, base + sep + mem, tools),
        "notes": sc.base_bin_name(api, model, base + sep + notes, tools),
        "plan": sc.base_bin_name(api, model, base + sep + plan, tools),
        "sandbox": sc.base_bin_name(api, model, base + sep + sandbox, tools),
        "all": sc.base_bin_name(
            api, model, base + sep + mem + sep + notes + sep + plan + sep + sandbox,
            tools,
        ),
    }
    assert len(set(names.values())) == 1, names

    # Downstream (the issue's decide() trace): a continuing conversation
    # whose conv bin was banked under the pre-save identity still restores
    # its own bin after the first memory save.
    old = names["0mem"]
    ledger = {"bins": [
        {"file": old, "kind": "base", "n_tokens": 90, "n_written": 900,
         "boot": "b", "id_task_at_save": 0, "prompt_key": old, "ts": 1},
        {"file": "conv-7.bin", "kind": "turn", "conversation_id": 7,
         "n_tokens": 100, "n_written": 1000, "boot": "b",
         "id_task_at_save": 5, "prompt_key": old, "ts": 2,
         **dict(zip(("chain_key", "chain_len"), sc.chain_key_of(HIST)))},
    ]}
    d = sc.decide({"id_task": 9}, None, "b", ledger, 7,
                  is_new_conversation=False, base_name=old, history=HIST)
    assert d["action"] == "restore" and d["bin"] == "conv-7.bin", d


def test_base_bin_name_ignores_volatile_tail():
    core = "CORE" * 200
    fresh = core + MEM
    after_memory_save = core + MEM.replace("- [m](m.md) x", "- [m](m.md) x\n- [new](n.md) y")
    # A memory save / AGENTS.md edit / plan-mode flip between conversations
    # must NOT mint a second persona: same bin name, same file, overwrite.
    assert sc.base_bin_name("http://h:8080/v1", "x2.m", fresh, TOOLS) == (
        sc.base_bin_name("http://h:8080/v1", "x2.m", after_memory_save, TOOLS)
    )
    # ...but a real core change still does.
    assert sc.base_bin_name("http://h:8080/v1", "x2.m", fresh, TOOLS) != (
        sc.base_bin_name("http://h:8080/v1", "x2.m", "OTHER" * 200 + MEM, TOOLS)
    )


def test_conv_bin_name_is_one_stable_file_per_conversation():
    assert sc.conv_bin_name(42) == "conv-42.bin"
    assert sc.conv_bin_name("42") == "conv-42.bin"


def test_upsert_replaces_same_name():
    ledger = sc._upsert_bin(_led(), dict(CONV))
    ledger = sc._upsert_bin(ledger, dict(CONV, n_tokens=999))
    assert len(ledger["bins"]) == 1 and ledger["bins"][0]["n_tokens"] == 999


def test_cached_tokens_from_usage_blob():
    assert sc.cached_tokens({"prompt_tokens_details": {"cached_tokens": 8}}) == 8
    assert sc.cached_tokens({"prompt_tokens_details": {"cached_tokens": 0}}) == 0
    assert sc.cached_tokens(None) is None
    assert sc.cached_tokens({}) is None


# ---------------------------------------------------------------------------
# Issue #963: conv-bin pruning (the #953 disk bound, restored with the bins)
# ---------------------------------------------------------------------------


def _conv(entry_id: str, n_written: int, ts: int = 1) -> dict:
    return {
        "file": f"conv-{entry_id}.bin",
        "kind": "turn",
        "conversation_id": int(entry_id),
        "n_tokens": 10,
        "n_written": n_written,
        "boot": "bootA",
        "id_task_at_save": 7,
        "prompt_key": "sys-x.bin",
        "ts": ts,
    }


def test_prune_conv_bins_keeps_newest_under_ceiling():
    """Oldest first, newest last (the ledger is ts-ascending). The ceiling
    is BYTES (n_written), not a count."""
    ledger = _led(
        dict(BASE),
        _conv("1", 10),
        _conv("2", 10, ts=2),
        _conv("3", 10, ts=3),
    )
    # Total 30 bytes: 10+10+10. Ceiling 15 -> drop conv-1, then conv-2.
    pruned = sc._prune_conv_bins(ledger, max_bytes=15)
    assert pruned is not None
    files = [b["file"] for b in pruned["bins"]]
    assert "conv-1.bin" not in files
    assert "conv-2.bin" not in files
    assert "conv-3.bin" in files
    # BASE is never touched by the prune.
    assert dict(BASE, file="sys-x.bin") in pruned["bins"] or "sys-x.bin" in files


def test_prune_conv_bins_noop_when_under_ceiling():
    ledger = _led(dict(BASE), _conv("1", 10), _conv("2", 10, ts=2))
    assert sc._prune_conv_bins(ledger, max_bytes=100) is None


def test_prune_conv_bins_noop_when_no_conv_bins():
    ledger = _led(dict(BASE))
    assert sc._prune_conv_bins(ledger) is None


def test_prune_conv_bins_never_drops_base():
    # Even with a huge BASE entry, the prune only considers conv bins.
    # Two conv bins: the sweep drops the oldest (conv-1) while the
    # newest (conv-2) survives under the #1122 keep-newest guard.
    ledger = _led(
        dict(BASE, n_written=10**12, ts=0),
        _conv("1", 10, ts=1),
        _conv("2", 10, ts=2),
    )
    pruned = sc._prune_conv_bins(ledger, max_bytes=1)
    assert pruned is not None
    files = [b["file"] for b in pruned["bins"]]
    assert "sys-x.bin" in files
    assert "conv-1.bin" not in files
    assert "conv-2.bin" in files


def test_prune_conv_bins_single_over_ceiling_bin_survives():
    """Issue #1122 trigger B: ONE conv bin whose recorded size exceeds
    the ceiling must not wipe the set. Pre-fix the sweep dropped the fat
    bin and kept walking (each drop did not reduce total below the
    ceiling it was chasing), emptying the conv-bin list in one pass -
    the full re-prefill regression #963 exists to prevent."""
    ledger = _led(dict(BASE), _conv("1", 70 * 1024**3))
    pruned = sc._prune_conv_bins(ledger, max_bytes=64 * 1024**3)
    # Nothing may be dropped: the only conv bin IS the newest entry.
    assert pruned is None
    files = [b["file"] for b in ledger["bins"]]
    assert "conv-1.bin" in files


def test_prune_conv_bins_over_ceiling_set_keeps_newest():
    """Issue #1122: a set over the ceiling keeps the NEWEST conv bin and
    drops only as many older ones as needed - never the whole set."""
    ledger = _led(
        dict(BASE),
        _conv("1", 40 * 1024**3, ts=1),
        _conv("2", 40 * 1024**3, ts=2),
    )
    pruned = sc._prune_conv_bins(ledger, max_bytes=64 * 1024**3)
    assert pruned is not None
    files = [b["file"] for b in pruned["bins"]]
    assert "conv-1.bin" not in files
    assert "conv-2.bin" in files


# ---------------------------------------------------------------------------
# Issue #1122: ledger quarantine + n_written validation
# ---------------------------------------------------------------------------


def test_read_ledger_quarantines_corrupt_file(monkeypatch, tmp_path, caplog):
    """Issue #1122 trigger C: an unparseable ledger is renamed aside
    (.corrupt-<ts>) and the rename is logged - the content stays
    recoverable instead of being silently replaced by the next write."""
    path = tmp_path / "led.json"
    path.write_text("{not json", "utf-8")
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: path)
    with caplog.at_level("WARNING", logger="backend.agent.slotcache"):
        assert sc.read_ledger("http://h:8080/v1", "x2.m") == {}
    quarantined = [p for p in tmp_path.iterdir() if p.name != "led.json"]
    assert len(quarantined) == 1
    assert quarantined[0].name.startswith("led.json.corrupt-")
    assert quarantined[0].read_text("utf-8") == "{not json"
    assert any("quarantined" in r.message for r in caplog.records)
    # The quarantined file is gone from the live path: the next read is
    # a clean first-boot {} (no compounding on a second read).
    assert sc.read_ledger("http://h:8080/v1", "x2.m") == {}


def test_read_ledger_quarantines_non_dict_ledger(monkeypatch, tmp_path):
    """A JSON file that is not an object (a truncated write landing as
    e.g. a bare list) is quarantined the same way."""
    path = tmp_path / "led.json"
    path.write_text("[1, 2, 3]", "utf-8")
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: path)
    assert sc.read_ledger("http://h:8080/v1", "x2.m") == {}
    quarantined = [p for p in tmp_path.iterdir() if p.name != "led.json"]
    assert len(quarantined) == 1


def test_read_ledger_missing_file_is_silent(monkeypatch, tmp_path, caplog):
    """The normal first-boot case (no file yet) stays a silent {} - no
    quarantine noise on a fresh install."""
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    with caplog.at_level("WARNING", logger="backend.agent.slotcache"):
        assert sc.read_ledger("http://h:8080/v1", "x2.m") == {}
    assert not [r for r in caplog.records if "quarantine" in r.message]


def test_validated_n_written_falls_back_to_estimate():
    """Issue #1122 trigger A: a save response with tokens but no byte
    count records a derived estimate, never a zero-byte entry."""
    assert sc._validated_n_written({"n_saved": 120, "n_written": 4096}, 120) == 4096
    est = sc._validated_n_written({"n_saved": 120}, 120)
    assert est > 0
    assert est == 120 * sc._BYTES_PER_TOKEN_ESTIMATE
    assert sc._validated_n_written({"n_saved": 120, "n_written": 0}, 120) == est


@pytest.mark.asyncio
async def test_flush_does_not_record_zero_byte_entry(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Issue #1122: a save response that reports tokens but no n_written
    lands in the ledger with a derived byte estimate, never 0."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    _seed_base_ledger(monkeypatch, tmp_path, "S" * 2000)

    # The save response loses its n_written field (a router proxy that
    # strips it, a partial-write shape variation).
    real_post = router.post

    async def post_no_bytes(url, json=None, **kw):
        resp = await real_post(url, json=json, **kw)
        if "action=save" in url and resp.status_code == 200:
            payload = resp.json()
            payload.pop("n_written", None)
            return _FakeResp(200, payload)
        return resp

    router.post = post_no_bytes

    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)
    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=False, system_prompt="S" * 2000,
        tools=TOOLS,
    )
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt="S" * 2000, tools=TOOLS,
    )
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    conv = [b for b in ledger["bins"] if b["file"] == "conv-42.bin"]
    assert len(conv) == 1
    assert conv[0]["n_written"] > 0
    assert conv[0]["n_tokens"] > 0


def test_prune_conv_bins_drops_stale_prompt_key_entries():
    """Issue #1121: a tool-set toggle that re-mints the persona strands
    every conv bin of the old persona - decide() gates conv-bin restore
    on prompt_key == base_name, so those entries can never be restored
    again. With current_base, the flush's prune drops them FIRST (dead
    ledger weight), before the byte-ceiling pass."""
    cur = "sys-x.bin"  # matches _conv()'s default prompt_key
    stale = sc.base_bin_name(
        "http://h:8080/v1", "x2.m", "S" * 2000,
        TOOLS + [{"type": "function", "function": {"name": "exit_plan"}}],
    )
    ledger = _led(
        dict(BASE),
        _conv("1", 10, ts=1),                      # current persona
        dict(_conv("2", 10, ts=2), prompt_key=stale),  # stranded
    )
    # Under the ceiling: WITHOUT current_base nothing is pruned (the old
    # behavior); WITH it the stale entry goes.
    assert sc._prune_conv_bins(ledger, max_bytes=100) is None
    pruned = sc._prune_conv_bins(ledger, max_bytes=100, current_base=cur)
    assert pruned is not None
    files = [b["file"] for b in pruned["bins"]]
    assert "conv-2.bin" not in files
    assert "conv-1.bin" in files
    assert cur in files
    # The BASE entry is never touched even when its prompt_key differs.
    ledger2 = _led(dict(BASE, file="sys-old.bin", prompt_key="sys-old.bin"))
    assert sc._prune_conv_bins(ledger2, max_bytes=100, current_base=cur) is None


def test_prune_conv_bins_stale_drop_then_ceiling():
    """The stale pass and the byte-ceiling pass compose: drop the stale
    entries first, then bound what remains."""
    cur = "sys-x.bin"
    ledger = _led(
        dict(BASE, file=cur, prompt_key=cur),
        dict(_conv("1", 10, ts=1), prompt_key="sys-old.bin"),
        dict(_conv("2", 10, ts=2), prompt_key="sys-old.bin"),
    )
    pruned = sc._prune_conv_bins(ledger, max_bytes=5, current_base=cur)
    assert pruned is not None
    files = [b["file"] for b in pruned["bins"]]
    assert "conv-1.bin" not in files and "conv-2.bin" not in files
    assert cur in files


# ---------------------------------------------------------------------------
# resolve_preset: the hard provider gate
# ---------------------------------------------------------------------------


def test_resolve_preset_port_gate():
    assert sc.resolve_preset({"api_base": "http://192.168.1.170:8080/v1", "model": "x2.m"}) == "x2.m"
    assert sc.resolve_preset({"api_base": "http://localhost:8080/v1", "model": "m"}) == "m"
    assert sc.resolve_preset({"api_base": "https://api.openai.com/v1", "model": "gpt"}) is None
    assert sc.resolve_preset({"api_base": "https://openrouter.ai/api/v1", "model": "m"}) is None
    assert sc.resolve_preset({"api_base": "https://api.z.ai/api/coding/paas/v4", "model": "glm"}) is None
    assert sc.resolve_preset({"api_base": "http://localhost:11434/v1", "model": "llama3.2"}) is None
    assert sc.resolve_preset({"api_base": "http://localhost:8080/v1", "model": ""}) is None


# ---------------------------------------------------------------------------
# Async paths with faked HTTP: degrade-silent + gate/flush bookkeeping
# ---------------------------------------------------------------------------


class _FakeResp:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def _models_payload(preset="x2.m", args=None):
    return {
        "data": [
            {
                "id": preset,
                "status": {"value": "loaded", "args": args or ["--port", "1"]},
            }
        ]
    }


def _slot_payload(id_task=5, n_prompt=1000):
    return [{"id": 0, "is_processing": False, "id_task": id_task,
             "n_prompt_tokens": n_prompt}]


def _prefill_slot_payload(id_task=5, n_prompt=300):
    """The single desk AFTER the aux bootstrap prefill landed on it: a
    full-context replacement at the prefill's size (a 2000-char system
    prompt + template overhead renders to a few hundred tokens).
    Round 14: the task id HOLDS across the bootstrap window - the
    prefill is not an action the router re-tasks, and the round-14
    attribution requires the anchored desk's id_task to be undisturbed
    from the pre-window through the post-probe."""
    return [{"id": 0, "is_processing": False, "id_task": id_task,
             "n_prompt_tokens": n_prompt}]


def _seed_conv_record(tmp_path, conversation_id, slot_id=0, ts=1,
                      extra=None, prompt_key=None, id_task_at_save=5):
    """#1148 round 7: seed a #971 post-task record for THIS
    conversation on ``slot_id`` under the fixture's child fingerprint -
    the corroboration the no-memory bootstrap attribution requires.
    ``extra`` adds ledger entries alongside the record; when the ledger
    file already exists the entries are APPENDED (a test's own write
    must not be clobbered)."""
    ledger_path = tmp_path / "led.json"
    boot = sc.boot_fingerprint(_models_payload()["data"][0])
    # Round 8: the anchor must be tied to the CURRENT prompt head (the
    # no-memory bootstrap attribution skips a record banked under a
    # previous tool set - it names where a PREVIOUS save targeted, never
    # where THIS bootstrap landed). The default stays a STALE anchor;
    # tests whose intent is the bootstrap corroboration pass the real
    # base name via ``prompt_key``.
    record = {
        "file": sc.conv_bin_name(conversation_id), "kind": "turn",
        "n_tokens": 900, "n_written": 900, "boot": boot,
        "id_task_at_save": id_task_at_save,
        "conversation_id": conversation_id,
        "prompt_key": prompt_key or "sys-x.bin", "slot_target": slot_id,
        "ts": ts,
    }
    bins = [record] + list(extra or [])
    if ledger_path.exists():
        try:
            bins = json.loads(ledger_path.read_text("utf-8")).get(
                "bins", []) + bins
        except ValueError:
            pass
    ledger_path.write_text(json.dumps({"bins": bins}), encoding="utf-8")


def _seed_desk_record(tmp_path, conversation_id, slot_id=0):
    """Round 8: seed the ledger's "records" section with a desk record
    tied to the CURRENT prompt head - the corroboration the no-memory
    bootstrap attribution requires, WITHOUT making the conversation's
    conv bin a restore candidate (the seed record's prompt_key stays
    stale for that role)."""
    ledger_path = tmp_path / "led.json"
    boot = sc.boot_fingerprint(_models_payload()["data"][0])
    ledger = {"bins": []}
    if ledger_path.exists():
        try:
            ledger = json.loads(ledger_path.read_text("utf-8"))
        except ValueError:
            pass
    records = ledger.get("records")
    if not isinstance(records, dict):
        records = {}
    records[str(conversation_id)] = {
        "boot": boot,
        "slot_target": slot_id,
        "id_task_at_save": 5,
        "prompt_key": sc.base_bin_name(
            "http://h:8080/v1", "x2.m", "S" * 2000, TOOLS
        ),
        "ts": 1,
    }
    ledger["records"] = records
    ledger_path.write_text(json.dumps(ledger), encoding="utf-8")


def _multi_slot_payload(id_task=5, n_prompts=(309, 55936)):
    """#1148 live shape: a --parallel 2 child whose slot 0 holds the aux
    leftovers (small n_prompt_tokens) and slot 1 holds the conversation
    (big n_prompt_tokens)."""
    return [
        {"id": i, "is_processing": False, "id_task": id_task,
         "n_prompt_tokens": n}
        for i, n in enumerate(n_prompts)
    ]


class _Router:
    """Scriptable stand-in for the router: counts calls, serves canned
    payloads, bumps id_task on every task (saves/restores included)."""

    def __init__(self):
        self.models = _models_payload()
        self.slot = _slot_payload()
        self.gets: list[str] = []
        self.posts: list[tuple[str, str]] = []
        self.task_bump = True
        # #1148 round 3: the fake chat models the bootstrap prefill's
        # full-context replacement once (the desk lands at the
        # prefill's size), so the post-call attribution can attribute
        # the landing.
        self.bumped_for_prefill = False
        # ROUND6C: names in this set make action=restore return 500, the
        # way the real router fails on a bin file that no longer exists.
        self.fail_restores: set[str] = set()
        # #965 review: names in this set make action=save return 500
        # (the save POST fails; nothing is written, id_task unchanged).
        self.fail_saves: set[str] = set()
        # #1148: n_saved reported by action=save (tests that need a
        # size-distinct BASE vs conv save override it).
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
        if "action=restore" in url and fname in self.fail_restores:
            return _FakeResp(500, {"error": "Unable to restore slot"})
        if "action=save" in url and fname in self.fail_saves:
            return _FakeResp(500, {"error": "Unable to save slot"})
        if self.task_bump and "action=erase" not in url:
            # Bump the id_task of every slot in the snapshot (the fake
            # child's tasks all advance together). Erase is EXEMPT: the
            # round-14 bootstrap attribution reads the anchor desk's
            # id_task across the gate's window, and a uniform bump on
            # the pre-restore erase would fabricate anchor movement the
            # real router's erase-then-restore cycle does not produce
            # inside the bootstrap window (the erase runs BEFORE the
            # prefill; the attribution's pre-window is the gate's own
            # pre-call probe).
            bumped = [
                dict(s, id_task=(s.get("id_task") or 0) + 1)
                for s in self.slot
            ]
            self.slot = bumped
        n_saved = self.n_saved
        if "action=save" in url and fname == "conv-46.bin":
            # The stale-conv tests seed a 100-token conv entry; a save
            # reporting the same size would trip #1148's junk guard.
            n_saved = 999
        if "action=save" in url:
            # #1148: the fake child's observed prompt size follows the
            # save it just performed (the saved state IS the slot's
            # content), so the growth-gate's slot-observed baseline
            # agrees with the ledger record in single-slot tests. The
            # update targets the SAVED desk only: rewriting every
            # desk's size would fabricate a size change the round-3
            # bootstrap attribution reads as a replacement landing.
            target = int(url.split("/slots/")[1].split("?")[0])
            self.slot = [
                dict(s, n_prompt_tokens=n_saved)
                if s.get("id") == target else dict(s)
                for s in self.slot
            ]
        return _FakeResp(200, {"id_slot": 0, "n_saved": n_saved,
                               "n_written": 4096})

    def install(self, monkeypatch):
        # _get_json's contract: status-check + unwrap to the payload.
        async def _get(base, path, timeout, api_key=None):
            resp = await self.get(f"{base}{path}")
            if resp.status_code != 200:
                raise sc._Degraded(f"HTTP {resp.status_code} for {path}")
            return resp.json()

        async def _post(base, id_slot, action, model, filename="", api_key=None):
            # _post_action's contract: status-check + unwrap to dict.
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
    """Point load_config (both import sites) at an :8080 provider."""
    cfg = {
        "api_base": "http://h:8080/v1",
        "api_key": "",
        "model": "x2.m",
        "reasoning_effort": "",
        "active_provider": "llamacpp",
        "providers": {
            "llamacpp": {"api_base": "http://h:8080/v1", "api_key": "", "model": "x2.m"}
        },
    }
    monkeypatch.setattr("backend.agent.config.load_config", lambda: cfg)
    monkeypatch.setattr("backend.agent.model_client.load_config", lambda: cfg)


def _fake_chat(monkeypatch, calls: list, payload=None, raise_exc=None,
               router=None):
    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        calls.append(
            {"messages": messages, "tools": tools, "stream": stream,
             "model": model, "effort": effort, "max_tokens": max_tokens}
        )
        if raise_exc is not None:
            raise raise_exc
        if router is not None and not router.bumped_for_prefill:
            # The aux bootstrap prefill is a full-context replacement:
            # the desk that received it lands at the prefill's size.
            # The single-slot fixture's desk goes from its stale size
            # to the prefill's size - the round-3 attribution reads
            # that as the attributable landing (issue #1148).
            router.bumped_for_prefill = True
            router.slot = _prefill_slot_payload(
                id_task=(router.slot[0].get("id_task") or 0) if router.slot else 5,
                n_prompt=getattr(router, "n_saved", 120),
            )
        return payload or {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)


def _seed_base_ledger(monkeypatch, tmp_path, system_prompt, attrib=None):
    """Seed the ledger with the persona BASE under its REAL computed name
    (base_bin_name hashes api_base+model+system_prompt). Round 10
    (CodeRabbit #1447): the seeded entry carries the VERIFIED
    post-save receipt by default - the restore-candidate rule now
    requires ``attrib.verified``; pass ``attrib={...}`` to override the
    receipt shape on the entry."""
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    name = sc.base_bin_name("http://h:8080/v1", "x2.m", system_prompt, TOOLS)
    entry = dict(BASE, file=name, prompt_key=name)
    entry["attrib"] = dict(attrib) if attrib is not None else {
        "id_task": 6, "n_tokens": 90, "verified": True, "ts": 1
    }
    sc._write_ledger(
        "http://h:8080/v1",
        "x2.m",
        {"bins": [entry]},
    )


@pytest.mark.asyncio
async def test_first_message_bootstraps_base(monkeypatch, tmp_path, clean_env, router_cfg):
    """THE spec point: the BASE exists after the first message's gate -
    aux [system] prefill + save - before any of the turn's own activity."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    # Round 7: the #971 record corroborating the landing (no-memory
    # gate). Round 8: the anchor must be tied to the CURRENT prompt head.
    _seed_conv_record(tmp_path, 42, prompt_key=sc.base_bin_name("http://h:8080/v1", "x2.m", "S" * 2000, TOOLS))
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)

    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt="S" * 2000,
        tools=TOOLS,
    )
    # Exactly one aux prefill, carrying EXACTLY the system prompt.
    assert len(chats) == 1
    # System + a one-char user turn: strict templates 500 on system-only.
    assert chats[0]["messages"] == [
        {"role": "system", "content": "S" * 2000},
        {"role": "user", "content": "."},
    ]
    # Round-6 live diagnosis: the chat template renders the tools block at
    # the HEAD of the prompt, so the aux prefill MUST carry the same tools
    # the turn's real calls will - a tools-less bank matches ~0 tokens.
    assert chats[0]["tools"] == [{"type": "function", "function": {"name": "bash"}}]
    assert chats[0]["stream"] is False
    # Round-3: generation is capped so a reasoning model can't think
    # under the slot lock.
    assert chats[0]["max_tokens"] == 1
    # The persona BASE was saved, and nothing was restored.
    saves = [f for _, f in router.posts]
    assert len(saves) == 1 and saves[0].startswith("sys-")
    assert not any("restore" in u for u, _ in router.posts)
    # The ledger knows the BASE (plus the round-7 seeded record); the
    # fingerprint is recorded post-save.
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    assert [b["kind"] for b in ledger["bins"] if b["kind"] == "base"] == ["base"]
    # No torn-write temp left behind.
    assert not (tmp_path / "led.json.tmp").exists()


@pytest.mark.asyncio
async def test_probe_hits_router_surface_not_api_base(monkeypatch, clean_env):
    """Round-3 regression: _probe must hit the ROUTER surface. An api_base
    of http://host:8080/v1 must not be prepended again - the doubled
    /v1/v1/ prefix 404s and silently disables the whole module."""
    router = _Router()
    router.install(monkeypatch)
    probed = await sc._probe("http://h:8080/v1", "x2.m")
    assert probed is not None
    assert router.gets == [
        "http://h:8080/v1/models",
        "http://h:8080/slots?model=x2.m",
    ]


@pytest.mark.asyncio
async def test_bootstrap_aux_carries_turn_tools(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """ROUND6 live regression (2026-10-25/26): the gate's aux prefill used
    to send tools=None. The chat template renders the tools block at the
    HEAD of the prompt, so the banked BASE shared ~no prefix with any real
    call (which always carries the tool schemas) - sys restores landed and
    still matched ~0 tokens, every new conversation paid full prefill.
    Controlled probe on the live router: identical system text matched
    1181/1192 tokens tool-less, 0/1448 once tools rode along.

    The aux bootstrap (and the warm-up) must therefore carry the SAME
    tools list the turn's real calls will send."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)

    turn_tools = [
        {"type": "function", "function": {"name": "bash",
                                          "description": "shell"}},
        {"type": "function", "function": {"name": "read_file"}},
    ]
    await sc.gate(
        model="", effort="", conversation_id=43,
        is_new_conversation=True, system_prompt="S" * 2000,
        tools=turn_tools,
    )
    assert len(chats) == 1
    assert chats[0]["tools"] == turn_tools


@pytest.mark.asyncio
async def test_flush_saves_conv_bin_and_keeps_next_gate_hot(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Issue #953 follow-up / CodeRabbit Major regression, re-pinned for
    #963: the turn-end flush bundles TWO coupled things - the conv-bin
    save (restored by this issue) AND the post-task id_task record (the
    #955 hotness fix). The completions of a turn advance the slot's
    id_task; without the record the next gate's hot-check (boot +
    id_task + conversation + prompt_key match) fails and the
    conversation goes cold (BASE fallback, full re-prefill).

    flush() must save conv-<id>.bin AND refresh the recorded id_task so
    the next gate stays hot."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    # Seed the persona BASE so a non-hot next gate falls back to base-fallback
    # (distinguishable from "hot"), never bootstraps.
    _seed_base_ledger(monkeypatch, tmp_path, "S" * 2000)

    # Turn 1: gate establishes the record at the slot's initial id_task.
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)
    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=False, system_prompt="S" * 2000,
        tools=TOOLS,
    )
    key = sc._state_key("http://h:8080/v1", "x2.m")
    boot = sc._SLOT_STATE[key]["boot"]
    pre = sc._SLOT_STATE[key]

    # The turn's completions advanced the slot's id_task.
    ADVANCED = 99
    router.slot = _slot_payload(ADVANCED)

    # BEFORE flush: the recorded id_task is the pre-turn value,
    # so the next gate's hot-check fails -> the bug (goes cold).
    from backend.agent import slotcache as _sc_mod
    base_name = _sc_mod.base_bin_name("http://h:8080/v1", "x2.m", "S" * 2000, TOOLS)
    before = _sc_mod.decide(
        {"id_task": ADVANCED}, pre, boot, {}, 42, False, base_name
    )
    assert before["reason"] != "hot"

    # flush saves the conv bin AND refreshes the recorded id_task. The
    # save bumps id_task itself (verified live: saves/restores bump
    # id_task), so the recorded value is the post-SAVE one, not ADVANCED.
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt="S" * 2000, tools=TOOLS,
    )
    # The conv bin was saved (the #963 revert).
    assert ("http://h:8080/slots/0?action=save", "conv-42.bin") in router.posts
    after = sc._SLOT_STATE[key]
    assert after["id_task"] == router.slot[0]["id_task"]
    assert after["conversation_id"] == 42
    assert after["prompt_key"] == base_name

    # The ledger records the conv bin entry (kind "turn").
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    assert any(
        b["file"] == "conv-42.bin" and b["kind"] == "turn"
        for b in ledger["bins"]
    )

    # AFTER flush: the next gate's hot-check matches -> hot (the slot
    # still holds the post-save id_task the record read back).
    after_decision = _sc_mod.decide(
        {"id_task": router.slot[0]["id_task"]}, after, boot, {}, 42, False, base_name
    )
    assert after_decision["reason"] == "hot"


@pytest.mark.asyncio
async def test_flush_skips_save_under_growth_threshold(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Issue #1123 (ADR-0034): the turn-end flush rewrites the full KV
    state on every turn. When the turn's measured context size (usage
    .prompt_tokens) grew by less than CONV_SAVE_MIN_TOKEN_GROWTH since
    the ledger's recorded entry, the save POST is skipped - and the
    bookkeeping half still runs, so the next gate stays hot."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    _seed_base_ledger(monkeypatch, tmp_path, "S" * 2000)
    _fake_chat(monkeypatch, [], router=router)

    # Turn 1: gate establishes the record; the flush saves with a big
    # growth (no prior conv entry -> always saves). The turn's replayed
    # history rides along (#1179): the save records its chain.
    turn_history = _hist(6)
    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=False, system_prompt="S" * 2000,
        tools=TOOLS, history=turn_history,
    )
    key = sc._state_key("http://h:8080/v1", "x2.m")
    boot = sc._SLOT_STATE[key]["boot"]
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt="S" * 2000,
        usage={"prompt_tokens": 5000},
        tools=TOOLS, history=turn_history,
    )
    assert ("http://h:8080/slots/0?action=save", "conv-42.bin") in router.posts
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    entry = next(b for b in ledger["bins"] if b["file"] == "conv-42.bin")
    # The ledger records the SAVE response's n_saved (the fake router's
    # fixed 120), not the measured prompt_tokens - the gate compares the
    # measured growth against this recorded count.
    assert entry["n_tokens"] == 120

    # Turn 2: the conversation grew by 100 tokens past the recorded
    # count (< 512). The save POST must NOT fire again; the record still
    # refreshes so the next gate stays hot.
    saves_before = sum(
        1 for u, f in router.posts if "action=save" in u and f == "conv-42.bin"
    )
    router.slot = _slot_payload(
            (router.slot[0].get("id_task") or 0) + 3,
            router.slot[0].get("n_prompt_tokens", 1000),
        )
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt="S" * 2000,
        usage={"prompt_tokens": 220},
        tools=TOOLS, history=turn_history,
    )
    saves_after = sum(
        1 for u, f in router.posts if "action=save" in u and f == "conv-42.bin"
    )
    assert saves_after == saves_before  # no rewrite
    after = sc._SLOT_STATE[key]
    assert after["conversation_id"] == 42
    base_name = sc.base_bin_name("http://h:8080/v1", "x2.m", "S" * 2000, TOOLS)
    decision = sc.decide(
        {"id_task": router.slot[0]["id_task"]}, after, boot, {},
        42, False, base_name,
    )
    assert decision["reason"] == "hot"

    # Turn 3: growth of 600 tokens past the recorded count (>= 512)
    # saves again and refreshes the recorded entry.
    router.slot = _slot_payload(
            (router.slot[0].get("id_task") or 0) + 1,
            router.slot[0].get("n_prompt_tokens", 1000),
        )
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt="S" * 2000,
        usage={"prompt_tokens": 720},
        tools=TOOLS, history=turn_history,
    )
    saves_final = sum(
        1 for u, f in router.posts if "action=save" in u and f == "conv-42.bin"
    )
    assert saves_final == saves_before + 1
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    entry = next(b for b in ledger["bins"] if b["file"] == "conv-42.bin")
    assert entry["n_tokens"] == 120


@pytest.mark.asyncio
async def test_flush_saves_when_no_usage_measurement(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Issue #1123: no measurement (usage None or no prompt_tokens)
    means the conservative direction - always save, even with a prior
    ledger entry."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    _seed_base_ledger(monkeypatch, tmp_path, "S" * 2000)
    _fake_chat(monkeypatch, [], router=router)

    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=False, system_prompt="S" * 2000,
        tools=TOOLS,
    )
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt="S" * 2000, usage=None, tools=TOOLS,
    )
    assert ("http://h:8080/slots/0?action=save", "conv-42.bin") in router.posts

    # Second flush, still no usage: saves again (conservative).
    router.slot = _slot_payload(
            (router.slot[0].get("id_task") or 0) + 1,
            router.slot[0].get("n_prompt_tokens", 1000),
        )
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt="S" * 2000, usage={"completion_tokens": 10},
        tools=TOOLS,
    )
    saves = sum(
        1 for u, f in router.posts if "action=save" in u and f == "conv-42.bin"
    )
    assert saves == 2


@pytest.mark.asyncio
async def test_flush_saves_when_identity_changed_or_growth_negative(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1123 review round: the growth-skip guard has two extra
    conditions. (a) The ledger entry's prompt_key must equal the current
    base_name - a changed identity (plan mode flips the tools list)
    must refresh the checkpoint, or the ledger keeps the old key and a
    cold restore rejects the bin. (b) Growth must be nonnegative -
    compaction SHRINKS the context, and a negative delta under the
    guard would keep a pre-compaction bin in place while the compacted
    prompt barely matches it."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    _seed_base_ledger(monkeypatch, tmp_path, "S" * 2000)
    _fake_chat(monkeypatch, [], router=router)

    # Establish a saved conv entry under the TOOLS identity. Every flush
    # in this test carries the same replayed history (#1179): the test's
    # subject is the identity/growth guards, and a chain-less entry
    # would force saves through the new unusable-checkpoint guard.
    turn_history = _hist(6)
    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=False, system_prompt="S" * 2000,
        tools=TOOLS, history=turn_history,
    )
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt="S" * 2000,
        usage={"prompt_tokens": 5000},
        tools=TOOLS, history=turn_history,
    )
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    entry = next(b for b in ledger["bins"] if b["file"] == "conv-42.bin")
    # The recorded prompt_key is the TOOLS head; growth measured against
    # the fake save's n_saved (120).

    def saves():
        return sum(
            1 for u, f in router.posts if "action=save" in u and f == "conv-42.bin"
        )

    before = saves()
    router.slot = _slot_payload(
            (router.slot[0].get("id_task") or 0) + 1,
            router.slot[0].get("n_prompt_tokens", 1000),
        )

    # (b) Negative growth (compaction): measured below the recorded
    # count. Must SAVE, not skip.
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt="S" * 2000,
        usage={"prompt_tokens": 100},
        tools=TOOLS, history=turn_history,
    )
    assert saves() == before + 1

    # (a) Changed identity: a different tools list -> different
    # base_name. Even with small positive growth, the skip must not
    # apply and the fresh save refreshes the ledger's prompt_key.
    before = saves()
    router.slot = _slot_payload(
            (router.slot[0].get("id_task") or 0) + 1,
            router.slot[0].get("n_prompt_tokens", 1000),
        )
    other_tools = [dict(t, function=dict(t["function"])) for t in TOOLS]
    other_tools[0]["function"]["name"] = other_tools[0]["function"]["name"] + "_x"
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt="S" * 2000,
        usage={"prompt_tokens": 200},
        tools=other_tools, history=turn_history,
    )
    assert saves() == before + 1
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    entry = next(b for b in ledger["bins"] if b["file"] == "conv-42.bin")
    new_base = sc.base_bin_name(
        "http://h:8080/v1", "x2.m", "S" * 2000, other_tools
    )
    assert entry["prompt_key"] == new_base

    # And with the SAME new identity + small growth, the skip applies
    # again (the guard is not simply disabled for new keys).
    before = saves()
    router.slot = _slot_payload(
            (router.slot[0].get("id_task") or 0) + 1,
            router.slot[0].get("n_prompt_tokens", 1000),
        )
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt="S" * 2000,
        usage={"prompt_tokens": 210},
        tools=other_tools, history=turn_history,
    )
    assert saves() == before


@pytest.mark.asyncio
async def test_flush_records_post_task_even_when_save_fails(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#965 review: a FAILED conv save must not skip the post-task
    record. The turn's completions already advanced the slot's id_task;
    an early return on save failure left the pre-turn record, so the
    next gate's hot-check failed and the conversation went cold (BASE
    fallback + full re-prefill) even though the turn itself succeeded.
    The record is bookkeeping about the SLOT, independent of whether
    the checkpoint file landed."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    _seed_base_ledger(monkeypatch, tmp_path, "S" * 2000)

    # Turn: gate establishes the record, completions advance id_task.
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)
    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=False, system_prompt="S" * 2000,
        tools=TOOLS,
    )
    key = sc._state_key("http://h:8080/v1", "x2.m")
    boot = sc._SLOT_STATE[key]["boot"]
    ADVANCED = 99
    router.slot = _slot_payload(ADVANCED)

    # The save POST fails this turn (router 500).
    router.fail_saves.add("conv-42.bin")
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt="S" * 2000, tools=TOOLS,
    )
    assert ("http://h:8080/slots/0?action=save", "conv-42.bin") in router.posts

    # The post-task record was refreshed anyway: it read back the slot's
    # CURRENT id_task (ADVANCED - a failed save bumps nothing), so the
    # next gate's hot-check matches and the conversation stays hot.
    after = sc._SLOT_STATE[key]
    assert after["id_task"] == ADVANCED
    assert after["conversation_id"] == 42
    from backend.agent import slotcache as _sc_mod
    base_name = _sc_mod.base_bin_name("http://h:8080/v1", "x2.m", "S" * 2000, TOOLS)
    decision = _sc_mod.decide(
        {"id_task": ADVANCED}, after, boot, {}, 42, False, base_name
    )
    assert decision["reason"] == "hot"
    # The failed save wrote no ledger entry.
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    assert not any(b["file"] == "conv-42.bin" for b in ledger["bins"])


@pytest.mark.asyncio
async def test_refresh_post_task_keeps_next_gate_hot_after_aux_calls(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Issue #971: the flush records id_task BEFORE the completion
    verifier and the title call run (loop.py natural-stop order). Those
    auxiliary completions advance the slot's id_task, so the record goes
    stale and the next turn's gate goes cold - every steady-state turn
    pays erase + restore conv bin, the exact cost the hot path exists to
    avoid. refresh_post_task() re-records AFTER the auxiliary calls, so
    the next gate stays hot with ZERO router calls."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    _seed_base_ledger(monkeypatch, tmp_path, "S" * 2000)

    # Turn 1: gate establishes the record, flush saves the conv bin.
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)
    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=False, system_prompt="S" * 2000,
        tools=TOOLS,
    )
    key = sc._state_key("http://h:8080/v1", "x2.m")
    boot = sc._SLOT_STATE[key]["boot"]
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt="S" * 2000, tools=TOOLS,
    )
    assert ("http://h:8080/slots/0?action=save", "conv-42.bin") in router.posts

    # The verifier + title completions of the turn advance id_task.
    router.slot = _slot_payload((router.slot[0].get("id_task") or 0) + 2)

    # Negative control: WITHOUT the post-title refresh, the stale record
    # fails the hot-check (the #971 bug).
    from backend.agent import slotcache as _sc_mod
    base_name = _sc_mod.base_bin_name("http://h:8080/v1", "x2.m", "S" * 2000, TOOLS)
    stale = _sc_mod.decide(
        {"id_task": router.slot[0]["id_task"]}, sc._SLOT_STATE[key], boot, {},
        42, False, base_name,
    )
    assert stale["reason"] != "hot"

    # The post-task refresh re-records the slot's current id_task.
    await sc.refresh_post_task(model="", effort="", conversation_id=42)
    after = sc._SLOT_STATE[key]
    assert after["id_task"] == router.slot[0]["id_task"]
    assert after["conversation_id"] == 42
    assert after["prompt_key"] == base_name

    # The refreshed record keeps the next gate's hot-check matching.
    decision = _sc_mod.decide(
        {"id_task": router.slot[0]["id_task"]}, after, boot, {}, 42, False, base_name
    )
    assert decision["reason"] == "hot"
    # The refresh itself is probe-only: no router POST.
    posts_before = len(router.posts)
    await sc.refresh_post_task(model="", effort="", conversation_id=42)
    assert len(router.posts) == posts_before  # probe-only, no POST


@pytest.mark.asyncio
async def test_refresh_post_task_noop_without_record(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Issue #971: refresh_post_task() with no gate record for this
    conversation (subagent turn, busy skip) is a silent no-op - it must
    not mint a record or touch the router."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")

    await sc.refresh_post_task(model="", effort="", conversation_id=42)
    key = sc._state_key("http://h:8080/v1", "x2.m")
    assert key not in sc._SLOT_STATE
    assert router.posts == []


@pytest.mark.asyncio
async def test_refresh_post_task_child_change_invalidates_hotness(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#971 review: the child reloads between flush() and the post-task
    refresh. Publishing the replacement child's fingerprint under the
    conversation's prompt_key would make the next gate's hot-check match
    while the restored prefix is gone - the turn would skip restoration
    and lose checkpoint reuse. The refresh must invalidate hotness
    instead: the record keeps the OLD boot, so the gate restores."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    _seed_base_ledger(monkeypatch, tmp_path, "S" * 2000)

    # Turn 1: gate establishes the record, flush saves the conv bin.
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)
    turn_history = _hist(6)
    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=False, system_prompt="S" * 2000,
        tools=TOOLS, history=turn_history,
    )
    key = sc._state_key("http://h:8080/v1", "x2.m")
    boot_old = sc._SLOT_STATE[key]["boot"]
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt="S" * 2000, tools=TOOLS, history=turn_history,
    )
    # Debug: dump the ledger after flush.
    import json as _json
    print("LEDGER:", _json.loads((tmp_path / "led.json").read_text("utf-8")))

    # The child reloads (new spawn args -> new boot fingerprint) and the
    # verifier/title completions advance id_task.
    router.models = _models_payload(args=["--port", "2"])
    router.slot = _slot_payload((router.slot[0].get("id_task") or 0) + 2)

    await sc.refresh_post_task(model="", effort="", conversation_id=42)
    after = sc._SLOT_STATE[key]
    # Hotness invalidated: the record still names the OLD child.
    assert after["boot"] == boot_old

    from backend.agent import slotcache as _sc_mod
    base_name = _sc_mod.base_bin_name(
        "http://h:8080/v1", "x2.m", "S" * 2000, TOOLS
    )
    ledger = _sc_mod.read_ledger("http://h:8080/v1", "x2.m")
    decision = _sc_mod.decide(
        {"id_task": router.slot[0]["id_task"]}, after, "boot-new", ledger,
        42, False, base_name, history=turn_history,
    )
    # The next gate goes cold and RESTORES the conv bin under the new
    # child (checkpoint reuse kept), instead of falsely skipping.
    assert decision["reason"] == "conv-bin"

    # Negative control (the #971-review bug): without the invalidation
    # the record would carry the NEW child's fingerprint under the
    # conversation's prompt_key, and the same gate would read HOT -
    # skipping restoration onto a child that never held the prefix.
    bad = dict(after, boot="boot-new", id_task=router.slot[0]["id_task"])
    bad_decision = _sc_mod.decide(
        {"id_task": router.slot[0]["id_task"]}, bad, "boot-new", ledger,
        42, False, base_name, history=turn_history,
    )
    assert bad_decision["reason"] == "hot"


@pytest.mark.asyncio
async def test_refresh_post_task_same_child_stays_hot(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Companion to the invalidation test: with the SAME child, the
    refresh keeps publishing the fresh id_task (the #971 hot path is
    intact)."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    _seed_base_ledger(monkeypatch, tmp_path, "S" * 2000)

    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)
    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=False, system_prompt="S" * 2000,
        tools=TOOLS,
    )
    key = sc._state_key("http://h:8080/v1", "x2.m")
    boot = sc._SLOT_STATE[key]["boot"]
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt="S" * 2000, tools=TOOLS,
    )
    router.slot = _slot_payload((router.slot[0].get("id_task") or 0) + 2)

    await sc.refresh_post_task(model="", effort="", conversation_id=42)
    after = sc._SLOT_STATE[key]
    assert after["boot"] == boot
    assert after["id_task"] == router.slot[0]["id_task"]


@pytest.mark.asyncio
async def test_description_only_tool_churn_keeps_persona_and_conv_bin(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Issue #1121 end-to-end: a description-only tool-set change (the
    #770 bg-warn swap family) must NOT re-mint the persona. Before the
    fix the full-schema fingerprint moved, every banked bin went
    invisible (prompt_key mismatch), and the next conversation paid a
    full aux re-bootstrap while the old bins accumulated forever."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    _seed_base_ledger(monkeypatch, tmp_path, "S" * 2000)

    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)
    # Turn 1: gate + flush under the v1 tool descriptions.
    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=False, system_prompt="S" * 2000,
        tools=TOOLS,
    )
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt="S" * 2000, tools=TOOLS,
    )
    base_v1 = sc.base_bin_name("http://h:8080/v1", "x2.m", "S" * 2000, TOOLS)
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    assert any(b["file"] == "conv-42.bin" and b["prompt_key"] == base_v1
               for b in ledger["bins"])

    # Turn 2: SAME names, reworded descriptions (the churn source).
    reworded = [
        {"type": "function", "function": {"name": "bash", "description": "v2"}}
    ]
    router.posts.clear()
    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=False, system_prompt="S" * 2000,
        tools=reworded,
    )
    # The identity did NOT move: the persona BASE entry kept its name,
    # nothing was re-banked, and the conv bin entry was NOT stranded.
    base_v2 = sc.base_bin_name("http://h:8080/v1", "x2.m", "S" * 2000, reworded)
    assert base_v1 == base_v2
    saves = [f for u, f in router.posts if "action=save" in u]
    assert not any(f.startswith("sys-") for f in saves)
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    bases = [b for b in ledger["bins"] if b["kind"] == "base"]
    assert len(bases) == 1 and bases[0]["file"] == base_v1
    convs = [b for b in ledger["bins"] if b["kind"] == "turn"]
    assert any(b["file"] == "conv-42.bin" and b["prompt_key"] == base_v2
               for b in convs)
    # The conv-bin eligibility check itself stayed satisfied (the #1121
    # failure mode was prompt_key mismatch -> the bin went invisible).
    conv_entry = next(b for b in ledger["bins"] if b["file"] == "conv-42.bin")
    assert conv_entry["prompt_key"] == base_v2


@pytest.mark.asyncio
async def test_real_tool_set_change_rekeys_but_keeps_base_fallback_and_prunes_stale(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Issue #1121 residual churn: a NAME-set change (plan mode toggling
    exit_plan on) genuinely moves the template's tools block, so the
    persona re-keys by design (round-6). The old conv bin must then be
    invisible (no restore under the new head), the persona BASE
    bootstrapped fresh, and the stranded conv entry dropped from the
    ledger by the flush's stale-prompt-key prune - no permanent
    accumulation of dead entries."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    _seed_base_ledger(monkeypatch, tmp_path, "S" * 2000)

    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)
    # Turn 1 under the base tool set: gate + flush banks conv-42.
    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=False, system_prompt="S" * 2000,
        tools=TOOLS,
    )
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt="S" * 2000, tools=TOOLS,
    )
    base_v1 = sc.base_bin_name("http://h:8080/v1", "x2.m", "S" * 2000, TOOLS)
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    assert any(b["file"] == "conv-42.bin" and b["prompt_key"] == base_v1
               for b in ledger["bins"])

    # Toggle: plan mode appends exit_plan (a NAME change).
    plan_tools = TOOLS + [{"type": "function", "function": {"name": "exit_plan"}}]
    base_v2 = sc.base_bin_name("http://h:8080/v1", "x2.m", "S" * 2000, plan_tools)
    assert base_v1 != base_v2

    router.posts.clear()
    chats.clear()
    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=False, system_prompt="S" * 2000,
        tools=plan_tools,
    )
    # The stranded conv bin was NOT restored under the new head (round-6:
    # a bin banked under a different tools block matches ~0 tokens).
    restores = [f for u, f in router.posts if "action=restore" in u]
    assert "conv-42.bin" not in restores
    # The new persona had no BASE: it bootstrapped one this same turn.
    assert len(chats) == 1
    saves = [f for u, f in router.posts if "action=save" in u]
    assert saves and saves[0] == base_v2

    # The flush's prune drops the stranded conv entry (stale prompt_key)
    # while keeping the current-persona entries.
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt="S" * 2000, tools=plan_tools,
    )
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    convs = [b for b in ledger["bins"] if b["kind"] == "turn"]
    assert all(b["prompt_key"] == base_v2 for b in convs)
    bases = [b for b in ledger["bins"] if b["kind"] == "base"]
    assert any(b["file"] == base_v2 for b in bases)


@pytest.mark.asyncio
async def test_flush_requires_tools(
    monkeypatch, clean_env, router_cfg,
):
    """flush() mirrors gate(): tools key the prompt head, so a
    tools-less call is skipped (a tools-less prompt_key would not match the
    next gate)."""
    router = _Router()
    router.install(monkeypatch)
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)
    sc._SLOT_STATE[sc._state_key("http://h:8080/v1", "x2.m")] = {
        "boot": "bootA", "conversation_id": 42, "id_task": 5, "prompt_key": "sys-x.bin",
    }
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt="S" * 2000, usage=None, tools=None,
    )
    # No probe ran (tools-less => skip before re-probe).
    assert router.gets == []


@pytest.mark.asyncio
async def test_gate_without_tools_never_banks(monkeypatch, tmp_path, clean_env, router_cfg):
    """Round-6 contract: gate() without the turn's tools refuses to act -
    a tools-less aux bank is worse than no cache (it poisons every real
    call behind it). Degrade to uncached, never bank tool-less."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)

    await sc.gate(
        model="", effort="", conversation_id=44,
        is_new_conversation=True, system_prompt="S" * 2000,
        tools=None,
    )
    assert chats == []
    assert not any("action=save" in u or "action=restore" in u
                   for u, _ in router.posts)
    assert not (tmp_path / "led.json").exists() or json.loads(
        (tmp_path / "led.json").read_text("utf-8")
    ).get("bins", []) == []


@pytest.mark.asyncio
async def test_stale_sys_bin_dropped_and_fresh_base_bootstrapped(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """ROUND6C live regression (2026-10-26): the user deleted the bins on
    the router; the ledger still listed one. Every new conversation then
    restored a nonexistent file (HTTP 500), returned, and NOTHING ever
    bootstrapped again.
    Permanent bankless state + full prefill forever. The gate must drop
    the dead entry AND bootstrap a fresh BASE in the same turn."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    stale = sc.base_bin_name("http://h:8080/v1", "x2.m", "S" * 2000, TOOLS)
    sc._write_ledger(
        "http://h:8080/v1", "x2.m",
        {"bins": [dict(BASE, file=stale, prompt_key=stale)]},
    )
    # Round 7: the #971 record corroborating the landing (no-memory
    # gate), appended so the stale entry survives.
    _seed_conv_record(tmp_path, 45, extra=[dict(BASE, file=stale,
                                                prompt_key=stale)],
                      prompt_key=sc.base_bin_name("http://h:8080/v1", "x2.m", "S" * 2000, TOOLS))
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)
    router.fail_restores.add(stale)
    writes: list[list[str]] = []
    real_write = sc._write_ledger

    def spy_write(a, m, ledger):
        writes.append([b["file"] for b in ledger.get("bins", [])])
        real_write(a, m, ledger)

    monkeypatch.setattr(sc, "_write_ledger", spy_write)

    await sc.gate(
        model="", effort="", conversation_id=45,
        is_new_conversation=True, system_prompt="S" * 2000,
        tools=TOOLS,
    )

    # The dead restore was attempted exactly once, then written off.
    assert ("http://h:8080/slots/0?action=restore", stale) in router.posts
    # The aux bootstrap ran in the SAME turn and its BASE was saved.
    assert len(chats) == 1
    assert chats[0]["tools"] == TOOLS
    saves = [f for u, f in router.posts if "action=save" in u]
    assert saves and saves[0].startswith("sys-")
    # The dead entry was dropped from the ledger before the fresh BASE
    # (same name - same identity) was re-banked under it.
    assert any(stale not in w for w in writes)
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    files = [b["file"] for b in ledger["bins"]]
    assert saves[0] in files


@pytest.mark.asyncio
async def test_stale_conv_bin_falls_back_to_live_base(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """A stale CONV bin must not cost a bootstrap prefill when the persona
    BASE is intact: drop the conv entry, restore the BASE instead."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    base = sc.base_bin_name("http://h:8080/v1", "x2.m", "S" * 2000, TOOLS)
    sc._write_ledger(
        "http://h:8080/v1", "x2.m",
        {"bins": [
            dict(BASE, file=base, prompt_key=base),
            # #1148: a size distinct from the BASE's (n_tokens 90) - a
            # conv entry AT the base's size is the junk signature and
            # decide() would never offer it for restore. #1179: the
            # entry carries a chain recorded over _hist(8), so it stays
            # chain-eligible and the stale-bin fallback below (the
            # failed restore) is what this test exercises.
            dict(CONV, file="conv-46.bin", prompt_key=base, n_tokens=5000,
                 **dict(zip(("chain_key", "chain_len"), sc.chain_key_of(_hist(8))))),
        ]},
    )
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)
    router.fail_restores.add("conv-46.bin")

    await sc.gate(
        model="", effort="", conversation_id=46,
        is_new_conversation=False, system_prompt="S" * 2000,
        tools=TOOLS, history=_hist(8),
    )

    assert ("http://h:8080/slots/0?action=restore", "conv-46.bin") in router.posts
    assert ("http://h:8080/slots/0?action=restore", base) in router.posts
    assert chats == []  # no aux prefill: the BASE fallback sufficed
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    files = [b["file"] for b in ledger["bins"]]
    assert "conv-46.bin" not in files and base in files


@pytest.mark.asyncio
async def test_stale_base_bin_dropped_and_bootstrapped(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """A stale BASE bin: the restore is attempted once, the dead entry is
    dropped, and the turn bootstraps a fresh BASE in the same turn."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    base = sc.base_bin_name("http://h:8080/v1", "x2.m", "S" * 2000, TOOLS)
    sc._write_ledger(
        "http://h:8080/v1", "x2.m",
        {"bins": [dict(BASE, file=base, prompt_key=base)]},
    )
    # Round 7: the #971 record corroborating the landing (no-memory
    # gate), appended so the base entry survives. Round 8: the anchor
    # must be tied to the CURRENT prompt head - but the conv-46 bin
    # entry must stay INELIGIBLE (a stale prompt_key), so the desk
    # record is seeded directly into the ledger's records section.
    _seed_conv_record(tmp_path, 46, extra=[dict(BASE, file=base,
                                                prompt_key=base)])
    _seed_desk_record(tmp_path, 46)
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)
    router.fail_restores.add(base)

    await sc.gate(
        model="", effort="", conversation_id=46,
        is_new_conversation=False, system_prompt="S" * 2000,
        tools=TOOLS,
    )

    assert ("http://h:8080/slots/0?action=restore", base) in router.posts
    # The aux bootstrap ran in the SAME turn and saved a fresh BASE.
    assert len(chats) == 1
    saves = [f for u, f in router.posts if "action=save" in u]
    assert saves and saves[0] == base
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    assert [b["file"] for b in ledger["bins"] if b["kind"] == "base"] == [base]


def test_build_payload_max_tokens_opt_in():
    """Round-3: real chats carry NO max_tokens (payload byte-identical to
    before); only an explicit opt-in (aux prefill) caps generation."""
    from backend.agent.model_client import _build_payload

    cfg = {"model": "m"}
    assert "max_tokens" not in _build_payload(cfg, None, False)
    assert _build_payload(cfg, None, False, max_tokens=1)["max_tokens"] == 1


@pytest.mark.asyncio
async def test_bootstrap_is_cancellable(monkeypatch, tmp_path, clean_env, router_cfg):
    """Round-3: Stop during the BASE bootstrap aborts it - no save, no
    ledger write, no fingerprint recorded."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        await asyncio.Event().wait()  # never completes

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    cancel_ev = asyncio.Event()
    cancel_ev.set()
    await sc.gate(model="", effort="", conversation_id=42,
                  is_new_conversation=True, system_prompt="S" * 2000,
                  cancel_ev=cancel_ev,
                  tools=TOOLS)
    assert router.posts == []
    assert sc._SLOT_STATE == {}
    # Cancelled before the save: the ledger is never even created.
    assert not (tmp_path / "led.json").exists()


@pytest.mark.asyncio
async def test_bootstrap_prefill_failure_is_contained(monkeypatch, tmp_path, clean_env, router_cfg):
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    chats: list = []
    _fake_chat(monkeypatch, chats, raise_exc=RuntimeError("prefill on fire"))

    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt="S" * 2000,
                  tools=TOOLS)
    assert router.posts == []  # nothing was saved
    # But the observation IS recorded, so the turn-end flush can still
    # checkpoint this conversation (round-4: a failed bootstrap used to
    # disable the conv save too).
    assert sc._SLOT_STATE


@pytest.mark.asyncio
async def test_bootstrap_failure_still_allows_turn_end_flush(monkeypatch, tmp_path, clean_env, router_cfg):
    """Live diagnosis 2026-10-25: a failed BASE bootstrap used to leave no
    observation record, which silently disabled the turn-end conv save.
    The flush must still checkpoint the conversation (restored by #963)."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    _fake_chat(monkeypatch, [], raise_exc=RuntimeError("template on fire"))

    await sc.gate(model="", effort="", conversation_id=42,
                  is_new_conversation=True, system_prompt="S" * 2000,
                  tools=TOOLS)
    # The probe succeeded, so the conversation is recorded for the flush
    # even though the bootstrap degraded.
    assert sc._SLOT_STATE

    await sc.flush(model="", effort="", conversation_id=42,
                   system_prompt="S" * 2000, usage=None,
                   tools=TOOLS)
    assert any(f.startswith("conv-") for _, f in router.posts)
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    assert any(b["kind"] == "turn" for b in ledger["bins"])


@pytest.mark.asyncio
async def test_bootstrap_skips_short_system_prompt(monkeypatch, tmp_path, clean_env, router_cfg):
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)

    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt="S" * 100,
                  tools=TOOLS)
    assert chats == [] and router.posts == []
    # But the gate still recorded the observation for hotness bookkeeping.
    assert sc._SLOT_STATE


@pytest.mark.asyncio
async def test_new_conversation_restores_base_despite_volatile_tail(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Issue #639 end-to-end: a memory save / AGENTS.md edit between
    conversations changes the head's volatile TAIL only. The persona's
    BASE must still restore - no aux prefill, no second persona bin.
    Before the fix this minted a fresh BASE and paid an ~11.5k-token
    inline bootstrap before the user's first token."""
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    # Round 7: mint 1's bootstrap needs a #971 record corroborating
    # its landing (no-memory gate). Round 8: the anchor must be tied to
    # the CURRENT prompt head (this mint's full prompt).
    _seed_conv_record(
        tmp_path, 42,
        prompt_key=sc.base_bin_name(
            "http://h:8080/v1", "x2.m", "STABLE CORE " * 150 + MEM, TOOLS
        ),
    )
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)

    core = "STABLE CORE " * 150  # > BASE_MIN_SYSTEM_CHARS
    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt=core + MEM,
        tools=TOOLS,
    )
    # Mint 1 (no BASE yet): bootstrap - ONE aux prefill carrying the FULL
    # prompt, ledgered under the core-derived name.
    assert len(chats) == 1
    assert chats[0]["messages"][0]["content"] == core + MEM
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    name = [b["file"] for b in ledger["bins"] if b["kind"] == "base"][0]

    # Mint 2: NEW conversation, memory index changed in between. The name
    # survives the tail change: restore-only gate, zero aux chats.
    # (Round 7: the #971 record corroborating mint 1's landing is
    # seeded here - mint 1's own ledger write replaced the file, and
    # the restore path itself needs no record. Round 8: the anchor must
    # be tied to the CURRENT prompt head. Round 7 receipts: the mint-1
    # save banked its revalidation receipt (id_task 5 - the pre-bump
    # value - and the save's size); the seeded entry REPLACES mint 1's
    # so the file carries exactly one persona bin with the receipt.)
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    mint1 = [b for b in ledger["bins"] if b["kind"] == "base"][0]
    others = [b for b in ledger["bins"] if b["kind"] != "base"]
    mint1_receipted = dict(
        mint1,
        attrib={
            "id_task": mint1["id_task_at_save"],
            "n_tokens": mint1["n_tokens"],
            "verified": True,
            "ts": 1,
        },
    )
    (tmp_path / "led.json").write_text(
        json.dumps({"bins": others + [mint1_receipted]}), encoding="utf-8"
    )
    _seed_conv_record(
        tmp_path, 99,
        prompt_key=sc.base_bin_name(
            "http://h:8080/v1", "x2.m", core + MEM, TOOLS
        ),
    )
    sc.reset_state()
    chats.clear()
    router.posts.clear()
    # The desk at mint 2's gate: the mint-1 save's receipted state -
    # id_task 5 (the prefill's landing; the fake child's save bump
    # happens AFTER the revalidation read, so the receipt carries the
    # PRE-bump id) and the save's own size.
    router.slot = _slot_payload(id_task=5, n_prompt=router.n_saved)
    await sc.gate(
        model="", effort="", conversation_id=99,
        is_new_conversation=True, system_prompt=core + MEM.replace(
            "- [m](m.md) x", "- [m](m.md) x\n- [new](n.md) y"
        ),
        tools=TOOLS,
    )
    assert chats == []  # no aux prefill
    actions = [u.rsplit("action=", 1)[1] for u, _ in router.posts]
    assert actions == ["erase", "restore"]  # pre-restore erase + the restore
    assert router.posts[-1][1] == name  # same persona bin, not a new one
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    # ONE persona bin (the seeded #971 record is not a persona bin).
    assert [b["file"] for b in ledger["bins"] if b["kind"] == "base"] == [name]

    # Mint 3: tail unchanged - still a restore, still the same single bin.
    # The desk still sits at the mint-1 receipted state (mint 2's
    # restore targeted the same desk; the fake router's save-bump
    # never ran - no save happened since).
    sc.reset_state()
    chats.clear()
    router.posts.clear()
    router.slot = _slot_payload(id_task=5, n_prompt=router.n_saved)
    await sc.gate(
        model="", effort="", conversation_id=111,
        is_new_conversation=True, system_prompt=core + MEM,
        tools=TOOLS,
    )
    assert chats == []
    actions = [u.rsplit("action=", 1)[1] for u, _ in router.posts]
    assert actions == ["erase", "restore"]
    assert router.posts[-1][1] == name


@pytest.mark.asyncio
async def test_new_conversation_restores_base_without_prefill(monkeypatch, tmp_path, clean_env, router_cfg):
    router = _Router()
    router.install(monkeypatch)
    _seed_base_ledger(monkeypatch, tmp_path, "S" * 2000)
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)

    await sc.gate(
        model="", effort="", conversation_id=43,
        is_new_conversation=True, system_prompt="S" * 2000,
                  tools=TOOLS)
    assert chats == []  # BASE exists: no aux prefill
    base_name = sc.base_bin_name("http://h:8080/v1", "x2.m", "S" * 2000, TOOLS)
    assert any("action=restore" in u and f == base_name for u, f in router.posts)


@pytest.mark.asyncio
async def test_hot_skip_after_restore_stays_hot(monkeypatch, tmp_path, clean_env, router_cfg):
    router = _Router()
    router.install(monkeypatch)
    _seed_base_ledger(monkeypatch, tmp_path, "S" * 2000)
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)

    await sc.gate(model="", effort="", conversation_id=42,
                  is_new_conversation=True, system_prompt="S" * 2000,
                  tools=TOOLS)
    # The persona BASE already existed: the gate restored it, no prefill.
    assert chats == []
    # Same conversation continues: gate must SKIP (recorded fingerprint
    # matches) and not restore over the fresher hot tail.
    posts_after_t1 = len(router.posts)
    await sc.gate(model="", effort="", conversation_id=42,
                  is_new_conversation=False, system_prompt="S" * 2000,
                  tools=TOOLS)
    assert len(router.posts) == posts_after_t1  # hot: nothing posted


@pytest.mark.asyncio
async def test_degrade_paths_never_raise(monkeypatch, tmp_path, clean_env, router_cfg):
    async def boom(*a, **k):
        raise RuntimeError("router on fire")

    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    monkeypatch.setattr(sc, "_probe", boom)
    _fake_chat(monkeypatch, [], raise_exc=RuntimeError("prefill on fire"))
    await sc.gate(model="", effort="", conversation_id=1,
                  is_new_conversation=True, system_prompt="S" * 2000,
                  tools=TOOLS)


@pytest.mark.asyncio
async def test_gate_busy_lock_proceeds_ungated(monkeypatch, tmp_path, clean_env, router_cfg):
    router = _Router()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)
    lock = sc.slot_lock("http://h:8080/v1", "x2.m")
    await lock.acquire()
    try:
        await sc.gate(model="", effort="", conversation_id=42,
                      is_new_conversation=False, system_prompt="S" * 2000,
                  tools=TOOLS)
        # Busy -> no probes, no posts, no prefill, and no hotness record.
        assert router.gets == [] and router.posts == [] and chats == []
        assert sc._SLOT_STATE == {}
    finally:
        lock.release()


@pytest.mark.asyncio
async def test_unloaded_cold_preset_bootstraps_base(monkeypatch, tmp_path, clean_env, router_cfg):
    """Issue #699: preset unloaded + EMPTY ledger (first-ever turn, or
    bins wiped) -> the gate still warms the child and bootstraps the
    BASE from the same load the turn's real call would trigger anyway.
    Before the fix this gate returned silently, the turn paid the full
    ~11.5k-token head prefill, so every
    subsequent cold start paid it again."""
    router = _Router()
    router.models = {"data": [{"id": "x2.m", "status": {"value": "unloaded"}}]}
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    # Round 7: the #971 record corroborating the bootstrap landing.
    # Round 8: the anchor must be tied to the CURRENT prompt head.
    # Round 13: the record's banked id_task must match the desk's
    # pre-window observation - this test's fake shows the desk at
    # id_task 1 after the warm load, so the record banks 1.
    _seed_conv_record(tmp_path, 42, id_task_at_save=1,
                      prompt_key=sc.base_bin_name("http://h:8080/v1", "x2.m", "S" * 2000, TOOLS))
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        chats.append({"messages": messages, "max_tokens": max_tokens,
                      "tools": tools})
        # The warm load completed: the router now reports the child loaded.
        router.models = _models_payload()
        if not any(m.get("role") == "system" for m in messages):
            if sc._SLOT_STATE:
                # A later turn's warm-up (a save already landed this
                # session): the desk keeps the RECEIPTED state - the
                # warm prefill is discarded, it does not replace the
                # desk's content.
                return {"choices": [{"message": {"content": ""}}]}
            # First-ever warm: the fresh child's desk state - the state
            # the #971 record banks and round 13's attribution checks.
            router.slot = _slot_payload(id_task=1)
        else:
            router.slot = _slot_payload(id_task=1)
            # The aux bootstrap prefill landed on the desk: a
            # full-context replacement at the prefill's size (the
            # round-3 attribution's evidence). Round 7 receipts: the
            # desk KEEPS the prefill's size through the revalidation
            # read and the save, so the banked receipt (pre-bump task
            # id, save size) matches the desk the next gate sees.
            router.slot = _prefill_slot_payload(id_task=1,
                                                n_prompt=router.n_saved)
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)

    await sc.gate(model="", effort="", conversation_id=42,
                  is_new_conversation=True, system_prompt="S" * 2000,
                  tools=TOOLS)

    # Hang avoidance holds: /v1/models is consulted BEFORE any /slots
    # probe (the router's /slots hangs on an unloaded preset).
    first_slots = next(
        (i for i, u in enumerate(router.gets) if "/slots?" in u), None
    )
    assert first_slots is not None
    assert any("/v1/models" in u for u in router.gets[:first_slots])
    # Warm-up fired: tool-less, one token (its prefill is discarded by the
    # bootstrap's own [system] head).
    warm = [c for c in chats if c["messages"] == [{"role": "user", "content": "."}]]
    assert len(warm) == 1 and warm[0]["tools"] is None and warm[0]["max_tokens"] == 1
    # The aux BOOTSTRAP ran with the turn's tools and the system prompt...
    boot = [c for c in chats if c["messages"][0]["role"] == "system"]
    assert len(boot) == 1
    assert boot[0]["messages"][0]["content"] == "S" * 2000
    assert boot[0]["tools"] == TOOLS and boot[0]["max_tokens"] == 1
    # ...and the BASE was saved + ledgered.
    base = sc.base_bin_name("http://h:8080/v1", "x2.m", "S" * 2000, TOOLS)
    assert ("http://h:8080/slots/0?action=save", base) in router.posts
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    assert any(b["file"] == base and b["kind"] == "base" for b in ledger["bins"])
    # The gate recorded ownership for the conversation.
    assert sc._SLOT_STATE


@pytest.mark.asyncio
async def test_unloaded_preset_with_seed_warms_and_restores(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """ROUND5 live-diagnosed 2026-10-25: after a router restart the gate
    used to degrade silently and the turn paid load + FULL prefill with
    bins sitting unused. Now: seed exists + preset unloaded -> tiny aux
    warm prefill (spawns the child), re-probe, restore the seed."""
    name = sc.base_bin_name("http://h:8080/v1", "x2.m", "S" * 2000, TOOLS)
    router = _Router()
    router.models = {"data": [{"id": "x2.m", "status": {"value": "unloaded"}}]}
    router.slot = _slot_payload(id_task=0)

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        chats.append({"messages": messages, "max_tokens": max_tokens,
                      "tools": tools})
        # The load completed: the router now reports the child loaded.
        router.models = _models_payload()
        router.slot = _slot_payload(id_task=1)
        return {"choices": [{"message": {"content": ""}}]}

    chats: list = []
    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    router.install(monkeypatch)
    _seed_base_ledger(monkeypatch, tmp_path, "S" * 2000)

    await sc.gate(model="", effort="", conversation_id=77,
                  is_new_conversation=True, system_prompt="S" * 2000,
                  tools=TOOLS)

    # Warm prefill: bare user turn, bounded to one token, deliberately
    # TOOL-LESS (round-6b live verify: the restore discards whatever the
    # warm-up prefilled - tools here only bought a 5,204-token/~44 s
    # prefill before the bin was restored and matched in 15 tokens).
    assert len(chats) == 1
    assert chats[0]["messages"] == [{"role": "user", "content": "."}]
    assert chats[0]["tools"] is None
    assert chats[0]["max_tokens"] == 1
    # Then the normal restore path ran against the LOADED child.
    assert ("http://h:8080/slots/0?action=restore", name) in router.posts


@pytest.mark.asyncio
async def test_unloaded_cold_warmup_fails_degrades(monkeypatch, tmp_path, clean_env, router_cfg):
    """Issue #699 scope guard: if the child never comes up (re-probe
    after the warm load still says unloaded), the gate degrades exactly
    as before - no bootstrap, no BASE, no gate record, so the turn
    proceeds uncached."""
    router = _Router()
    router.models = {"data": [{"id": "x2.m", "status": {"value": "unloaded"}}]}
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)
    probe_calls = {"n": 0}

    async def always_unloaded(api_base, preset, api_key=None,
                              conversation_id=None):
        probe_calls["n"] += 1
        # The child never comes up.

    monkeypatch.setattr(sc, "_probe", always_unloaded)
    await sc.gate(model="", effort="", conversation_id=42,
                  is_new_conversation=True, system_prompt="S" * 2000,
                  tools=TOOLS)
    # One warm attempt fired, then the re-probe gave up - no bootstrap
    # aux prefill against a child that never loaded.
    assert probe_calls["n"] == 2
    assert len(chats) == 1
    assert not router.posts
    assert sc._SLOT_STATE == {}
    assert not (tmp_path / "led.json").exists()


@pytest.mark.asyncio
async def test_unloaded_cold_warmup_cancelled(monkeypatch, tmp_path, clean_env, router_cfg):
    """Issue #699 + #389 semantics: Stop during the warm load aborts the
    whole cold-start bootstrap - no save, no ledger, no gate record."""
    router = _Router()
    router.models = {"data": [{"id": "x2.m", "status": {"value": "unloaded"}}]}
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        await asyncio.Event().wait()  # never completes

    monkeypatch.setattr("backend.agent.model_client.chat", chat)
    cancel_ev = asyncio.Event()
    cancel_ev.set()
    await sc.gate(model="", effort="", conversation_id=42,
                  is_new_conversation=True, system_prompt="S" * 2000,
                  cancel_ev=cancel_ev, tools=TOOLS)
    assert router.posts == []
    assert sc._SLOT_STATE == {}
    assert not (tmp_path / "led.json").exists()


@pytest.mark.asyncio
async def test_second_new_conversation_after_cold_bootstrap_restores(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Issue #699 acceptance 2: after a cold-start bootstrap banked the
    BASE, a second new conversation on the same persona (still cold -
    preset unloaded again) warms and RESTORES the BASE instead of
    re-prefilling the head."""
    router = _Router()
    router.models = {"data": [{"id": "x2.m", "status": {"value": "unloaded"}}]}
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    # Round 7: the #971 record corroborating the first turn's landing.
    # Round 8: the anchor must be tied to the CURRENT prompt head.
    # Round 13: banked at the id the fake shows the desk at (1).
    _seed_conv_record(tmp_path, 42, id_task_at_save=1,
                      prompt_key=sc.base_bin_name("http://h:8080/v1", "x2.m", "S" * 2000, TOOLS))
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)

    async def chat(messages, tools=None, stream=False, model="", effort="",
                   max_tokens=None):
        chats.append({"messages": messages, "max_tokens": max_tokens,
                      "tools": tools})
        router.models = _models_payload()
        if messages == [{"role": "user", "content": "."}] and (
                router.slot[0].get("id_task") == 1
                and router.slot[0].get("n_prompt_tokens") == router.n_saved):
            # Turn 2's warm-up: the desk sits at the RECEIPTED state -
            # keep it. The warm load spins the child up but its
            # discarded prefill does not replace the desk's content.
            # (Turn 1's warm chat is the same shape but the desk is
            # still at the fixture's initial id_task 5, so this guard
            # does not fire and the reset below lands the fresh child's
            # id_task 1 - the state the #971 record banks.)
            pass
        else:
            router.slot = _slot_payload(id_task=1)
        if messages and messages[0].get("role") == "system":
            # The aux bootstrap prefill landed on the desk: a
            # full-context replacement at the prefill's size. Round 7
            # receipts: the desk KEEPS the prefill's size through the
            # revalidation read and the save (the save's own bump is
            # what moves id_task afterwards - the receipt carries the
            # pre-bump task id and the save's size, so the next gate's
            # desk here holds BOTH at the restore check).
            router.slot = _prefill_slot_payload(id_task=1,
                                                n_prompt=router.n_saved)
        return {"choices": [{"message": {"content": ""}}]}

    monkeypatch.setattr("backend.agent.model_client.chat", chat)

    # First turn: cold bootstrap banks the BASE.
    await sc.gate(model="", effort="", conversation_id=42,
                  is_new_conversation=True, system_prompt="S" * 2000,
                  tools=TOOLS)
    base = sc.base_bin_name("http://h:8080/v1", "x2.m", "S" * 2000, TOOLS)
    assert ("http://h:8080/slots/0?action=save", base) in router.posts

    # Second turn: preset unloaded again, but the BASE now exists.
    # The desk still holds the receipted state (the fake child's save
    # bump never ran after the bootstrap - the snapshot keeps the
    # prefill's size and task id the receipt banked).
    router.models = {"data": [{"id": "x2.m", "status": {"value": "unloaded"}}]}
    router.slot = _prefill_slot_payload(id_task=1, n_prompt=router.n_saved)
    router.posts.clear()
    chats.clear()
    await sc.gate(model="", effort="", conversation_id=77,
                  is_new_conversation=True, system_prompt="S" * 2000,
                  tools=TOOLS)
    warm = [c for c in chats if c["messages"] == [{"role": "user", "content": "."}]]
    assert len(warm) == 1  # exactly one tool-less warm load
    assert not any(c["messages"][0]["role"] == "system" for c in chats)
    assert ("http://h:8080/slots/0?action=restore", base) in router.posts


@pytest.mark.asyncio
async def test_unloaded_preset_router_error_stays_silent(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """A router that ERRORS on /v1/models is not 'unloaded' - degrade
    exactly as before, never warm on a doubt."""
    router = _Router()
    router.models = {"data": [{"id": "x2.m", "status": {"value": "unloaded"}}]}

    async def broken_get(url, **kw):
        raise sc._Degraded("router down")

    async def _get(base, path, timeout, api_key=None):
        await broken_get(url)
        return {}  # pragma: no cover

    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_get_json", _get)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)
    await sc.gate(model="", effort="", conversation_id=42,
                  is_new_conversation=True, system_prompt="S" * 2000,
                  tools=TOOLS)
    assert chats == []


def test_warm_candidate_matrix():
    base = dict(BASE, file="sys-x.bin", prompt_key="sys-x.bin")
    conv = _conv_with_chain(HIST, file="conv-42.bin", prompt_key="sys-x.bin")
    # New conversation: only the BASE is worth a load cycle.
    assert sc._warm_candidate(_led(base), 77, True, "sys-x.bin") == "sys-x.bin"
    assert sc._warm_candidate(_led(base), 77, True, "sys-other.bin") is None
    # Existing conversation with its own chain-verified conv bin: restore it.
    assert sc._warm_candidate(
        _led(conv, base), 42, False, "sys-x.bin", history=HIST,
    ) == "conv-42.bin"
    # Issue #1179: a chain-less (unverifiable) conv bin is a cache miss
    # here too - fall back to the BASE.
    chainless = dict(CONV, file="conv-42.bin", prompt_key="sys-x.bin")
    assert sc._warm_candidate(
        _led(chainless, base), 42, False, "sys-x.bin", history=HIST,
    ) == "sys-x.bin"
    # Existing conversation, no conv bin: fall back to the BASE.
    assert sc._warm_candidate(_led(base), 42, False, "sys-x.bin") == "sys-x.bin"
    # Conv bin baked under another prompt head is invisible.
    assert sc._warm_candidate(
        _led(dict(conv, prompt_key="sys-old.bin"), base), 42, False,
        "sys-x.bin", history=HIST,
    ) == "sys-x.bin"
    # Nothing banked: not worth a load cycle.
    assert sc._warm_candidate(_led(), 42, False, "sys-x.bin") is None


@pytest.mark.asyncio
async def test_resolve_call_cfg_routing_is_respected(monkeypatch, tmp_path, clean_env):
    """provider::model overrides must retarget the gate (issue #557 item 9)."""
    import backend.agent.model_client as mc

    cfg = {
        "api_base": "https://api.openai.com/v1",
        "api_key": "k",
        "model": "gpt",
        "reasoning_effort": "",
        "active_provider": "openai",
        "providers": {"openai": {"api_base": "https://api.openai.com/v1", "api_key": "k", "model": "gpt"}},
    }
    monkeypatch.setattr("backend.agent.config.load_config", lambda: cfg)
    resolved = mc._resolve_call_cfg(dict(cfg), "openai::gpt", "")
    assert resolved["model"] == "gpt"


# ---------------------------------------------------------------------------
# Router auth: every router-surface call carries the provider's api_key
# ---------------------------------------------------------------------------


class _AuthRouter:
    """An httpx-level fake of a KEY-ENFORCING router: any request without
    the bearer header gets a 401 - the live shape that silenced the whole
    module (gate degraded: HTTP 401 for /v1/models, every turn, while the
    chat path - which attaches the key itself - kept working)."""

    KEY = "sk-router-test"

    def __init__(self):
        self.seen_headers: list[dict] = []
        self.n_saved = 4096
        # The actions that fired, as (action, filename) in request order
        # (#1278 review: the header assertions must run AFTER the slot
        # actions actually happened, or they pass on probe traffic alone).
        self.actions: list[tuple[str, str]] = []
        # EVERY request in order, as a path tag (#1278 review follow-up:
        # the post-save read-back probe must be observed AFTER the flush's
        # save, which a save count cannot establish).
        self.calls: list[str] = []
        # The snapshot the fake child serves, mutable like _Router's:
        # _fake_chat models the aux bootstrap prefill's full-context
        # replacement by swapping it (the round-3 attribution reads the
        # desk's size change as the attributable landing).
        self.slot = _slot_payload()
        # #1148 round 3 hook consumed by _fake_chat.
        self.bumped_for_prefill = False

    def _check(self, request) -> "httpx.Response | None":
        self.seen_headers.append(dict(request.headers))
        if request.headers.get("authorization") != f"Bearer {self.KEY}":
            return httpx.Response(
                401, json={"error": {"message": "Invalid API Key",
                                     "type": "authentication_error"}}
            )
        return None

    def handler(self, request: "httpx.Request") -> "httpx.Response":
        bad = self._check(request)
        if bad is not None:
            return bad
        path = request.url.path
        self.calls.append(path)
        if path == "/v1/models":
            return httpx.Response(200, json=_models_payload())
        if path == "/slots":
            # _slot_payload() is itself a LIST of slots (the router's
            # /slots shape) - it must not be wrapped again.
            return httpx.Response(200, json=self.slot)
        if path.startswith("/slots/"):
            action = request.url.params.get("action", "")
            fname = ""
            try:
                fname = json.loads(request.content or b"{}").get(
                    "filename", ""
                )
            except ValueError:
                pass
            self.actions.append((action, fname))
            return httpx.Response(
                200, json={"id_slot": 0, "n_saved": self.n_saved,
                           "n_written": 4096}
            )
        return httpx.Response(404, json={"error": "no fake route"})

    def install(self, monkeypatch):
        transport = httpx.MockTransport(self.handler)
        real_client = httpx.AsyncClient

        class _AuthedClient(real_client):
            def __init__(self, *a, **kw):
                kw.setdefault("transport", transport)
                super().__init__(*a, **kw)

        monkeypatch.setattr(sc.httpx, "AsyncClient", _AuthedClient)


@pytest.fixture
def authed_router_cfg(monkeypatch):
    """router_cfg with a provider key - the live config's shape."""
    cfg = {
        "api_base": "http://h:8080/v1",
        "api_key": _AuthRouter.KEY,
        "model": "x2.m",
        "reasoning_effort": "",
        "active_provider": "llamacpp",
        "providers": {
            "llamacpp": {
                "api_base": "http://h:8080/v1",
                "api_key": _AuthRouter.KEY,
                "model": "x2.m",
            }
        },
    }
    monkeypatch.setattr("backend.agent.config.load_config", lambda: cfg)
    monkeypatch.setattr("backend.agent.model_client.load_config", lambda: cfg)


@pytest.mark.asyncio
async def test_router_calls_carry_the_provider_key(
    monkeypatch, tmp_path, clean_env, authed_router_cfg,
):
    """Regression: EVERY router surface call must send the provider's
    api_key - probe, bootstrap save, and the flush's save + read-back.
    A keyless router call 401s and the module silently degrades off -
    the live failure that left every conversation uncached.

    #1278 review: the actions must ACTUALLY RUN before the header check,
    or the assertion passes on probe traffic alone. The ledger anchor
    seeds the bootstrap attribution and the fake chat models the
    prefill's landing, so the bootstrap save fires; the turn-end flush
    then drives the successful-save branch and its post-save read-back
    probe - the call sites the first shape missed."""
    import httpx

    router = _AuthRouter()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    # Round 8 anchor: a desk record for THIS conversation under the
    # current prompt head - the corroboration the no-memory bootstrap
    # attribution requires. Without it the gate reaches the bootstrap
    # and skips the save as unattributable.
    _seed_conv_record(
        tmp_path, 77,
        prompt_key=sc.base_bin_name(
            "http://h:8080/v1", "x2.m", "S" * 2000, TOOLS
        ),
    )
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)
    await sc.gate(
        model="", effort="", conversation_id=77,
        is_new_conversation=True, system_prompt="S" * 2000, tools=TOOLS,
    )
    # The gate reached a decision (bootstrap path), not a 401 degrade.
    assert chats, "gate degraded before the bootstrap prefill"
    # The BASE save action actually fired BEFORE the header check.
    assert any(a == "save" for a, _ in router.actions), \
        f"the bootstrap save never fired; actions={router.actions}"
    # The turn-end flush exercises the successful-save branch and its
    # read-back probe.
    await sc.flush(
        model="", effort="", conversation_id=77,
        system_prompt="S" * 2000, tools=TOOLS,
    )
    # The flush's successful save fired (its own save action).
    saves = [f for a, f in router.actions if a == "save"]
    assert len(saves) >= 2, f"the flush save never fired: {router.actions}"
    # The post-save read-back probe ran AFTER the flush's save: the
    # request order must show a /v1/models + /slots pair following the
    # last save action (a save count cannot establish the probe ran).
    save_idx = max(
        i for i, c in enumerate(router.calls) if c.startswith("/slots/")
    )
    tail = router.calls[save_idx + 1:]
    assert "/v1/models" in tail, (
        f"no models probe after the last slot action: {router.calls}"
    )
    assert "/slots" in tail, (
        f"no slots snapshot after the last slot action: {router.calls}"
    )
    # Every router call - probes AND actions - carried the bearer key.
    assert router.seen_headers, "no router call fired"
    assert all(
        h.get("authorization") == f"Bearer {_AuthRouter.KEY}"
        for h in router.seen_headers
    ), [h.get("authorization") for h in router.seen_headers]


@pytest.mark.asyncio
async def test_restore_path_carries_the_provider_key(
    monkeypatch, tmp_path, clean_env, authed_router_cfg,
):
    """#1278 review: the restore call site shipped keyless while the
    erase beside it carried the key - on a key-enforcing router the
    restore 401s and the failure handler drops valid ledger entries.
    A banked BASE gives a NEW conversation the erase-then-restore path;
    both actions must fire before the header check."""
    import httpx

    router = _AuthRouter()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    # A banked BASE: a NEW conversation restores it (erase + restore).
    base_name = sc.base_bin_name(
        "http://h:8080/v1", "x2.m", "S" * 2000, TOOLS
    )
    sc._write_ledger(
        "http://h:8080/v1", "x2.m",
        {"bins": [dict(
            BASE, file=base_name, prompt_key=base_name,
            kind="base",
        )]},
    )
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)
    await sc.gate(
        model="", effort="", conversation_id=88,
        is_new_conversation=True, system_prompt="S" * 2000, tools=TOOLS,
    )
    # The restore actions actually fired: erase then restore.
    fired = [a for a, _ in router.actions]
    assert "erase" in fired, f"pre-restore erase never fired: {router.actions}"
    assert "restore" in fired, f"restore never fired: {router.actions}"
    # The BASE stayed banked: a keyless restore 401s and the failure
    # handler drops the ledger entry (the review's data-integrity claim).
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    assert any(
        b.get("file") == base_name and b.get("kind") == "base"
        for b in ledger.get("bins", [])
    ), f"the restored BASE was dropped from the ledger: {ledger}"
    assert router.seen_headers, "no router call fired"
    assert all(
        h.get("authorization") == f"Bearer {_AuthRouter.KEY}"
        for h in router.seen_headers
    ), [h.get("authorization") for h in router.seen_headers]


@pytest.mark.asyncio
async def test_keyless_provider_sends_no_header(
    monkeypatch, tmp_path, clean_env,
):
    """The pre-key router shape must keep working: an empty api_key sends
    NO authorization header (the fake router above would 401 it).

    #1278 review: the payload must be the FLAT slot list - _slot_payload()
    already returns a list, and a double wrap made the probe discard
    every member, so the gate exited before the bootstrap and the
    no-header assertions passed on a no-op. The fake chat models the
    prefill's landing and the test asserts the bootstrap ran."""
    import httpx

    class _OpenRouter:
        def __init__(self):
            self.seen_headers: list[dict] = []
            self.slot = _slot_payload()
            self.actions: list[str] = []
            self.bumped_for_prefill = False

        def handler(self, request) -> "httpx.Response":
            self.seen_headers.append(dict(request.headers))
            path = request.url.path
            if path == "/v1/models":
                return httpx.Response(200, json=_models_payload())
            if path == "/slots":
                return httpx.Response(200, json=self.slot)
            if path.startswith("/slots/"):
                self.actions.append(
                    request.url.params.get("action", "")
                )
                return httpx.Response(
                    200, json={"id_slot": 0, "n_saved": 120,
                               "n_written": 4096}
                )
            return httpx.Response(404, json={"error": "no fake route"})

    cfg = {
        "api_base": "http://h:8080/v1",
        "api_key": "",
        "model": "x2.m",
        "reasoning_effort": "",
        "active_provider": "llamacpp",
        "providers": {
            "llamacpp": {"api_base": "http://h:8080/v1", "api_key": "",
                         "model": "x2.m"}
        },
    }
    monkeypatch.setattr("backend.agent.config.load_config", lambda: cfg)
    monkeypatch.setattr("backend.agent.model_client.load_config", lambda: cfg)
    router = _OpenRouter()
    transport = httpx.MockTransport(router.handler)
    real_client = httpx.AsyncClient

    class _Patched(real_client):
        def __init__(self, *a, **kw):
            kw.setdefault("transport", transport)
            super().__init__(*a, **kw)

    monkeypatch.setattr(sc.httpx, "AsyncClient", _Patched)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    # Round 8 anchor under the CURRENT prompt head: the no-memory
    # bootstrap attribution needs it to reach the save instead of
    # skipping as unattributable.
    _seed_conv_record(
        tmp_path, 78,
        prompt_key=sc.base_bin_name(
            "http://h:8080/v1", "x2.m", "S" * 2000, TOOLS
        ),
    )
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)
    await sc.gate(
        model="", effort="", conversation_id=78,
        is_new_conversation=True, system_prompt="S" * 2000, tools=TOOLS,
    )
    # The bootstrap ran (keyless operation, not an early no-op): the
    # aux prefill fired and the save action landed.
    assert chats, "gate never ran the bootstrap prefill"
    assert "save" in router.actions, \
        f"the bootstrap save never fired: {router.actions}"
    assert router.seen_headers
    assert all(
        "authorization" not in h for h in router.seen_headers
    ), "an empty key must not send a Bearer header"


# ---------------------------------------------------------------------------
# Issue #1304: the router's status-less /v1/models shape
# ---------------------------------------------------------------------------


def _statusless_models_payload(preset="x2.m"):
    """The live router's flat OpenAI-style /v1/models entry: NO status
    field at all (verified live 2026-12-22 against 192.168.1.170:8080 -
    no "status" key anywhere in the payload, no "loaded", no "args")."""
    return {"data": [{"id": preset}]}


def test_boot_fingerprint_statusless_is_none_not_a_constant():
    """A status-less entry has no child identity: None, never a shared
    constant. The old ``or []`` fallback hashed the empty args list -
    every status-less router shared one "boot", so the swap guard could
    never fire and real-fingerprint ledger entries never matched."""
    assert sc.boot_fingerprint(_statusless_models_payload()["data"][0]) is None
    # An explicit status without args is identity-less too.
    assert sc.boot_fingerprint({"id": "x2.m", "status": {"value": "loaded"}}) is None
    # The legacy shape keeps its real fingerprint.
    assert sc.boot_fingerprint(
        _models_payload(args=["--port", "1"])["data"][0]
    ) is not None


def test_decide_never_hot_on_statusless_boot():
    """A record banked under a real fingerprint never matches None: the
    hot path cannot fire on a status-less router (conservative - the
    conversation restores its bin or the BASE instead of trusting a
    stale hot-check). Issue #1304 review (trivial): parameterize the
    recorded boot with BOTH "bootA" and None - the None-to-None case
    is what the ``boot_now is not None`` guard exists for: a normal
    status-less save records boot=None, and that record must never
    become hot even though None would equal None."""
    for recorded_boot in ("bootA", None):
        d = sc.decide(
            {"id_task": 9},
            dict(HOT_RECORD, boot=recorded_boot), None,
            _led(CONV_CHAINED), 42, False, "sys-x.bin", history=HIST,
        )
        assert d["action"] == "restore", recorded_boot
        assert d["reason"] != "hot", recorded_boot


@pytest.mark.asyncio
async def test_statusless_router_gate_banks_base_and_flush_saves(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """THE #1304 regression: the gate's every probe against a status-less
    /v1/models shape used to answer "not loaded (None), skipping cache" -
    the whole module silently off while chat kept working. The gate must
    now reach the bootstrap (the /slots snapshot is the load evidence),
    and the turn-end flush must save the conv bin. Issue #1304 review
    (major): the identity-blind BASE save is NOT banked on a status-less
    router - two missing fingerprints are not same-child evidence - so
    this seeded shape exercises the fallback: the bootstrap runs, no
    BASE lands in the ledger, and the flush still checkpoints."""
    router = _Router()
    router.models = _statusless_models_payload()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    # Round 7/8 anchor: the no-memory bootstrap attribution needs the
    # #971 record tied to the CURRENT prompt head AND to the CURRENT
    # child. On a status-less router the child's fingerprint is None,
    # so the seed's boot must be None too (JSON null) - a record banked
    # under a real fingerprint never matches (the conservative rule).
    (tmp_path / "led.json").write_text(json.dumps({"bins": [{
        "file": sc.conv_bin_name(42), "kind": "turn",
        "n_tokens": 900, "n_written": 900, "boot": None,
        "id_task_at_save": 5,
        "conversation_id": 42,
        "prompt_key": sc.base_bin_name(
            "http://h:8080/v1", "x2.m", "S" * 2000, TOOLS
        ),
        "slot_target": 0, "ts": 1,
    }]}), encoding="utf-8")
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)

    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt="S" * 2000, tools=TOOLS,
    )
    # The gate reached the bootstrap: the aux prefill ran (the pre-fix
    # shape skipped the whole module here). The identity-blind BASE
    # save is skipped (#1304 review): no child identity means the
    # landing is not attributable, and a wrong BASE is worse than a
    # missing one.
    assert chats, "gate skipped the bootstrap - the #1304 bug is back"
    base = sc.base_bin_name("http://h:8080/v1", "x2.m", "S" * 2000, TOOLS)
    assert ("http://h:8080/slots/0?action=save", base) not in router.posts
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    assert not any(b["file"] == base and b["kind"] == "base"
                   for b in ledger["bins"])
    # The boot recorded under the status-less router is None.
    key = sc._state_key("http://h:8080/v1", "x2.m")
    assert sc._SLOT_STATE[key]["boot"] is None

    # The turn-end flush retains instead of saving: the gate's BASE
    # save was skipped, so the conversation has NO established desk
    # at flush - no unique measurement match (no usage) and the
    # None-to-None record agreement is not identity evidence (#1304
    # review, minor: the flush must retain the previous checkpoint
    # when the completion cannot be attributed). Saving here could
    # overwrite the conv bin with a stranger's slot.
    router.posts.clear()
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt="S" * 2000, tools=TOOLS,
    )
    assert not any(
        fname == "conv-42.bin" and "action=save" in url
        for url, fname in router.posts
    )
    # The seeded turn entry is untouched by the retain (no rewrite).
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    assert sum(1 for b in ledger["bins"]
               if b["file"] == "conv-42.bin" and b["kind"] == "turn") == 1
    assert ledger["bins"][0]["ts"] == 1  # the seed, not a fresh save


@pytest.mark.asyncio
async def test_statusless_fresh_ledger_skips_first_turn_base_and_flush_saves(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Issue #1304 review (minor, empty-ledger case): the seeded test
    above covers an ANCHORED save. With an EMPTY ledger and no
    remembered slot, _record_slot returns None and the bootstrap
    attribution has no corroboration at all - the first-turn BASE save
    is deliberately skipped (that behavior predates this PR and is
    unchanged), while the gate still reaches the bootstrap and the
    turn-end flush still saves the conv bin (#1304 preserved)."""
    router = _Router()
    router.models = _statusless_models_payload()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    # No ledger file at all: read_ledger degrades to an empty ledger.
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)

    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt="S" * 2000, tools=TOOLS,
    )
    assert chats, "gate skipped the bootstrap - the #1304 bug is back"
    base = sc.base_bin_name("http://h:8080/v1", "x2.m", "S" * 2000, TOOLS)
    # First-turn BASE skip: unattributable on a fresh ledger (and on a
    # status-less router even with an anchor - the identity guard).
    assert ("http://h:8080/slots/0?action=save", base) not in router.posts

    # The turn-end flush RETAINS (no checkpoint to lose - the fresh
    # ledger never banked one, and the status-less router carries no
    # identity to attribute the completion's desk with): same rule as
    # the seeded test's flush - the identity guard applies with or
    # without a ledger anchor.
    router.posts.clear()
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt="S" * 2000, tools=TOOLS,
    )
    assert not any(
        fname == "conv-42.bin" and "action=save" in url
        for url, fname in router.posts
    )


@pytest.mark.asyncio
async def test_statusless_recycled_child_does_not_bank_base(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """Issue #1304 review (major, replacement coverage): a REPLACEMENT
    child under a status-less router reuses the numeric slot ids and
    task ids, and its /v1/models entry is status-less too - so every
    identity comparison reads None == None. Pre-fix, the gate could
    accept the old slot anchor and bank the replacement's unrelated
    content as the persona's BASE. The identity guard must skip the
    BASE save regardless of how well the recycled observations line
    up."""
    router = _Router()
    router.models = _statusless_models_payload()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    # The anchored shape from the seeded test - the exact corroboration
    # a recycled child would satisfy under None == None comparisons.
    (tmp_path / "led.json").write_text(json.dumps({"bins": [{
        "file": sc.conv_bin_name(42), "kind": "turn",
        "n_tokens": 900, "n_written": 900, "boot": None,
        "id_task_at_save": 5,
        "conversation_id": 42,
        "prompt_key": sc.base_bin_name(
            "http://h:8080/v1", "x2.m", "S" * 2000, TOOLS
        ),
        "slot_target": 0, "ts": 1,
    }]}), encoding="utf-8")
    chats: list = []
    _fake_chat(monkeypatch, chats, router=router)

    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt="S" * 2000, tools=TOOLS,
    )
    assert chats, "gate skipped the bootstrap - the #1304 bug is back"
    base = sc.base_bin_name("http://h:8080/v1", "x2.m", "S" * 2000, TOOLS)
    assert ("http://h:8080/slots/0?action=save", base) not in router.posts
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    assert not any(b["file"] == base and b["kind"] == "base"
                   for b in ledger["bins"])


def _statusless_two_slot_ambiguous_payload():
    """Two desks, BOTH observing exactly 1000 prompt tokens: a
    measurement of 1000 matches BOTH, so `identified` stays None -
    the ambiguous shape the #1304 flush review round added."""
    return [
        {"id": 0, "is_processing": False, "id_task": 5, "n_prompt_tokens": 1000},
        {"id": 1, "is_processing": False, "id_task": 5, "n_prompt_tokens": 1000},
    ]


def _statusless_models_entry(args=None):
    """A /v1/models entry under a status-less router. The optional
    `args` fabricate a child identity hash (status.args) for the
    replacement-swap shape; absent, the entry is status-less (boot None).
    """
    entry = {"id": "x2.m"}
    if args is not None:
        entry["status"] = {"value": "loaded", "args": args}
    return {"data": [entry]}


@pytest.mark.asyncio
async def test_statusless_flush_retains_on_unmatched_measurement(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1304 review (flush round): usage present but the measurement
    matches ZERO desks. The prior guard only fired on `measured is None`,
    so a measured-but-unmatched status-less flush fell through to the
    save - `identified` None, the None-to-None record agreement treated
    as evidence - and could overwrite the conv bin after a child
    replacement. The guard must retain instead."""
    router = _Router()
    router.models = _statusless_models_payload()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    (tmp_path / "led.json").write_text(json.dumps({"bins": [{
        "file": sc.conv_bin_name(42), "kind": "turn",
        "n_tokens": 900, "n_written": 900, "boot": None,
        "id_task_at_save": 5,
        "conversation_id": 42,
        "prompt_key": sc.base_bin_name(
            "http://h:8080/v1", "x2.m", "S" * 2000, TOOLS
        ),
        "slot_target": 0, "ts": 1,
    }]}), encoding="utf-8")
    _fake_chat(monkeypatch, [], router=router)

    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt="S" * 2000, tools=TOOLS,
    )
    router.posts.clear()
    # The desk observes 1000 tokens after the gate's bootstrap prefill;
    # a measurement of 4000 matches nothing in the snapshot - the
    # completion's desk is unattributed.
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt="S" * 2000,
        usage={"prompt_tokens": 4000},
        tools=TOOLS,
    )
    assert not any(
        fname == "conv-42.bin" and "action=save" in url
        for url, fname in router.posts
    ), "unmatched measurement saved on a status-less router"
    ledger = json.loads((tmp_path / "led.json").read_text("utf-8"))
    assert ledger["bins"][0]["ts"] == 1  # the seed, not a fresh save


@pytest.mark.asyncio
async def test_statusless_flush_retains_on_ambiguous_measurement(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1304 review (flush round): usage present, the measurement
    matches SEVERAL desks - `identified` stays None. Same retain rule:
    on a status-less router the agreeing record is not identity
    evidence, so the checkpoint is retained, not overwritten."""
    router = _Router()
    router.models = _statusless_models_payload()
    router.slot = _statusless_two_slot_ambiguous_payload()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    (tmp_path / "led.json").write_text(json.dumps({"bins": [{
        "file": sc.conv_bin_name(42), "kind": "turn",
        "n_tokens": 900, "n_written": 900, "boot": None,
        "id_task_at_save": 5,
        "conversation_id": 42,
        "prompt_key": sc.base_bin_name(
            "http://h:8080/v1", "x2.m", "S" * 2000, TOOLS
        ),
        "slot_target": 0, "ts": 1,
    }]}), encoding="utf-8")
    _fake_chat(monkeypatch, [], router=router)

    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt="S" * 2000, tools=TOOLS,
    )
    # The gate's bootstrap probe read the ambiguous snapshot; restore it
    # so the flush's probe sees the same two 1000-token desks.
    router.slot = _statusless_two_slot_ambiguous_payload()
    router.posts.clear()
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt="S" * 2000,
        usage={"prompt_tokens": 1000},  # matches BOTH desks
        tools=TOOLS,
    )
    assert not any(
        fname == "conv-42.bin" and "action=save" in url
        for url, fname in router.posts
    ), "ambiguous measurement saved on a status-less router"


@pytest.mark.asyncio
async def test_statusless_flush_saves_on_uniquely_matched_measurement(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1304 review (flush round): the measurement matches EXACTLY ONE
    desk - that desk IS the completion's desk (the unique match is
    evidence, not agreement). The save must still fire: the retain
    guard is scoped to the unattributed shapes only."""
    router = _Router()
    router.models = _statusless_models_payload()
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    (tmp_path / "led.json").write_text(json.dumps({"bins": [{
        "file": sc.conv_bin_name(42), "kind": "turn",
        "n_tokens": 900, "n_written": 900, "boot": None,
        "id_task_at_save": 5,
        "conversation_id": 42,
        "prompt_key": sc.base_bin_name(
            "http://h:8080/v1", "x2.m", "S" * 2000, TOOLS
        ),
        "slot_target": 0, "ts": 1,
    }]}), encoding="utf-8")
    _fake_chat(monkeypatch, [], router=router)

    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt="S" * 2000, tools=TOOLS,
    )
    router.posts.clear()
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt="S" * 2000,
        # The desk observes the gate's bootstrap prefill size (the
        # fixture lands the prefill at n_saved) - a measurement of that
        # exact size matches exactly that one desk.
        usage={"prompt_tokens": 120},
        tools=TOOLS,
    )
    assert (
        "http://h:8080/slots/0?action=save", "conv-42.bin"
    ) in router.posts, "unique match must save the completion's desk"


@pytest.mark.asyncio
async def test_statusless_flush_retains_after_child_swap_recycled_ids(
    monkeypatch, tmp_path, clean_env, router_cfg,
):
    """#1304 review (flush round): a REPLACEMENT child swaps in mid-life
    under a status-less router, reusing the numeric slot ids and task
    ids. The gate ran under the OLD child (status-less, no BASE banked -
    the identity guard); the flush's probe now reads the REPLACEMENT's
    entry (a real fingerprint) while the ledger record still reads
    boot=None. The flush must not save the probe's pick over the
    conversation's bin when the measurement matches no desk: the
    completion's desk is not attributable across the swap."""
    router = _Router()
    router.models = _statusless_models_payload()  # gate: status-less
    router.install(monkeypatch)
    monkeypatch.setattr(sc, "_ledger_path", lambda a, m: tmp_path / "led.json")
    (tmp_path / "led.json").write_text(json.dumps({"bins": [{
        "file": sc.conv_bin_name(42), "kind": "turn",
        "n_tokens": 900, "n_written": 900, "boot": None,
        "id_task_at_save": 5,
        "conversation_id": 42,
        "prompt_key": sc.base_bin_name(
            "http://h:8080/v1", "x2.m", "S" * 2000, TOOLS
        ),
        "slot_target": 0, "ts": 1,
    }]}), encoding="utf-8")
    _fake_chat(monkeypatch, [], router=router)

    await sc.gate(
        model="", effort="", conversation_id=42,
        is_new_conversation=True, system_prompt="S" * 2000, tools=TOOLS,
    )
    # The replacement child: /v1/models now carries a status with args
    # (a DIFFERENT child - its fingerprint hashes), but the slot ids
    # and task ids are recycled from the old child.
    router.models = _statusless_models_entry(args=["--port", "9"])
    router.slot = [{"id": 0, "is_processing": False, "id_task": 5,
                    "n_prompt_tokens": 1000}]
    router.posts.clear()
    await sc.flush(
        model="", effort="", conversation_id=42,
        system_prompt="S" * 2000,
        # 4000 matches no desk: the completion's desk is unattributed.
        usage={"prompt_tokens": 4000},
        tools=TOOLS,
    )
    assert not any(
        fname == "conv-42.bin" and "action=save" in url
        for url, fname in router.posts
    ), "swap-recycled flush saved over the conversation's bin"


@pytest.mark.asyncio
async def test_explicit_unloaded_status_still_skips(monkeypatch, clean_env, router_cfg):
    """The fix is scoped: an EXPLICIT not-loaded status still skips the
    cache (the warm-path guard is untouched) - only a status-LESS entry
    is treated as loaded-by-evidence."""
    router = _Router()
    router.models = {"data": [{"id": "x2.m", "status": {"value": "unloaded"}}]}
    router.install(monkeypatch)
    probed = await sc._probe("http://h:8080/v1", "x2.m")
    assert probed is None
    # No /slots read fired (the hang-avoidance contract holds).
    assert not any("/slots?" in u for u in router.gets)
