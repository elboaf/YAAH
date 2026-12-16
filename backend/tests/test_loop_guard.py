"""#1225 loop guard, phase 1: detector unit tests + dry-run wiring.

Phase 1 is watch-only: the guard must COUNT, never change execution,
history, or the DB transcript. The wiring tests assert exactly that.
"""
import json

import pytest

from backend.agent import loop_guard
from backend.agent.loop_guard import (
    LoopGuardState,
    resolve_loop_guard_config,
    _canonical_args,
)


def bash(sig):
    """A bash tool call whose arguments reduce to the given tag."""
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


def fire(steps_args, narration="", **over):
    """Run steps through a fresh guard; return the verdicts observed."""
    g = mk(**over)
    out = []
    for calls in steps_args:
        v = g.observe_step(calls, narration)
        if v is not None:
            out.append(v)
    return out


# ------------------------------------------------------------- canonical args


def test_canonical_args_ignores_json_syntax_and_key_order():
    # JSON syntax (whitespace between tokens) and key order normalize;
    # whitespace INSIDE string values is content and stays distinct
    # (`grep 'a  b'` != `grep 'a b'` - CodeRabbit #1227).
    a = _canonical_args('{ "command": "grep x", "path": "f.py" }')
    b = _canonical_args('{"path":"f.py","command":"grep x"}')
    assert a == b
    c = _canonical_args('{"command": "grep  x"}')
    d = _canonical_args('{"command": "grep x"}')
    assert c != d


def test_canonical_args_differs_past_the_old_slice():
    # The old 512-char slice made arguments equal when they differed
    # only past the cut; equality now covers the complete form.
    a = _canonical_args('{"content": "' + "y" * 190 + 'ZZZ"}')
    b = _canonical_args('{"content": "' + "y" * 190 + 'QQQ"}')
    assert a != b


def test_canonical_args_hashes_long_strings():
    long = "x" * 500
    a = _canonical_args(json.dumps({"content": long}))
    b = _canonical_args(json.dumps({"content": long + "different"}))
    assert a != b  # different content hashes apart
    c = _canonical_args(json.dumps({"content": "x" * 500}))
    assert a == c  # same content, same hash


def test_canonical_args_fallback_on_invalid_json():
    # Non-JSON falls back to a hash of the COMPLETE raw text - equal
    # inputs stay equal, distinct inputs (including whitespace-only
    # differences) stay distinct.
    assert _canonical_args("not json{") == _canonical_args("not json{")
    assert _canonical_args("a  b") != _canonical_args("a b")
    assert _canonical_args(None) == _canonical_args("")


# ------------------------------------------------------------- config


def test_config_defaults_and_precedence():
    base = resolve_loop_guard_config("")
    assert base["enabled"] is True
    assert base["narrate_after"] == 2

    over = resolve_loop_guard_config(
        "", cfg={"loop_guard": {"narrate_after": 5}}
    )
    assert over["narrate_after"] == 5
    assert over["silent_narrate_after"] == 25  # untouched default

    per_model = resolve_loop_guard_config(
        "ollama::mymodel",
        cfg={
            "loop_guard": {"narrate_after": 5},
            "model_loop_guard": {"ollama::mymodel": {"narrate_after": 7}},
        },
    )
    assert per_model["narrate_after"] == 7  # model beats global


def test_config_provider_disable_and_clamps():
    off = resolve_loop_guard_config(
        "ollama::mymodel",
        cfg={"loop_guard": {"disabled_providers": ["ollama"]}},
    )
    assert off["enabled"] is False

    clamped = resolve_loop_guard_config(
        "", cfg={"loop_guard": {"narrate_after": 0, "repair_allowance": -3}}
    )
    assert clamped["narrate_after"] == 1
    assert clamped["repair_allowance"] == 0


# ------------------------------------------------------------- shapes


