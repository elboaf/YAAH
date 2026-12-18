"""#1226 loop guard phase 2: enforcement ladder tests.

Tier 1 (force-narrate) ships default-on; tiers 2 (deny) and 3 (stop)
exist only under loop_guard.level="full". The end-to-end tests drive
real run_agent turns and assert the exact execution/history/meter
effects of each tier.
"""
import json

import pytest

from backend.agent import loop_guard
from backend.agent.loop_guard import (
    LoopGuardState,
    resolve_loop_guard_config,
)


def bash(sig):
    return {
        "id": f"call_{sig}",
        "type": "function",
        "function": {"name": "bash", "arguments": json.dumps({"command": sig})},
    }


def edit(sig="f.txt"):
    return {
        "id": f"call_edit_{sig}",
        "type": "function",
        "function": {"name": "edit_file", "arguments": json.dumps({"path": sig})},
    }


def mk(**over):
    cfg = {"loop_guard": dict(over)}
    return LoopGuardState(resolve_loop_guard_config("", cfg=cfg))


class FakeStream:
    def __init__(self, events):
        self._events = list(events)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._events:
            raise StopAsyncIteration
        return self._events.pop(0)


async def run_guarded_turn(monkeypatch, tmp_path, scripts, *, title="guard turn"):
    """Drive one real run_agent turn over scripted model responses.

    Returns (conversation_id, calls, events); calls[i] is a snapshot of
    the messages list the i-th model call saw - the assertion surface
    for what the model actually received."""
    from backend.agent import loop
    from backend.db.database import create_conversation

    async def no_title(*_args):
        return None

    monkeypatch.setattr(loop, "_generate_conversation_title", no_title)
    cid = await create_conversation(title)
    calls: list[list[dict]] = []

    async def fake_chat(messages, tools=None, stream=True):
        calls.append([dict(m) for m in messages])
        events = scripts.pop(0) if scripts else [{"type": "finish"}]
        return FakeStream(events)

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)
    events = []
    async for e in loop.run_agent(cid, "go", str(tmp_path)):
        events.append(json.loads(e))
    return cid, calls, events


def silent_probe_scripts(n):
    """n silent identical-probe steps (the audit's loop shape)."""
    return [
        [{"type": "tool_calls", "tool_calls": [{
            "id": f"call_p{i}", "type": "function",
            "function": {"name": "bash",
                         "arguments": json.dumps({"command": "echo probe"})},
        }]}]
        for i in range(n)
    ]


def force_level(monkeypatch, level):
    """Pin loop_guard.level for one test (bypasses config plumbing)."""
    from backend.agent import loop as loop_mod

    real = loop_guard.resolve_loop_guard_config

    def pinned(model="", cfg=None):
        merged = real(model, cfg)
        merged["level"] = level
        return merged

    monkeypatch.setattr(
        loop_mod._loop_guard, "resolve_loop_guard_config", pinned
    )


def meter_delta(before, after):
    """Nested diff of two meter snapshots - the meter is SESSION-
    cumulative (one DB file per pytest run), so every meter assertion
    must be a delta, never a total."""
    out: dict = {}
    for model, slot in after.items():
        b = (before or {}).get(model, {})
        for key in ("events", "actions"):
            as_ = slot.get(key, {})
            bs = b.get(key, {})
            for k, v in as_.items():
                d = v - bs.get(k, 0)
                if d:
                    out[f"{key}.{k}"] = d
        for key in ("turns", "silent_steps_total"):
            d = slot.get(key, 0) - b.get(key, 0)
            if d:
                out[key] = d
    return out


def probe_exec_counter(monkeypatch):
    """Swap execute_tool for a counting stub; returns the call list."""
    from backend.agent import loop as loop_mod

    exec_calls: list[str] = []

    async def fake_execute(name, args, ws, **kw):
        exec_calls.append(name)
        return {"output": "probe", "exit_code": 0}

    monkeypatch.setattr(loop_mod, "execute_tool", fake_execute)
    return exec_calls


# ------------------------------------------------------------- config


def test_config_phase2_levels_and_clamps():
    base = resolve_loop_guard_config("")
    assert base["level"] == "narrate"  # safe default
    assert base["deny_after"] == 3 and base["stop_after"] == 8

    bogus = resolve_loop_guard_config(
        "",
        cfg={"loop_guard": {"level": "aggressively", "deny_after": 0,
                            "stop_after": -5}},
    )
    assert bogus["level"] == "narrate"  # invalid level falls back
    assert bogus["deny_after"] == 1 and bogus["stop_after"] == 1

    full = resolve_loop_guard_config("", cfg={"loop_guard": {"level": "full"}})
    assert full["level"] == "full"


# ------------------------------------------------------- state machine


def test_pending_action_narrate_level_caps_at_one_nudge():
    g = mk()  # default level: narrate
    for _ in range(3):
        g.observe_step([bash("probe")], "")
    a1 = g.pending_action()
    assert a1 is not None and a1["action"] == "narrate"
    g.note_nudged()
    for _ in range(3):
        g.observe_step([bash("probe")], "")
    # narrate level has no deny/stop - and the nudge is once per run
    assert g.pending_action() is None


def test_pending_action_full_ladder_order():
    g = mk(level="full")
    g.observe_step([bash("probe")], "")
    g.observe_step([bash("probe")], "")
    assert g.pending_action() is None  # streak 1: below narrate_after
    g.observe_step([bash("probe")], "")
    assert g.pending_action()["action"] == "narrate"  # streak 2
    g.note_nudged()
    g.observe_step([bash("probe")], "")
    assert g.pending_action()["action"] == "deny"  # streak 3 = deny_after
    for _ in range(5):
        g.observe_step([bash("probe")], "")
    assert g.pending_action()["action"] == "stop"  # streak 8, still silent
    g.note_stopped()
    assert g.pending_action() is None  # stopped: terminal


def test_pending_action_never_touches_repairs_or_mutations():
    # WITHIN the allowance: the #985-instructed identical retries
    # after an errored result never produce an action, even at full.
    # F16 (#1227): results are fed under the call's own signature.
    _psig = ("bash", loop_guard._canonical_args('{"command": "probe"}'))
    g = mk(level="full")
    g.observe_step([bash("probe")], "")
    g.record_result({"error": "boom"}, sig=_psig)
    g.observe_step([bash("probe")], "")   # repair 1
    g.record_result({"error": "boom"}, sig=_psig)
    g.observe_step([bash("probe")], "")   # repair 2
    g.record_result({"error": "boom"}, sig=_psig)
    assert g.pending_action() is None
    # BEYOND the allowance the identical repeats count (an endless
    # identical error-retry run IS the audited pathology) and the
    # ladder arms: 3 counted repeats reach deny_after
    g.observe_step([bash("probe")], "")
    g.record_result({"error": "boom"}, sig=_psig)
    g.observe_step([bash("probe")], "")
    g.record_result({"error": "boom"}, sig=_psig)
    g.observe_step([bash("probe")], "")
    g.record_result({"error": "boom"}, sig=_psig)
    act = g.pending_action()
    # The ladder arms, but NARRATION GOES FIRST (#1227): even though
    # the counted repeats are past deny_after, deny/stop only arm
    # after a nudge has fired for this run.
    assert act is not None and act["action"] == "narrate"
    g.note_nudged()
    # the nudge resets the silent counter by design: the ladder
    # re-arms from the repeats that follow it
    for _ in range(3):
        g.observe_step([bash("probe")], "")
        g.record_result({"error": "boom"})
    act = g.pending_action()
    assert act is not None and act["action"] == "deny"

    # a mutating call in the loop resets everything
    g2 = mk(level="full")
    for _ in range(3):
        g2.observe_step([bash("probe")], "")
    g2.observe_step([edit()], "")
    assert g2.pending_action() is None


def test_pending_action_period2_nudges_once_and_denies_full():
    # a period-2 loop: two DIFFERENT non-mutating calls ping-ponging
    # (A,B,A,B). The identical tier never sees it (its calls differ),
    # so period2_after is the floor for that shape - the fix for the
    # audited 926-call silent A,B,A,B loop that fired zero enforcement
    # at the default level.
    A = bash("sed -n 11050,11050p && grep const gateReadStartedAt")
    B = bash("sed -n 11050,11106p | grep gateReadStartedAt")

    # narrate level: ONE nudge at the crossing, then a one-shot.
    g = mk()  # default level, period2_after=4
    for i in range(6):
        g.observe_step([A if i % 2 == 0 else B], "")
    act = g.pending_action()
    assert act is not None and act["action"] == "narrate"
    assert act["verdict"]["shape"] == "period2"
    g.note_nudged("period2")
    # the nudge is a one-shot per run: _alt keeps growing but the next
    # crossing does NOT re-fire narrate at narrate level.
    for i in range(6, 12):
        g.observe_step([A if i % 2 == 0 else B], "")
    assert g.pending_action() is None

    # full level: a second crossing after the nudge denies the recurring
    # call - the model ignored the nudge and kept alternating.
    g2 = mk(level="full")
    for i in range(6):
        g2.observe_step([A if i % 2 == 0 else B], "")
    assert g2.pending_action()["action"] == "narrate"
    g2.note_nudged("period2")
    for i in range(6, 12):
        g2.observe_step([A if i % 2 == 0 else B], "")
    act = g2.pending_action()
    assert act is not None and act["action"] == "deny"
    assert act["verdict"]["shape"] == "period2"