def test_identical_fires_at_third_silent_call():
    verdicts = fire([[bash("grep a")]] * 4)
    assert len(verdicts) == 1
    assert verdicts[0]["shape"] == "identical"
    assert verdicts[0]["streak"] == 2  # narrate_after=2: fires on 3rd call
    # crossing only: the 4th call does not re-fire
    verdicts = fire([[bash("grep a")]] * 10)
    assert len(verdicts) == 1


def test_narrated_steps_reset_everything():
    steps = [
        [bash("grep a")],
        [bash("grep a")],
        "narrated",  # the model explains itself here
        [bash("grep a")],
    ]
    g = mk()
    verdicts = []
    for s in steps:
        v = g.observe_step([] if s == "narrated" else s, "thinking about it" if s == "narrated" else "")
        if v is not None:
            verdicts.append(v)
    assert verdicts == []


def _sig(name="bash", args='{"command": "probe"}'):
    return (name, _canonical_args(args))


def test_repair_allowance_absorbs_instructed_identical_retries():
    # error -> identical retry is the #985-instructed repair: two of
    # those are absorbed, counting resumes after the allowance.
    # F16 (#1227): the result is fed under the call's own signature.
    g = mk()
    g.observe_step([bash("probe")], "")
    g.record_result({"error": "boom"}, sig=_sig())
    assert g.observe_step([bash("probe")], "") is None  # repair 1
    g.record_result({"error": "boom"}, sig=_sig())
    assert g.observe_step([bash("probe")], "") is None  # repair 2
    g.record_result({"error": "boom"}, sig=_sig())
    assert g.observe_step([bash("probe")], "") is None  # streak 1
    g.record_result({"error": "boom"}, sig=_sig())
    v = g.observe_step([bash("probe")], "")  # streak 2 -> fire
    assert v is not None and v["shape"] == "identical"


def test_sibling_error_never_opens_repair_gate():
    # F16 (#1227): an errored sibling call must not exempt a DIFFERENT
    # identical call - the repair gate reads the signature's own result.
    g = mk()
    g.observe_step([bash("probe")], "")
    g.record_result({"error": "boom"}, sig=_sig(args='{"command": "echo other"}'))
    # the identical 'probe' call now repeats with the sibling's error
    # on file: it counts (streak 1), it is NOT a free repair.
    assert g.observe_step([bash("probe")], "") is None
    assert g._last_identical is not None and g._last_identical["streak"] == 1


def test_successful_result_reopens_repair_allowance():
    g = mk()
    g.observe_step([bash("probe")], "")
    g.record_result({"error": "boom"}, sig=_sig())
    g.observe_step([bash("probe")], "")  # repair 1 spent
    g.record_result({"output": "ok", "exit_code": 0}, sig=_sig())
    # success resets the allowance: the next identical call is a plain
    # first repeat (streak 1), not a repair and not a counted repeat.
    assert g._sig_repair.get(_sig()) is None
    assert g.observe_step([bash("probe")], "") is None


def test_result_change_resets_identical_streak():
    # F7 (#1227): silently polling a build log with identical read
    # arguments must not advance the streak once the content changes -
    # the fresh execution returned different bytes, the world moved.
    g = mk()
    g.observe_step([bash("probe")], "")
    g.record_result({"output": "line1", "exit_code": 0}, sig=_sig())
    g.observe_step([bash("probe")], "")          # streak 1
    g.record_result({"output": "line1", "exit_code": 0}, sig=_sig())
    v = g.observe_step([bash("probe")], "")      # streak 2 -> narrate fires
    assert v is not None and v["shape"] == "identical"
    # the log grew: same call, DIFFERENT result -> streak resets
    g.record_result({"output": "line1\nline2", "exit_code": 0}, sig=_sig())
    assert g._last_identical is None
    assert g.observe_step([bash("probe")], "") is None  # fresh count


def test_frozen_result_keeps_counting():
    # the F7 counterweight: an UNCHANGED result keeps the streak alive,
    # so a true blind loop is still detected.
    g = mk()
    g.observe_step([bash("probe")], "")
    g.record_result({"output": "same", "exit_code": 0}, sig=_sig())
    g.observe_step([bash("probe")], "")
    g.record_result({"output": "same", "exit_code": 0}, sig=_sig())
    v = g.observe_step([bash("probe")], "")
    assert v is not None and v["shape"] == "identical"