def test_pending_action_identical_repeat_ends_the_period2_run():
    # #1245 round 1 (CodeRabbit major): after a nudged period-2 run, a
    # tool error arms the repair allowance and the model issues the
    # #985-instructed identical retry. The identical repeat ends the
    # alternation, so the period-2 state must be cleared - otherwise
    # pending_action takes the period-2 branch (deny) BEFORE the
    # identical ladder's repair exemption, denying the instructed
    # retry and keeping the stop tier unreachable forever.
    A = bash("sed -n 11050,11050p && grep const")
    B = bash("sed -n 11050,11106p | grep gate")
    sigB = None
    g = mk(level="full")
    for i in range(6):
        g.observe_step([A if i % 2 == 0 else B], "")
    act = g.pending_action()
    assert act is not None and act["action"] == "narrate"
    g.note_nudged("period2")
    assert g._alt >= int(g.cfg["deny_after"])

    # B errored -> the repair allowance is armed for B.
    sigB = g.call_sig("bash", {"command": "sed -n 11050,11106p | grep gate"})
    g.record_result({"error": "exit 1"}, sig=sigB)

    # The instructed identical retry: the identical branch clears the
    # period-2 state, the repair exemption holds, the call executes.
    g.observe_step([B], "")
    assert g._alt == 0 and g._period2_sig is None
    assert g.pending_action() is None  # never denied - repair runs

    # And the identical ladder now owns the shape: it narrates once
    # (the period-2 nudge does NOT consume it) and denies/stop from
    # its own streak.
    g2 = mk(level="full")
    for i in range(6):
        g2.observe_step([A if i % 2 == 0 else B], "")
    g2.pending_action() and g2.note_nudged("period2")
    sig = bash("sed -n 11050,11106p | grep gate")
    for _ in range(3):
        g2.observe_step([sig], "")
    act = g2.pending_action()
    assert act is not None and act["action"] == "narrate"
    g2.note_nudged("identical")
    for _ in range(2):
        g2.observe_step([sig], "")
    act = g2.pending_action()
    assert act is not None and act["action"] == "deny"
    for _ in range(4):
        g2.observe_step([sig], "")
    act = g2.pending_action()
    assert act is not None and act["action"] == "stop"


def test_deny_message_matches_the_period2_state():
    # #1245 round 1 (CodeRabbit minor): a period-2 denial fires on an
    # ALTERNATION whose results may change - the message must not
    # claim "unchanged result".
    g = mk()
    msg = g.deny_message({"shape": "period2", "streak": 6})
    assert "alternating" in msg and "unchanged result" not in msg
    msg = g.deny_message({"shape": "identical", "streak": 3})
    assert "unchanged result" in msg and "alternating" not in msg


def _silent_alternation(g, x, y, n=6, *, deny_ok=False):
    """Feed n silent alternating x,y steps, answering each action the
    way the real loop does (nudge -> note_nudged, deny -> note_denied).
    Returns the number of nudges the run earned; asserts NO deny fired
    unless deny_ok."""
    nudges = 0
    for i in range(n):
        g.observe_step([x if i % 2 == 0 else y], "")
        act = g.pending_action()
        if act is None:
            continue
        assert act["action"] in ("narrate", "deny"), act["action"]
        if act["action"] == "narrate":
            assert act["verdict"]["shape"] == "period2", act["verdict"]
            nudges += 1
            g.note_nudged("period2")
        else:
            assert deny_ok, "deny before the run's own nudge"
            g.note_denied()
    return nudges


def test_period2_nudge_is_per_run_not_per_turn():
    # #1245 re-review (CodeRabbit minor): narration ends the period-2
    # run, so a NEW silent alternation must earn its OWN nudge before
    # any denial authorizes - the old shape let an earlier run's nudge
    # deny an unnudged run at its first crossing.
    A = bash("sed -n 11050,11050p && grep const")
    B = bash("sed -n 11050,11106p | grep gate")
    C = bash("cat other.txt")
    D = bash("grep -n todo TODO")
    g = mk(level="full")
    for i in range(6):
        g.observe_step([A if i % 2 == 0 else B], "")
    g.note_nudged("period2")
    # The model narrates: classification AND the run's nudge reset.
    g.observe_step([], "let me try a different approach")
    assert g._period2_nudged is False
    # A new silent C,D alternation: the FIRST crossing is a nudge,
    # never a deny.
    saw_nudge = False
    for i in range(6):
        g.observe_step([C if i % 2 == 0 else D], "")
        act = g.pending_action()
        if act is not None:
            assert act["action"] == "narrate"
            assert act["verdict"]["shape"] == "period2"
            saw_nudge = True
            g.note_nudged("period2")
    assert saw_nudge
    # #1245 round 2: the reset is the per-run ONE-SHOT, not a permanent
    # exemption - a THIRD run keeps alternating and earns its SECOND
    # nudge of the turn.
    g.observe_step([], "trying yet another angle")
    assert _silent_alternation(g, C, D) == 1


def test_period2_nudge_does_not_consume_the_identical_nudge():
    # #1245 round 1 (CodeRabbit minor): the identical tier's narrate
    # chance is its own one-shot - a period-2 nudge must not eat it
    # (note_nudged's docstring: once per turn PER IDENTICAL RUN).
    A = bash("sed -n 11050,11050p && grep const")
    B = bash("sed -n 11050,11106p | grep gate")
    g = mk(level="full")
    for i in range(6):
        g.observe_step([A if i % 2 == 0 else B], "")
    g.note_nudged("period2")
    # an identical run now crosses its narrate threshold: it must
    # still get ITS nudge despite the period-2 one having fired.
    sig = B
    for _ in range(3):
        g.observe_step([sig], "")
    act = g.pending_action()
    assert act is not None and act["action"] == "narrate"
    # the identical ladder's verdict carries no shape key - anything
    # but "period2" means the identical tier fired.
    assert act["verdict"].get("shape") != "period2"


def test_period2_nudge_resets_after_an_exempt_call():
    # #1245 round 2: an exempt call (a question to the human) ends the
    # period-2 run - a fresh silent alternation must narrate at its
    # first crossing at level=full, never deny on a stale one-shot.
    A = bash("sed -n 11050,11050p && grep const")
    B = bash("sed -n 11050,11106p | grep gate")
    C = bash("cat other.txt")
    D = bash("grep -n todo TODO")
    ask = {
        "id": "call_ask", "type": "function",
        "function": {"name": "ask_user", "arguments": json.dumps({"q": "which file?"})},
    }
    g = mk(level="full")
    assert _silent_alternation(g, A, B) == 1
    g.observe_step([ask], "")
    assert g._period2_nudged is False
    assert _silent_alternation(g, C, D) == 1


def test_period2_nudge_resets_after_a_mutating_call():
    # #1245 round 2: a MUTATING_TOOLS call between runs (the world
    # changed) ends the run the same way - the fresh alternation earns
    # its own nudge before any deny.
    A = bash("sed -n 11050,11050p && grep const")
    B = bash("sed -n 11050,11106p | grep gate")
    C = bash("cat other.txt")
    D = bash("grep -n todo TODO")
    g = mk(level="full")
    assert _silent_alternation(g, A, B) == 1
    g.observe_step([edit()], "")
    assert g._period2_nudged is False
    assert _silent_alternation(g, C, D) == 1


def test_period2_nudge_resets_after_a_divergent_call():
    # #1245 round 2: a third DISTINCT call ends the A,B run - the next
    # alternation must earn its own nudge, not inherit the old one.
    A = bash("sed -n 11050,11050p && grep const")
    B = bash("sed -n 11050,11106p | grep gate")
    C = bash("cat other.txt")
    D = bash("grep -n todo TODO")
    g = mk(level="full")
    assert _silent_alternation(g, A, B) == 1
    g.observe_step([C], "")  # divergent: ends the A,B run
    assert g._period2_nudged is False
    assert _silent_alternation(g, C, D) == 1


def test_period2_nudge_resets_after_an_identical_repeat():
    # #1245 round 2: a repeated identical call (sig == prev1) ends the
    # period-2 run; a fresh alternation after it earns its own nudge.
    A = bash("sed -n 11050,11050p && grep const")
    B = bash("sed -n 11050,11106p | grep gate")
    C = bash("cat other.txt")
    D = bash("grep -n todo TODO")
    g = mk(level="full")
    # Stop the helper at the nudge (n=6: the crossing - _alt reaches
    # period2_after=4 on the 6th step - is answered by note_nudged
    # before any deny can fire, since _alt never climbs again) so the
    # run stays silent - no narration resets _prev. The run ends on B,
    # so a follow-up B is sig == prev1: the IDENTICAL-repeat branch.
    assert _silent_alternation(g, A, B, n=6) == 1
    g.observe_step([B], "")  # B == prev1: identical repeat ends the run
    assert g._period2_nudged is False
    # The fresh C,D alternation must NARRATE at its first crossing -
    # stop at the crossing (a longer run would also deny once _alt
    # passes deny_after, which is the ladder working, not a stale
    # one-shot; the contract's assertion is the nudge itself).
    saw_nudge = False
    for i in range(6):
        g.observe_step([C if i % 2 == 0 else D], "")
        act = g.pending_action()
        if act is not None:
            assert act["action"] == "narrate", act
            assert act["verdict"]["shape"] == "period2"
            saw_nudge = True
            break
    assert saw_nudge


def test_period2_nudge_resets_after_f7_divergence():
    # #1245 round 2: F7 (#1227) - a CHANGED result digest for the
    # tracked identical signature also ends the run (the world moved),
    # so the F7 branch must reset the run's nudge flag itself. Without
    # that reset, a stale _period2_nudged DENIES a fresh alternation at
    # its first crossing at level=full: pending_action takes the
    # period-2 branch before the identical ladder, and the unnudged run
    # never gets its nudge.
    A = bash("sed -n 11050,11050p && grep const")
    B = bash("sed -n 11050,11106p | grep gate")
    C = bash("cat other.txt")
    D = bash("grep -n todo TODO")
    g = mk(level="full")
    assert _silent_alternation(g, A, B) == 1
    # The 6-call A,B run ends on B, so prev1 is B: feeding B's result
    # and repeating it arms _last_identical on B (the repair-construction
    # shape from the ladder tests), and the first feed seeds the digest.
    sigB = g.call_sig("bash", {"command": "sed -n 11050,11106p | grep gate"})
    g.record_result({"output": "v1"}, sig=sigB)
    g.observe_step([B], "")  # sig == prev1 -> _last_identical tracks B
    assert g._last_identical is not None
    # The state machine's identical branch already clears the flag when
    # it arms _last_identical, so arm the stale one-shot directly: this
    # pins the F7 branch's OWN reset - the hazard the contract names -
    # rather than a state no public call sequence can currently reach.
    g._period2_nudged = True
    g.record_result({"output": "now different"}, sig=sigB)  # F7: CHANGED
    assert g._last_identical is None
    assert g._period2_nudged is False
    # A fresh silent alternation earns its own nudge before any deny.
    assert _silent_alternation(g, C, D) == 1