def test_mutating_call_grants_verify_grace_then_counts():
    # edit -> probe -> probe -> probe -> probe: the first identical
    # repeat after the edit is the VERIFY step (grace), the shape only
    # fires two counted repeats later.
    steps = [[bash("probe")], [edit()], [bash("probe")], [bash("probe")], [bash("probe")], [bash("probe")]]
    verdicts = fire(steps)
    assert len(verdicts) == 1


def test_read_edit_read_never_counts_as_alternation():
    steps = (
        [[bash("probe")], [edit()]] * 4
    )
    assert fire(steps) == []


def test_alternation_fires_on_period2_pingpong():
    steps = [
        [bash("ls Interface")],
        [bash("ls Interface/Interface")],
        [bash("ls Interface")],
        [bash("ls Interface/Interface")],  # alt reaches narrate_after here
    ]
    verdicts = fire(steps)
    assert len(verdicts) == 1
    assert verdicts[0]["shape"] == "alternation"


def test_silent_drift_floor_fires_without_identical_calls():
    g = mk(silent_narrate_after=5)
    drifting = [
        {"id": "c1", "type": "function",
         "function": {"name": "bash", "arguments": json.dumps({"command": f"sed -n '{i}p' f"})}}
        for i in range(1, 6)
    ]
    verdicts = []
    for tc in drifting:
        v = g.observe_step([tc], "")
        if v is not None:
            verdicts.append(v)
    assert len(verdicts) == 1
    assert verdicts[0]["shape"] == "silent-drift"
    assert verdicts[0]["streak"] == 5


def test_narration_turn_off_drift_floor():
    g = mk(silent_narrate_after=3)
    assert g.observe_step([], "") is None
    assert g.observe_step([], "") is None
    assert g.observe_step([], "ok, moving on") is None  # resets
    assert g.observe_step([], "") is None
    assert g.observe_step([], "") is None
    v = g.observe_step([], "")
    assert v is not None and v["shape"] == "silent-drift"


def test_exempt_ask_user_resets_shape_counters():
    # A repeated question is a human retry, and the ANSWER is new
    # information: identical calls around it must not accumulate, and
    # the PRE-question signature history must not feed the post-answer
    # period-2 match either (CodeRabbit #1227: clear _prev on reset).
    steps = [
        [bash("probe")],
        [bash("probe")],                      # streak 1
        [{"id": "q", "type": "function",
          "function": {"name": "ask_user", "arguments": "{}"}}],
        [bash("probe")],                      # fresh history, no match
        [bash("probe")],                      # first repeat, streak 1
        [bash("probe")],                      # streak 2 -> fire HERE
    ]
    verdicts = fire(steps)
    assert len(verdicts) == 1


# ------------------------------------------------------------- wiring