def test_identical_nudge_first_then_period2_earns_its_own():
    # #1245 round 2: the identical tier's narrate chance is consumed by
    # its OWN run's nudge; the period-2 one-shot is untouched - a silent
    # A,B alternation built AFTER an identical nudge must still narrate
    # at its first crossing, never deny before its own period-2 nudge.
    A = bash("sed -n 11050,11050p && grep const")
    B = bash("sed -n 11050,11106p | grep gate")
    g = mk(level="full")
    # identical run: first A diverges into a fresh count, the next two
    # repeats cross narrate_after=2 - the identical one-shot fires and
    # is consumed
    for _ in range(3):
        g.observe_step([A], "")
    act = g.pending_action()
    assert act is not None and act["action"] == "narrate"
    g.note_nudged("identical")
    assert g._identical_nudged is True and g._period2_nudged is False
    # the model narrates once (ends the identical run) ...
    g.observe_step([], "ok, switching to a two-call probe")
    # ... then builds a silent A,B alternation: FIRST crossing is a
    # period-2 nudge, never a deny.
    nudges = 0
    for i in range(6):
        g.observe_step([A if i % 2 == 0 else B], "")
        act = g.pending_action()
        if act is None:
            continue
        assert act["action"] == "narrate", act
        assert act["verdict"]["shape"] == "period2"
        nudges += 1
        g.note_nudged("period2")
    assert nudges == 1


def test_period2_turn_meter_counts_cumulative_nudges():
    # #1245 round 2: the turn meter's period2_nudges is a CUMULATIVE
    # count - two period-2 runs in one turn (separated by narration)
    # each earning their nudge must report 2, not a capped-at-1 flag.
    A = bash("sed -n 11050,11050p && grep const")
    B = bash("sed -n 11050,11106p | grep gate")
    C = bash("cat other.txt")
    D = bash("grep -n todo TODO")
    g = mk(level="full")
    assert _silent_alternation(g, A, B) == 1
    g.observe_step([], "different files this time")
    assert _silent_alternation(g, C, D) == 1
    assert g.turn_summary()["actions"]["period2_nudges"] == 2


def test_config_period2_after_default_and_clamp():
    base = resolve_loop_guard_config("")
    assert base["period2_after"] == 4
    clamped = resolve_loop_guard_config(
        "", cfg={"loop_guard": {"period2_after": 0}}
    )
    assert clamped["period2_after"] == 1


def test_nudge_recovery_is_metered():
    g = mk()
    for _ in range(3):
        g.observe_step([bash("probe")], "")
    g.note_nudged()
    g.observe_step([bash("probe")], "checking a wider range this time")
    summary = g.turn_summary()
    assert summary["actions"]["nudges"] == 1
    assert summary["actions"]["recovered_after_nudge"] == 1


def test_deny_and_stop_messages_name_the_next_move():
    msg = mk().deny_message({"streak": 3})
    assert "NOT executed" in msg and "Change the arguments" in msg
    stop = mk().stop_message({"streak": 8})
    assert "loop guard" in stop


# ---------------------------------------------------------- end-to-end


@pytest.mark.asyncio
async def test_tier1_nudge_injected_in_memory_only(tmp_path, monkeypatch):
    from backend.db.database import get_messages

    scripts = silent_probe_scripts(3) + [
        [{"type": "content",
          "text": "concluded: nothing new, moving on"},
         {"type": "tool_calls", "tool_calls": [{
             "id": "call_after_nudge", "type": "function",
             "function": {"name": "bash",
                          "arguments": json.dumps({"command": "echo done2"})},
         }]}],
        [{"type": "content", "text": "Done."}],
    ]
    meter_before = await loop_guard.read_meter()
    cid, calls, events = await run_guarded_turn(
        monkeypatch, tmp_path, scripts, title="tier1 narrate"
    )

    assert any(e["type"] == "loop_guard" and e["action"] == "narrate"
               for e in events)
    assert any(e["type"] == "done" for e in events)

    # the nudge row reached the NEXT model call (call index 3), in memory
    nudged = calls[3]
    assert any(
        m.get("role") == "user"
        and "harness notice" in (m.get("content") or "")
        for m in nudged
    )
    # ...positioned AFTER the corresponding tool result (never between
    # the assistant's tool-call row and its results)
    idx_notice = next(
        i for i, m in enumerate(nudged)
        if m.get("role") == "user"
        and "harness notice" in (m.get("content") or "")
    )
    assert nudged[idx_notice - 1]["role"] == "tool"

    # the DB transcript has NO such row (in-memory only)
    rows = await get_messages(cid)
    assert not any(
        "harness notice" in (r["content"] or "")
        for r in rows if r["role"] == "user"
    )

    # meter: one narrate action, one recovery (delta - the meter is
    # session-cumulative)
    after = await loop_guard.read_meter()
    diff = meter_delta(meter_before, after)
    assert diff.get("actions.narrate_steps") == 1
    assert diff.get("actions.recovered_after_nudge") == 1


def silent_period2_scripts(n):
    """n silent period-2 steps: two DIFFERENT non-mutating calls
    ping-ponging (A,B,A,B) - the audited loop shape the identical
    tier never sees."""
    A = "sed -n 11050,11050p && grep const gateReadStartedAt"
    B = "sed -n 11050,11106p | grep gateReadStartedAt"
    return [
        [{"type": "tool_calls", "tool_calls": [{
            "id": f"call_p{i}", "type": "function",
            "function": {"name": "bash",
                         "arguments": json.dumps({"command": A if i % 2 == 0 else B})},
        }]}]
        for i in range(n)
    ]


@pytest.mark.asyncio
async def test_period2_loop_nudges_once_in_memory_only(tmp_path, monkeypatch):
    # the audited 926-call silent A,B,A,B loop fired ZERO enforcement at
    # the default level; this asserts the fix: a single period-2 nudge
    # reaches the next model call, in memory only.
    from backend.db.database import get_messages

    scripts = silent_period2_scripts(6) + [
        [{"type": "content",
          "text": "concluded: nothing new, moving on"},
         {"type": "tool_calls", "tool_calls": [{
             "id": "call_after_nudge", "type": "function",
             "function": {"name": "bash",
                          "arguments": json.dumps({"command": "echo done2"})},
         }]}],
        [{"type": "content", "text": "Done."}],
    ]
    meter_before = await loop_guard.read_meter()
    cid, calls, events = await run_guarded_turn(
        monkeypatch, tmp_path, scripts, title="period2 narrate"
    )

    # the loop_guard event carries the period2 shape
    assert any(
        e["type"] == "loop_guard" and e["action"] == "narrate"
        and e.get("shape") == "period2"
        for e in events
    )
    assert any(e["type"] == "done" for e in events)

    # the nudge row reached the NEXT model call (call index 6), in memory
    nudged = calls[6]
    assert any(
        m.get("role") == "user"
        and "harness notice" in (m.get("content") or "")
        for m in nudged
    )
    # the DB transcript has NO such row (in-memory only)
    rows = await get_messages(cid)
    assert not any(
        "harness notice" in (r["content"] or "")
        for r in rows if r["role"] == "user"
    )

    # meter: exactly one narrate step (one-shot per period-2 run)
    after = await loop_guard.read_meter()
    diff = meter_delta(meter_before, after)
    assert diff.get("actions.narrate_steps") == 1
    assert diff.get("actions.period2_nudges") == 1


@pytest.mark.asyncio
async def test_period2_full_denies_after_nudge(tmp_path, monkeypatch):
    # at level=full the model ignored the nudge and kept alternating -
    # the recurring call is denied on the next cross.
    from backend.db.database import get_messages

    force_level(monkeypatch, "full")
    exec_calls = probe_exec_counter(monkeypatch)

    A = "sed -n 11050,11050p && grep const gateReadStartedAt"
    B = "sed -n 11050,11106p | grep gateReadStartedAt"

    # 6 period-2 steps (calls 0-5): the nudge fires on call 5. Then the
    # model keeps alternating (calls 6-8), so the deny attaches to the
    # recurring alternating call on the next cross.
    scripts = silent_period2_scripts(6) + [
        [{"type": "tool_calls", "tool_calls": [{
            "id": "call_6", "type": "function",
            "function": {"name": "bash",
                         "arguments": json.dumps({"command": A})},
        }]}],
        [{"type": "tool_calls", "tool_calls": [{
            "id": "call_7", "type": "function",
            "function": {"name": "bash",
                         "arguments": json.dumps({"command": B})},
        }]}],
        [{"type": "content", "text": "Done."}],
    ]
    meter_before = await loop_guard.read_meter()
    cid, calls, events = await run_guarded_turn(
        monkeypatch, tmp_path, scripts, title="period2 full deny"
    )

    # the model SAW the synthetic denial on the next model call
    assert any(
        "Blocked by loop guard" in json.dumps(c) for c in calls[6:]
    )
    # #1245 re-review (CodeRabbit minor): the denial text must carry
    # the period-2 SHAPE through the real tool-loop deny path - the
    # serial site passes the ENFORCEMENT verdict, not the (None)
    # detection verdict, so no "?" count and no identical-call wording.
    denied_text = next(
        json.dumps(c) for c in calls[6:] if "Blocked by loop guard" in json.dumps(c)
    )
    assert "alternating" in denied_text, denied_text
    assert "?" not in denied_text.split("Blocked by loop guard")[1][:120]
    # meter: one narrate + one deny step
    after = await loop_guard.read_meter()
    diff = meter_delta(meter_before, after)
    assert diff.get("actions.narrate_steps") == 1
    assert diff.get("actions.deny_steps") >= 1