@pytest.mark.asyncio
async def test_turn_counts_identical_loop_and_changes_nothing(
    tmp_path, monkeypatch
):
    from backend.agent import loop
    from backend.db.database import create_conversation, get_messages

    async def no_title(*_args):
        return None

    monkeypatch.setattr(loop, "_generate_conversation_title", no_title)
    cid = await create_conversation("loop guard dry run")
    calls = [
        {"id": f"call_p{i}", "type": "function",
         "function": {"name": "bash",
                      "arguments": json.dumps({"command": "echo probe"})}}
        for i in range(3)
    ]
    fake_model_scripts = [
        [{"type": "tool_calls", "tool_calls": [tc]}] for tc in calls
    ] + [[{"type": "content", "text": "Done."}, {"type": "finish"}]]

    class FakeStream:
        def __init__(self, events):
            self._events = list(events)

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._events:
                raise StopAsyncIteration
            return self._events.pop(0)

    async def fake_chat(messages, tools=None, stream=True):
        # the #844 verifier makes one MORE call after the final step -
        # answer it with a terminal finish instead of popping an empty
        # script list (an IndexError here reads as a transient provider
        # failure and the loop retries it forever).
        events = fake_model_scripts.pop(0) if fake_model_scripts else [{"type": "finish"}]
        return FakeStream(events)

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)

    meter_before = await loop_guard.read_meter()
    events = []
    async for e in loop.run_agent(cid, "go", str(tmp_path)):
        events.append(json.loads(e))

    assert any(e["type"] == "done" for e in events)

    # meter gained one identical event (model attribution may be "")
    meter_after = await loop_guard.read_meter()
    gained = {}
    for model, slot in meter_after.items():
        before = meter_before.get(model, {})
        ev_before = before.get("events", {})
        ev_after = slot.get("events", {})
        diff = {k: v - ev_before.get(k, 0) for k, v in ev_after.items()
                if v != ev_before.get(k, 0)}
        if diff:
            gained[model] = diff
    assert any(d.get("identical") == 1 for d in gained.values())

    # transcript untouched: user + 4 assistant + 3 tool rows, nothing
    # injected, every tool result is the REAL echo output
    rows = await get_messages(cid)
    roles = [r["role"] for r in rows]
    assert roles == ["user", "assistant", "tool", "assistant", "tool",
                     "assistant", "tool", "assistant"]
    tool_rows = [r for r in rows if r["role"] == "tool"]
    assert all("probe" in r["content"] for r in tool_rows)
    assert not any("harness notice" in (r["content"] or "")
                   for r in rows if r["role"] == "user")


@pytest.mark.asyncio
async def test_disabled_guard_changes_nothing_and_counts_nothing(
    tmp_path, monkeypatch
):
    from backend.agent import loop
    from backend.db.database import create_conversation

    async def no_title(*_args):
        return None

    monkeypatch.setattr(loop, "_generate_conversation_title", no_title)

    real_resolve = loop_guard.resolve_loop_guard_config

    def disabled_resolve(model="", cfg=None):
        merged = real_resolve(model, cfg)
        merged["enabled"] = False
        return merged

    monkeypatch.setattr(
        loop._loop_guard, "resolve_loop_guard_config", disabled_resolve
    )

    cid = await create_conversation("loop guard disabled")
    calls = [
        [{"type": "tool_calls", "tool_calls": [{
            "id": f"call_p{i}", "type": "function",
            "function": {"name": "bash",
                         "arguments": json.dumps({"command": "echo probe"})},
        }]}]
        for i in range(4)
    ]
    scripts = calls + [[{"type": "content", "text": "Done."}, {"type": "finish"}]]

    class FakeStream:
        def __init__(self, events):
            self._events = list(events)

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._events:
                raise StopAsyncIteration
            return self._events.pop(0)

    async def fake_chat(messages, tools=None, stream=True):
        events = scripts.pop(0) if scripts else [{"type": "finish"}]
        return FakeStream(events)

    monkeypatch.setattr(loop.model_client, "chat", fake_chat)

    meter_before = await loop_guard.read_meter()
    events = []
    async for e in loop.run_agent(cid, "go", str(tmp_path)):
        events.append(json.loads(e))
    assert any(e["type"] == "done" for e in events)

    meter_after = await loop_guard.read_meter()
    for model, slot in meter_after.items():
        before_events = meter_before.get(model, {}).get("events", {})
        for shape, n in slot.get("events", {}).items():
            assert n == before_events.get(shape, 0), (
                f"disabled guard must not count events ({model}/{shape})"
            )