@pytest.mark.asyncio
async def test_tier2_denies_the_fourth_identical_call(tmp_path, monkeypatch):
    from backend.db.database import get_messages

    force_level(monkeypatch, "full")
    exec_calls = probe_exec_counter(monkeypatch)

    scripts = silent_probe_scripts(4) + [
        [{"type": "content", "text": "Done."}]
    ]
    meter_before = await loop_guard.read_meter()
    cid, calls, events = await run_guarded_turn(
        monkeypatch, tmp_path, scripts, title="tier2 deny"
    )

    assert any(e["type"] == "done" for e in events)
    assert len(exec_calls) == 3, "the 4th identical call must NOT execute"

    # the model SAW the synthetic denial on the next model call
    assert any(
        "Blocked by loop guard" in json.dumps(c) for c in calls[4:]
    )

    # and the denial is PERSISTED as the real tool row (protocol valid)
    rows = await get_messages(cid)
    tool_rows = [r for r in rows if r["role"] == "tool"]
    assert len(tool_rows) == 4
    assert "Blocked by loop guard" in tool_rows[3]["content"]

    after = await loop_guard.read_meter()
    assert meter_delta(meter_before, after).get("actions.deny_steps") == 1


@pytest.mark.asyncio
async def test_tier3_stops_the_turn_at_stop_after(tmp_path, monkeypatch):
    from backend.db.database import get_messages

    force_level(monkeypatch, "full")
    exec_calls = probe_exec_counter(monkeypatch)

    # 9 silent identical steps: streak N = call N+1, so stop_after=8
    # arms on the 9th call (calls 1-3 execute, 4-8 are denied, the 9th
    # crosses stop_after and ends the turn)
    scripts = silent_probe_scripts(9) + [
        [{"type": "content", "text": "never reached - guard must stop"}]
    ]
    meter_before = await loop_guard.read_meter()
    cid, calls, events = await run_guarded_turn(
        monkeypatch, tmp_path, scripts, title="tier3 stop"
    )

    # the turn STOPPED: error terminal with the guard reason, no done,
    # and the voice briefing rode the say event
    assert any(
        e["type"] == "error" and "loop guard" in e["message"]
        for e in events
    )
    assert any(
        e["type"] == "say" and "loop guard" in e["text"] for e in events
    )
    assert not any(e["type"] == "done" for e in events)
    assert len(exec_calls) == 3, (
        "calls 1-3 execute (nudge at streak 2); from streak 3 every "
        "identical call is denied - including the stop step's own call"
    )

    # system row persisted with the guard reason
    rows = await get_messages(cid)
    assert any(
        r["role"] == "system"
        and "turn stopped by loop guard" in r["content"]
        for r in rows
    )

    after = await loop_guard.read_meter()
    diff = meter_delta(meter_before, after)
    assert diff.get("actions.narrate_steps") == 1
    # deny actions at streaks 3-7; the stop step (streak 8) counts as
    # a stop action, though its call is denied too
    assert diff.get("actions.deny_steps") == 5
    assert diff.get("actions.stop_steps") == 1
    assert diff.get("actions.denied_calls") == 6


@pytest.mark.asyncio
async def test_narrate_default_never_denies_or_stops(tmp_path, monkeypatch):
    """The shipped default (level=narrate) caps at ONE nudge: a long
    silent identical run is never denied and never stopped."""
    probe_exec_counter(monkeypatch)

    scripts = silent_probe_scripts(6) + [
        [{"type": "content", "text": "Done."}]
    ]
    cid, calls, events = await run_guarded_turn(
        monkeypatch, tmp_path, scripts, title="narrate cap"
    )

    assert any(e["type"] == "done" for e in events)
    assert not any(e["type"] == "error" for e in events)
    # exactly one nudge across the whole run
    assert sum(
        1 for e in events if e["type"] == "loop_guard"
    ) == 1


# ------------------------------------------------------------- spawn seam (F12)


def spawn(sig="research", ident=None):
    return {
        "id": ident or f"call_spawn_{sig}",
        "type": "function",
        "function": {
            "name": "spawn_agent",
            "arguments": json.dumps({"agent_type": "explore", "prompt": sig}),
        },
    }


def spawn_scripts(n):
    """n silent identical spawn_agent steps (the delegation loop shape).

    The PROMPT stays constant (identical signature for the guard); only
    the call id varies, the way a real model numbers its calls."""
    return [
        [{"type": "tool_calls", "tool_calls": [spawn("research", ident=f"call_sp_{i}")]}]
        for i in range(n)
    ]


@pytest.mark.asyncio
async def test_tier2_denies_a_marked_spawn_before_launch(tmp_path, monkeypatch):
    """A spawn_agent marked by the guard must be denied BEFORE the
    delegation launches: no tool_start, no spawn_batch entry, synthetic
    tool row persisted (the regular seam's denial branch is unreachable
    for spawns - they are partitioned out first)."""
    from backend.db.database import get_messages

    force_level(monkeypatch, "full")

    launched: list[list[dict]] = []

    async def fake_spawn_batch(batch_calls, *args, **kwargs):
        launched.append(list(batch_calls))
        return {
            c["call_id"]: {"status": "completed", "output": "sub done"}
            for c in batch_calls
        }

    from backend.agent import subagents as subagents_mod
    monkeypatch.setattr(subagents_mod, "spawn_batch", fake_spawn_batch)

    # streak N = call N+1 under shipped 2,3,8: call 3 narrates (and the
    # nudge fires), call 4 crosses deny_after and must be denied.
    scripts = spawn_scripts(4) + [
        [{"type": "content", "text": "Done."}]
    ]
    meter_before = await loop_guard.read_meter()
    cid, calls, events = await run_guarded_turn(
        monkeypatch, tmp_path, scripts, title="tier2 deny spawn"
    )

    assert any(e["type"] == "done" for e in events)
    # only 3 delegations EVER launch - the marked 4th never does
    assert sum(len(b) for b in launched) == 3, (
        "the denied spawn_agent must not reach spawn_batch"
    )
    # no tool_start for the denied call (it never launched)
    starts = [
        e for e in events
        if e["type"] == "tool_start" and e.get("name") == "spawn_agent"
    ]
    assert len(starts) == 3

    # the model SAW the synthetic denial on the next model call
    assert any(
        "Blocked by loop guard" in json.dumps(c) for c in calls[4:]
    )

    # persisted as the real tool row (protocol stays valid)
    rows = await get_messages(cid)
    tool_rows = [r for r in rows if r["role"] == "tool"]
    assert len(tool_rows) == 4
    assert "Blocked by loop guard" in tool_rows[3]["content"]

    after = await loop_guard.read_meter()
    diff = meter_delta(meter_before, after)
    assert diff.get("actions.deny_steps") == 1
    assert diff.get("actions.denied_calls") == 1


@pytest.mark.asyncio
async def test_two_identical_spawns_in_one_step_denied_pre_launch(tmp_path, monkeypatch):
    """Same-signature marking on the spawn seam: two IDENTICAL spawns
    in the deny step are both marked and both denied before launch -
    neither delegation ever reaches spawn_batch."""
    from backend.db.database import get_messages

    force_level(monkeypatch, "full")

    launched: list[list[dict]] = []

    async def fake_spawn_batch(batch_calls, *args, **kwargs):
        launched.append(list(batch_calls))
        return {
            c["call_id"]: {"status": "completed", "output": "sub done"}
            for c in batch_calls
        }

    from backend.agent import subagents as subagents_mod
    monkeypatch.setattr(subagents_mod, "spawn_batch", fake_spawn_batch)

    # steps 1-3: one identical spawn each (nudge fires at streak 2);
    # step 4: TWO identical spawns (streak 3 and 4) - both cross
    # deny_after=3 and share one signature, so both get marked.
    scripts = spawn_scripts(3) + [
        [{"type": "tool_calls", "tool_calls": [
            spawn("research", ident="call_sp_3a"),
            spawn("research", ident="call_sp_3b"),
        ]}],
        [{"type": "content", "text": "Done."}],
    ]
    meter_before = await loop_guard.read_meter()
    cid, calls, events = await run_guarded_turn(
        monkeypatch, tmp_path, scripts, title="spawn pair deny"
    )

    assert any(e["type"] == "done" for e in events)
    # exactly the three pre-threshold delegations ever launch
    all_launched = [c["call_id"] for b in launched for c in b]
    assert all_launched == ["call_sp_0", "call_sp_1", "call_sp_2"]
    # no tool_start for either denied spawn (neither launched)
    starts = [
        e for e in events
        if e["type"] == "tool_start" and e.get("name") == "spawn_agent"
    ]
    assert len(starts) == 3

    # both synthetic denials persisted as real tool rows
    rows = await get_messages(cid)
    tool_rows = [r for r in rows if r["role"] == "tool"]
    assert len(tool_rows) == 5
    assert all(
        "Blocked by loop guard" in r["content"] for r in tool_rows[3:]
    )

    # the model saw both denials on the next model call
    assert any(
        "Blocked by loop guard" in json.dumps(c) for c in calls[4:]
    )

    after = await loop_guard.read_meter()
    diff = meter_delta(meter_before, after)
    assert diff.get("actions.deny_steps") == 1
    assert diff.get("actions.denied_calls") == 2