def test_mixed_step_repair_of_b_still_enforces_on_a():
    # CodeRabbit round-2 follow-up: a repair retry of B sharing a step
    # with repeated A calls must not suppress enforcement on A - the
    # repair shield is scoped to the repairing signature only.
    g = mk(level="full")
    sig_a = ("bash", _canonical_args('{"command": "probe_a"}'))
    sig_b = ("bash", _canonical_args('{"command": "probe_b"}'))
    b_call = {
        "id": "call_b", "type": "function",
        "function": {"name": "bash", "arguments": '{"command": "probe_b"}'},
    }
    a_call = {
        "id": "call_a", "type": "function",
        "function": {"name": "bash", "arguments": '{"command": "probe_a"}'},
    }
    g.observe_step([b_call], "")
    g.record_result({"error": "boom"}, sig=sig_b)
    # MIXED step: B's repair retry first (B == prev, so it classifies
    # as a repair), then A's identical run builds IN THE SAME STEP.
    # The old whole-step flag suppressed the ladder for A too; the
    # scoped shield lets A's identical verdict fire and arm narration.
    v = g.observe_step([b_call, a_call, a_call, a_call], "")
    assert g._repair_sig == ("bash:" + _canonical_args('{"command": "probe_b"}'))
    assert v is not None and v["shape"] == "identical" and v["streak"] == 2
    act = g.pending_action()
    assert act is not None and act["action"] == "narrate"


def test_changing_error_output_resets_streak():
    # CodeRabbit round-2 follow-up: after the repair allowance is
    # exhausted, a same-signature call whose ERROR output keeps
    # changing (new offset in a stack trace) is new information - the
    # streak must reset, not advance toward denial.
    g = mk(level="full")
    sig = _sig()
    g.observe_step([bash("probe")], "")
    g.record_result({"error": "boom at 10"}, sig=sig)
    g.observe_step([bash("probe")], "")   # repair 1
    g.record_result({"error": "boom at 11"}, sig=sig)
    g.observe_step([bash("probe")], "")   # repair 2 (allowance spent)
    g.record_result({"error": "boom at 12"}, sig=sig)
    g.observe_step([bash("probe")], "")   # streak 1 - counted now
    g.record_result({"error": "boom at 13"}, sig=sig)  # CHANGED error
    # the change resets the streak: the next step is a fresh count
    assert g._last_identical is None
    g.observe_step([bash("probe")], "")
    act = g.pending_action()
    assert act is None  # fresh streak 1, far from the ladder


def test_delegation_result_records_under_its_own_signature():
    # CodeRabbit round-2 follow-up: spawn_agent outcomes feed the
    # guard under the delegation's own signature - the digest lands,
    # a sub-agent error does NOT arm a different call's repair gate,
    # and a changed sub-agent outcome resets a repeated spawn streak.
    g = mk(level="full")
    spawn_call = {
        "id": "call_s", "type": "function",
        "function": {
            "name": "spawn_agent",
            "arguments": '{"agent_type": "explore", "prompt": "dig"}',
        },
    }
    spawn_sig = g.call_sig("spawn_agent", spawn_call["function"]["arguments"])
    other_sig = _sig()
    g.observe_step([spawn_call], "")
    # first delegation: sub-agent failed; stores the digest under the
    # spawn signature, arms ONLY that signature's repair gate
    g.record_result(
        {"status": "error", "error": "sub died"},
        sig=spawn_sig,
    )
    assert g._sig_results.get(spawn_sig) is not None
    assert g._sig_repair.get(spawn_sig) == 0
    assert g._sig_repair.get(other_sig) is None
    # a different repeated call is unaffected by the sub-agent error
    g.observe_step([bash("probe")], "")
    g.record_result({"output": "ok", "exit_code": 0}, sig=other_sig)
    v = g.observe_step([bash("probe")], "")
    assert v is None or v["streak"] == 1  # plain first repeat
    # same outcome again -> the spawn's own streak builds (streak 1)
    v = g.observe_step([spawn_call], "")
    assert v is None  # first repeat of the spawn signature
    # outcome CHANGES (sub succeeded this time) -> spawn streak resets
    g.record_result({"status": "completed", "output": "done"}, sig=spawn_sig)
    assert g._last_identical is None or (
        g._last_identical.get("signature", "").startswith("spawn_agent") is False
    )
