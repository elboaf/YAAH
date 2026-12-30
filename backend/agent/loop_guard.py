"""#1225 loop guard, phase 1: silent tool-call loop DETECTOR (dry-run).

Watch-only. This module classifies degenerate repetition in the agent
step loop and counts events; it changes NO behavior - no execution,
history, or transcript changes. The enforcement tiers (force-narrate,
deny, stop) are #1226 and stay gated on a week of this module's firing
data.

Evidence (2026-12 DB audit of all 155 qwen4 conversations): 19 of them
contained a run of >=10 byte-identical consecutive tool calls (extreme:
x876 identical greps under 946 consecutive empty-narration turns);
roughly 3,940 identical-consecutive calls across the corpus. Empty
narration is a model trait, not a harness convention (qwen4 86% of
assistant turns carry no text vs glm 55% / deepseek 25%), and the loops
hide inside those silent stretches.

Three loop shapes, all present in the audit:

- identical:  the same (tool, canonical args) call re-issued while the
  previous result was a SUCCESS (nothing in the world changed).
- alternation: period-2 ping-pong between two non-mutating calls
  (conv 1765: nine turns of ``ls Interface/`` /
  ``ls Interface/Interface``, a command that only ever errors).
- silent-drift: N consecutive steps with empty narration (the
  small-variant drift shape - conv 1818 re-read lines 393-396 one line
  apart 130+ times - never repeats byte-exactly, so only the narration
  floor sees it).

False-positive controls (the repair path is LOAD-BEARING):

- an identical call right after an ERRORED result is a legitimate
  repair - the #985 empty-args self-correcting error INSTRUCTS the
  model to retry the identical call unchanged - so repairs consume a
  repair allowance before they start counting;
- any mutating call (edit/write/create/delete/move) between identical
  calls resets every counter: edit -> pytest -> pytest -> pytest is
  healthy; pytest x16 with no edit between is conv 1807's loop;
- read -> edit -> read (the verify-after-fix rhythm) must NOT count as
  alternation: the intervening call being mutating resets instead;
- narrated steps never count: a model explaining itself is not
  thrashing, whatever its call pattern looks like.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import deque

from backend.agent.config import load_config
from backend.db.database import open_db

log = logging.getLogger("yaah.loop_guard")

METER_KEY = "loop_guard_meter"

#: Calls that change the world - they reset every counter (the
#: fix-and-verify rhythm is the healthiest pattern a loop can show).
MUTATING_TOOLS = frozenset(
    {"edit_file", "write_file", "create_file", "delete_file", "move_file"}
)

#: Never counted regardless of shape (a repeated question is a retry
#: against a human, not a machine loop).
EXEMPT_TOOLS = frozenset({"ask_user", "ask_round", "exit_plan"})

#: Keys understood in the ``loop_guard`` config block (and mergeable
#: per-model via ``model_loop_guard``).
_CFG_KEYS = (
    "enabled",
    "narrate_after",
    "silent_narrate_after",
    "repair_allowance",
    "level",
    "deny_after",
    "stop_after",
    "period2_after",
    "disabled_providers",
)

_CFG_DEFAULTS: dict = {
    "enabled": True,
    # identical repeats (with success results) counted before the shape
    # fires: 2 == the 3rd identical call.
    "narrate_after": 2,
    # consecutive empty-narration steps before the drift floor fires.
    # TO CALIBRATE from dry-run data before #1226 ships enforcement:
    # healthy coderabbit chats showed silent streaks of 30-460 while
    # still making progress, so 25 is deliberately conservative for a
    # watch-only phase.
    "silent_narrate_after": 25,
    # identical retries allowed right after an errored result before
    # they start counting (#985's self-correcting error tells the model
    # to retry the identical call unchanged).
    "repair_allowance": 2,
    # --- phase 2 (#1226): enforcement ---------------------------------
    # "narrate" = force-narration nudges only (SAFE default: worst case
    # is one injected prompt row). "full" adds call denial and the
    # turn stop - OFF by default because those tiers are irreversible
    # and their thresholds ship uncalibrated; flip per model after the
    # meter justifies it.
    "level": "narrate",
    # identical repeats with identical results before the call is
    # DENIED (level=full only). Fires one counted repeat after the
    # narrate threshold so narration always gets its chance first.
    "deny_after": 3,
    # identical silent repeats before the TURN is stopped (level=full
    # only). Budgets the token-burn ceiling for an unresponsive model.
    "stop_after": 8,
    # period-2 ping-pong (A,B,A,B of two non-mutating calls) silent
    # repeats before the FIRST nudge fires. The identical tier's
    # `narrate_after` only counts byte-identical calls, so a two-call
    # alternation never trips it - this is the floor for that shape.
    # Fires one nudge at the crossing (narrate level); deny/stop need
    # level=full. Kept below the silent-drift floor so a real period-2
    # loop is caught by name before the generic drift floor.
    "period2_after": 4,
    # provider prefixes ("ollama", "llamacpp", ...) with the guard off.
    "disabled_providers": [],
}

_VALID_LEVELS = ("narrate", "full")


def resolve_loop_guard_config(model: str = "", cfg: dict | None = None) -> dict:
    """Merge the loop-guard config: defaults < global block < per-model.

    Precedence mirrors ``_resolve_max_steps`` (per-model beats global).
    A provider prefix in ``disabled_providers`` forces ``enabled`` off.
    """
    cfg = cfg if cfg is not None else load_config()
    merged = dict(_CFG_DEFAULTS)

    block = cfg.get("loop_guard")
    if isinstance(block, dict):
        merged.update({k: v for k, v in block.items() if k in _CFG_KEYS})

    per_model = cfg.get("model_loop_guard")
    if isinstance(per_model, dict) and model:
        entry = per_model.get(model)
        if isinstance(entry, dict):
            merged.update({k: v for k, v in entry.items() if k in _CFG_KEYS})

    provider = model.partition("::")[0] if "::" in model else ""
    disabled = merged.get("disabled_providers")
    if provider and isinstance(disabled, list) and provider in disabled:
        merged["enabled"] = False
    # Clamp: narrate_after must be >=1 (0 would fire on the grace
    # branch itself); the others just need to be non-negative.
    # Each threshold validates INDEPENDENTLY - one bad value (e.g. a
    # null in config.json) falls back to its default without dragging
    # the other valid overrides down with it.
    _clamp_spec = (
        ("narrate_after", 1),
        ("silent_narrate_after", 1),
        ("repair_allowance", 0),
        ("deny_after", 1),
        ("stop_after", 1),
        ("period2_after", 1),
    )
    for _key, _floor in _clamp_spec:
        try:
            merged[_key] = max(_floor, int(merged[_key]))
        except (TypeError, ValueError):
            merged[_key] = _CFG_DEFAULTS[_key]
    if merged.get("level") not in _VALID_LEVELS:
        merged["level"] = "narrate"
    return merged


def _canonical_args(raw: str | None) -> str:
    """Stable fingerprint of a call's arguments.

    JSON-parsed, key-sorted, whitespace-insensitive; strings over 200
    chars collapse to a content hash so two different file *contents*
    compare equal (the file path still distinguishes them).
    """
    raw = raw or ""
    try:
        obj = json.loads(raw) if raw.strip() else {}
    except Exception:
        # Non-JSON: hash the COMPLETE raw text, never a truncated or
        # whitespace-collapsed form - `grep 'a  b'` and `grep 'a b'`
        # are different commands and must stay different.
        return "sha1:" + hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:32]

    def walk(v):
        if isinstance(v, str):
            # String VALUES are preserved verbatim (whitespace is
            # content); only long strings collapse to a content hash
            # (the file path still distinguishes them). The complete
            # hash covers the whole string, not a prefix.
            if len(v) > 200:
                return "sha1:" + hashlib.sha1(
                    v.encode("utf-8", "replace")
                ).hexdigest()[:16]
            return v
        if isinstance(v, list):
            return [walk(x) for x in v]
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items()}
        return v

    try:
        return json.dumps(
            walk(obj), sort_keys=True, separators=(",", ":")
        )
    except (TypeError, ValueError):
        return "sha1:" + hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:32]


def _sig_str(sig: tuple[str, str]) -> str:
    return f"{sig[0]}:{sig[1]}"


class LoopGuardState:
    """Turn-scoped detector state. Created once per turn, OUTSIDE the
    step loop (same placement rule as ``_reactive_folds_this_turn`` -
    a per-step reset would let every tool step start a fresh budget)."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self._prev: "deque[tuple[str, str]]" = deque(maxlen=2)
        self._streak = 0          # identical repeats beyond the first
        self._alt = 0             # period-2 alternation repeats
        self._period2_sig = None  # signature of the CURRENT alternating
        #                           call, so the period-2 deny matcher
        #                           can identify which tool call to deny
        #                           (the verdict carries no per-call sig)
        self._silent_steps = 0    # consecutive steps with empty narration
        self._silent_steps_total = 0
        self._mutated = False     # a mutating call landed since the
        #                           last identical-repeat count
        self._sig_results: dict[tuple[str, str], str] = {}
        #   last result DIGEST per call signature (#1227 F7): the
        #   identical streak resets when a fresh execution of the SAME
        #   call returns different content - polling a growing log is
        #   progress, not a loop
        self._sig_repair: dict[tuple[str, str], int] = {}
        #   spent repair allowance per call signature (#1227 F16): one
        #   call's error must not open the repair gate for a DIFFERENT
        #   identical call (the shared flag let a sibling error exempt
        #   an unrelated repeat)
        self._repair_sig: str | None = None
        #   _sig_str form of the signature whose retry was classified
        #   as a repair THIS step - enforcement suppression is scoped
        #   to exactly that call (a mixed step with a repair of B and
        #   a repeated A still enforces on A; the old whole-step flag
        #   suppressed both)
        self.events: list[dict] = []  # in-turn detections (tests/meter)
        # --- phase 2 (#1226) enforcement bookkeeping ---
        self._nudges_this_turn = 0   # tier 1 cap (per turn, ALL shapes)
        self._period2_nudged = False  # period-2 nudge cap (per run)
        # #1245 re-review: the flag is reset when a run ENDS (narration,
        # exemption, mutation, divergence, identical repeat) so a new
        # run earns its own nudge - the meter still needs to know this
        # turn fired one, so the counter carries the flush (#1245 round 2:
        # a cumulative count, not a boolean - two runs in one turn must
        # report two nudges).
        self._period2_nudges_this_turn = 0
        # #1245 round 1 (CodeRabbit minor): the identical tier's narrate
        # chance is its OWN one-shot, not the shared turn counter - a
        # period-2 nudge must not consume it (the docstring's promise:
        # once per turn PER IDENTICAL RUN). The turn-level total still
        # meters every nudge; the cap is deliberately two injected rows
        # per turn worst case (one shape each), the price of the tiers
        # never stealing each other's narration chance.
        self._identical_nudged = False
        self._consec_denied = 0      # consecutive denied identical calls
        self._denied_this_turn = 0
        self._recovered_after_nudge = 0
        self._awaiting_recovery = False
        self._stopped = False
        self._deny_next = False  # the NEXT result is the guard's own
        #                           denial: it must NOT arm the repair
        #                           allowance (a "do not re-issue" denial
        #                           followed by an identical call is
        #                           defiance - it counts as a repeat)
        self._last_identical: dict | None = None  # CURRENT identical
        #   run info (signature + live streak) - verdict objects freeze
        #   at their fire-time streak, the ladder needs the live one
        self._drift_recorded = False  # the silent-drift crossing for
        #   the CURRENT silent streak has already been recorded (the
        #   >= crossing check + this latch keep it a once-per-streak
        #   event that no call-shape verdict can swallow)

    # -- observation ---------------------------------------------------

    def observe_step(self, tool_calls: list | None, narration: str) -> dict | None:
        """Observe one step (its calls + narration). Dry-run: returns a
        detection dict on the step that crosses a threshold, else None.
        Never mutates anything the caller owns."""
        narrated = bool((narration or "").strip())
        if narrated:
            # A model explaining itself is not thrashing - reset the
            # whole classification, not just the silence counter.
            self._streak = 0
            self._alt = 0
            self._period2_sig = None
            # #1245 re-review (CodeRabbit minor): the period-2 nudge is
            # a one-shot per RUN - narration ends the run, so a NEW
            # alternation must earn its own nudge before any denial
            # authorizes (the old shape let an earlier run's nudge
            # deny an unnudged run at its first crossing).
            self._period2_nudged = False
            self._silent_steps = 0
            self._sig_results.clear()
            self._sig_repair.clear()
            self._mutated = False
            self._consec_denied = 0
            self._drift_recorded = False
            self._last_identical = None
            self._prev.clear()
            if self._awaiting_recovery:
                # narration after a tier-1 nudge: the demand worked
                self._recovered_after_nudge += 1
                self._awaiting_recovery = False
        else:
            self._silent_steps += 1
            self._silent_steps_total += 1

        verdict: dict | None = None
        self._repair_sig = None
        if not narrated:
            # A narrated step's calls are never shape-observed: the
            # reset above already rebuilt nothing, and observing them
            # would immediately re-arm the streak the reset just
            # cleared (a narrated step with identical calls is an
            # explanation, not a loop).
            for tc in tool_calls or []:
                v = self._observe_call(tc)
                if v is not None and verdict is None:
                    verdict = v

            # Drift crossing is recorded INDEPENDENTLY of the
            # call-shape verdict: an identical verdict on the same step
            # must not swallow the drift event (the next step is
            # already past the threshold, so a `==` check would never
            # see the crossing again).
            if (
                self._silent_steps >= int(self.cfg["silent_narrate_after"])
                and self._drift_recorded is False
            ):
                self._drift_recorded = True
                drift = {
                    "shape": "silent-drift",
                    "streak": self._silent_steps,
                    "signature": "",
                }
                self.events.append(drift)
                if verdict is None:
                    verdict = drift
        else:
            self._drift_recorded = False
        if verdict is not None:
            verdict["muted_streak"] = self._silent_steps
            self.events.append(verdict)
        return verdict

    # -- phase 2: enforcement decisions ---------------------------------

    def pending_action(self) -> dict | None:
        """Pure decision for the step-loop, evaluated AFTER the
        detection verdict of the current step. Narration is always
        tried first (``level="narrate"`` is the safe default); denial
        and stop exist only under ``level="full"``, and only AFTER a
        nudge already fired for the run (narration gets its chance
        first). A repair step (#985-instructed identical retry) and
        edit-family calls are never denied.

        Two independent shapes drive the ladder:

        - identical: byte-identical calls (the classic tier).
        - period-2: two non-mutating calls ping-ponging (A,B,A,B).
          The identical tier never sees it (its calls differ), so
          ``period2_after`` is the floor for that shape. A period-2
          nudge is a one-shot per run (fires once at the crossing,
          then ``_alt`` keeps resetting each step); at ``level="full"``
          a SECOND crossing after the nudge denies the recurring call.
          This is the fix for the audited 926-call silent A,B,A,B loop
          that fired zero enforcement at the default level.
        """
        if self._stopped:
            return None
        level = self.cfg.get("level", "narrate")
        if self._silent_steps == 0:
            # A narrated step resets _silent_steps to 0 in
            # observe_step, so this keeps narrators never enforced.
            return None

        period2 = self._alt >= int(self.cfg["period2_after"])
        if period2:
            verdict = {
                "shape": "period2",
                "streak": self._alt,
                "signature": self._period2_sig or "",
            }
        elif self._last_identical is not None:
            verdict = dict(self._last_identical)
        else:
            return None

        if period2:
            # Repair exemption is identical-only.
            if not self._period2_nudged:
                # tier-1 nudge, once per period-2 run.
                return {"action": "narrate", "verdict": verdict}
            # full ladder: the model ignored the nudge and kept
            # alternating - deny the recurring call.
            if level == "full" and self._alt >= int(self.cfg["deny_after"]):
                return {"action": "deny", "verdict": verdict}
            return None

        # identical ladder
        if self._repair_sig == self._last_identical.get("signature"):
            # the #985-instructed identical retry of the TRACKED call:
            # never deny/stop a repair
            return None
        sig = self._last_identical["signature"]
        fn = sig.split(":", 1)[0]
        if fn in MUTATING_TOOLS:
            return None
        streak = int(self._last_identical["streak"])
        # The ladder reads its own docstring's promise: narration gets
        # its chance FIRST. Deny/stop only arm once a nudge has fired
        # for this run, so equal-or-lower deny_after/stop_after
        # thresholds can never stop the turn before the model was ever
        # asked to explain itself. The shipped 2,3,8 sequence is
        # untouched (narrate fires well before deny there).
        nudged = self._identical_nudged
        if (
            level == "full"
            and nudged
            and streak >= int(self.cfg["stop_after"])
        ):
            return {"action": "stop", "verdict": verdict}
        if (
            level == "full"
            and nudged
            and streak >= int(self.cfg["deny_after"])
        ):
            return {"action": "deny", "verdict": verdict}
        if (
            not self._identical_nudged
            and streak >= int(self.cfg["narrate_after"])
        ):
            return {"action": "narrate", "verdict": verdict}
        return None

    def note_nudged(self, shape: str = "identical") -> str:
        """Arm tier 1: returns the injected narration demand. Fires
        once per turn per identical run, or once per run per period-2
        run. The period-2 flag is set only for a period-2 nudge, so an
        identical-shape nudge never consumes the period-2 one-shot."""
        self._nudges_this_turn += 1
        self._awaiting_recovery = True
        self._silent_steps = 0
        if shape == "period2":
            self._period2_nudged = True
            self._period2_nudges_this_turn += 1
            # #1245 round 2 (CodeRabbit): the wording must match the
            # state that triggered it - period-2 enforcement is
            # intentionally result-blind and the two calls alternate,
            # so their results MAY change: the nudge must not claim
            # "unchanged result" (the deny_message precedent).
            return (
                "[harness notice] Loop guard: your last tool calls have "
                "been alternating between two calls with no narration. In "
                "one sentence, state what you expect THIS call to return "
                "that the previous alternating calls did not. If the "
                "honest answer is 'nothing', change the approach - widen "
                "the range, pick a different file or a different tool - "
                "or end the turn with a text-only summary of what you "
                "have concluded so far."
            )
        else:
            # #1245 round 1: the identical tier's own one-shot - a
            # period-2 nudge never consumes it.
            self._identical_nudged = True
        return (
            "[harness notice] Loop guard: your last tool calls repeated "
            "the same call on an unchanged result, with no narration. In "
            "one sentence, state what you expect THIS call to return that "
            "the previous identical calls did not. If the honest answer is "
            "'nothing', change the approach - widen the range, pick a "
            "different file or a different tool - or end the turn with a "
            "text-only summary of what you have concluded so far."
        )

    def note_denied(self) -> None:
        """Bookkeep a tier-2 denial (the loop synthesizes the result)."""
        self._denied_this_turn += 1
        self._consec_denied += 1
        self._deny_next = True

    def note_stopped(self) -> None:
        """Bookkeep a tier-3 stop."""
        self._stopped = True

    def deny_message(self, verdict: dict) -> str:
        """The synthetic tool result for a denied call. Names the next
        move explicitly: the repo's own precedent (the finish_reason=
        'length' malformed-args comment) is that a vague error makes a
        small model retry the identical call. The message must match
        the state that triggered it (#1245 round 1, CodeRabbit minor):
        a period-2 denial fires on an ALTERNATION whose results may
        change every call - it must not claim "unchanged result"."""
        if verdict.get("shape") == "period2":
            return (
                "Blocked by loop guard: your last tool calls have been "
                f"alternating between two calls ({verdict.get('streak', '?')} "
                "repeats) with no narration. This alternation was NOT "
                "executed again. Do not continue the ping-pong. Make "
                "progress with a different call (different file, wider "
                "range, different tool), or end the turn with a "
                "text-only summary of what you have concluded so far."
            )
        return (
            "Blocked by loop guard: this exact call has already run "
            f"{verdict.get('streak', '?')} times on an unchanged result "
            "and was NOT executed again. Do not re-issue it unchanged. "
            "Change the arguments (different file, wider range, different "
            "tool), or explain your conclusion in text with no tool call."
        )

    def stop_message(self, verdict: dict) -> str:
        """System-row reason for a tier-3 stop."""
        return (
            f"turn stopped by loop guard: the model re-issued the same "
            f"call {verdict.get('streak', '?')} times with identical "
            "results and no narration"
        )

    def _observe_call(self, tc: dict) -> dict | None:
        fn = (tc.get("function") or {}) if isinstance(tc, dict) else {}
        name = fn.get("name") or ""
        if not name:
            return None
        if name in EXEMPT_TOOLS:
            # A repeated question is a retry against a human - and the
            # ANSWER is new information, so whatever identical call
            # follows it is legitimate. Reset the shape counters; the
            # signature deque is left alone (exempt calls are never
            # appended to it). #1245 re-review: the period-2 nudge is
            # per RUN - the exemption ends the run too.
            self._streak = 0
            self._alt = 0
            self._period2_sig = None
            self._period2_nudged = False
            self._mutated = False
            self._sig_repair.clear()
            self._consec_denied = 0
            self._drift_recorded = False
            self._last_identical = None
            # The answer is new information: the signature history from
            # BEFORE the question must not feed the period-2 match
            # against calls AFTER it (A, B, ask_user, A must not read
            # as B<>A alternation).
            self._prev.clear()
            return None
        sig = (name, _canonical_args(fn.get("arguments")))
        narrate_after = int(self.cfg["narrate_after"])

        if name in MUTATING_TOOLS:
            # World changed: every counter resets (fix-and-verify
            # rhythm), and the signature history is dropped so the call
            # AFTER the mutation starts clean too. #1245 re-review: the
            # period-2 nudge is per RUN - a mutation ends it too.
            self._streak = 0
            self._alt = 0
            self._period2_sig = None
            self._period2_nudged = False
            self._silent_steps = 0
            self._mutated = True
            self._sig_repair.clear()
            self._consec_denied = 0
            self._last_identical = None
            self._prev.clear()
            self._prev.append(sig)
            return None

        prev1 = self._prev[-1] if self._prev else None
        prev2 = self._prev[-2] if len(self._prev) >= 2 else None
        verdict = None

        if sig == prev1:
            # #1245 review round 1 (CodeRabbit major): the alternation
            # has ENDED - an identical repeat is not a ping-pong step,
            # so the period-2 state must not outlive it. Leaving _alt
            # at/above deny_after made pending_action take the period-2
            # branch BEFORE the identical ladder, denying the
            # #985-instructed repair retry and keeping the stop tier
            # unreachable. A true alternation never makes sig == prev1,
            # so A,B,A,B is untouched. #1245 re-review: the run ends
            # here too - a later alternation earns its own nudge.
            self._alt = 0
            self._period2_sig = None
            self._period2_nudged = False
            if (
                sig in self._sig_repair
                and self._sig_repair[sig] < int(self.cfg["repair_allowance"])
            ):
                # #985 contract: identical retry after an error is the
                # INSTRUCTED repair - spend the allowance, don't count,
                # and never deny/stop this step. F16 (#1227): the gate
                # reads THIS signature's own spent budget and stored
                # result - a sibling call's error can no longer open
                # the repair gate for an unrelated repeated call.
                self._sig_repair[sig] = self._sig_repair.get(sig, 0) + 1
                # Scoped to THIS call: only the repairing signature is
                # shielded from enforcement this step (a mixed step
                # with a repair of B and a repeated A still enforces
                # on A - the old whole-step flag suppressed both).
                self._repair_sig = _sig_str(sig)
            elif self._mutated:
                # First identical repeat after a world change is the
                # VERIFY step of fix-and-verify - grace, don't count.
                self._mutated = False
                self._streak = 0
            elif self._streak == 0:
                # First repeat after a divergence starts a fresh count.
                self._streak = 1
            else:
                self._streak += 1
            self._last_identical = {
                "signature": _sig_str(sig),
                "streak": self._streak,
            }
            if self._streak == narrate_after:
                verdict = {
                    "shape": "identical",
                    "streak": self._streak,
                    "signature": _sig_str(sig),
                }
        elif prev2 == sig and sig != prev1:
            # Period-2 ping-pong. (A mutating call between the two
            # sides cannot reach here: the mutating branch drops the
            # signature history, so the next call diverges into the
            # reset branch instead - read -> edit -> read never counts.)
            self._alt += 1
            self._period2_sig = _sig_str(sig)
            if self._alt == narrate_after:
                verdict = {
                    "shape": "alternation",
                    "streak": self._alt,
                    "signature": (
                        f"{_sig_str(sig)}<>{_sig_str(prev1)}"
                        if prev1 else _sig_str(sig)
                    ),
                }
        else:
            # Divergent call: the alternation ended - #1245 re-review:
            # a later one must earn its own nudge.
            self._streak = 0
            self._alt = 0
            self._period2_sig = None
            self._period2_nudged = False
            self._last_identical = None

        self._prev.append(sig)
        return verdict

    def call_sig(self, name: str, arguments: object) -> tuple[str, str]:
        """Public form of the guard's call signature - the loop keys
        result feedback (#1227 F7/F16) on exactly the identity the
        detector classified, so a stored digest can never be matched
        against a differently-canonicalized string."""
        if isinstance(arguments, str):
            return (name, _canonical_args(arguments))
        return (
            name,
            _canonical_args(json.dumps(arguments or {}, sort_keys=True)),
        )

    # -- result feedback -----------------------------------------------

    def record_result(
        self,
        result: object,
        sig: tuple[str, str] | None = None,
    ) -> None:
        """Feed one executed tool result so the repair allowance can
        distinguish a legitimate identical retry from a blind one, and
        so the identical streak resets when a same-signature result
        CHANGES (#1227 F7/F16).

        sig: the (tool, canonical-args) identity of the call that
        produced this result - the loop derives it via call_sig() so
        the key matches the detector's classification exactly. A
        result fed without a key falls back to legacy behavior
        (bookkeeping only, no F7 comparison). spawn_agent results are
        fed under the delegation's own signature - a sub-agent outcome
        never touches a DIFFERENT call's repair gate or streak.

        With several calls per step, feed each call its own result -
        unkeyed feeds fall back to bookkeeping-only.
        """
        if self._deny_next:
            # The guard's own denial: not a tool error the model should
            # "repair" - treating it as one would let the next
            # identical call execute under the #985 allowance and turn
            # the ladder into a deny/execute ping-pong.
            self._deny_next = False
            return
        errored = isinstance(result, dict) and bool(
            result.get("error")
            or result.get("exit_code") not in (None, 0, "0", False)
        )
        if sig is None:
            return
        digest = hashlib.sha1(
            repr(result).encode("utf-8", "replace")
        ).hexdigest()[:32]
        prior = self._sig_results.get(sig)
        self._sig_results[sig] = digest
        if errored:
            # A live error arms THIS call's repair gate: a fresh
            # signature starts at 0 spent, a known one keeps its spent
            # budget (consecutive errors burn the same allowance).
            self._sig_repair[sig] = self._sig_repair.get(sig, 0)
        else:
            # Success: the repair gate reopens fully for this
            # signature.
            self._sig_repair.pop(sig, None)
        # F7 applies to BOTH outcomes: a same-signature result that
        # CHANGED - error text included (a stack trace with a new
        # offset is new information too) - resets the identical
        # streak. Only an unchanged digest keeps the loop classified.
        if prior is not None and prior != digest and self._last_identical:
            # _last_identical["signature"] is already the _sig_str form
            cur = self._last_identical.get("signature", "")
            if cur == _sig_str(sig):
                # F7: a fresh execution of the tracked identical call
                # returned DIFFERENT content - the world moved, the
                # identical streak resets (polling a growing log is
                # progress, not a loop). The run ends here too - a
                # later alternation earns its own nudge.
                self._streak = 0
                self._alt = 0
                self._period2_sig = None
                self._last_identical = None
                self._period2_nudged = False

    # -- meter flush ----------------------------------------------------

    def turn_summary(self) -> dict:
        """Turn-level counters for the meter. Shape events are counted
        per-event by ``record_event``; this carries the denominators
        plus the phase-2 action counters."""
        return {
            "turns": 1,
            "silent_steps_total": self._silent_steps_total,
            "actions": {
                "nudges": self._nudges_this_turn,
                "period2_nudges": self._period2_nudges_this_turn,
                "denied_calls": self._denied_this_turn,
                "recovered_after_nudge": self._recovered_after_nudge,
            },
        }


async def _bump_meter(model: str, patch: dict) -> None:
    """Best-effort app_meta meter update. The meter must never break a
    turn: every failure is swallowed (logged at debug). Patch values
    are ints (added) or dicts of int (per-key added). Uses open_db so
    the connection CLOSES - a bare get_db() leaks a worker thread that
    hangs interpreter shutdown in the test suite."""
    try:
        async with open_db() as db:
            # #1227: take the write transaction BEFORE the read - the
            # meter is a read-modify-write of one JSON row, and two
            # turns that read the same value would drop one
            # increment. BEGIN IMMEDIATE is the repo's own pattern for
            # read-modify-write helpers (backend/db/database.py).
            await db.execute("BEGIN IMMEDIATE")
            row = await (
                await db.execute(
                    "SELECT value FROM app_meta WHERE key = ?", (METER_KEY,)
                )
            ).fetchone()
            try:
                meter = json.loads(row[0]) if row else {}
            except Exception:
                meter = {}
            slot = meter.setdefault(model or "?", {})
            for k, v in patch.items():
                if isinstance(v, dict):
                    bucket = slot.setdefault(k, {})
                    if not isinstance(bucket, dict):
                        # a previous write crashed mid-shape: reseed it
                        bucket = slot[k] = {}
                    for kk, vv in v.items():
                        bucket[kk] = bucket.get(kk, 0) + vv
                else:
                    current = slot.get(k, 0)
                    slot[k] = current + v if isinstance(current, int) else v
            await db.execute(
                "INSERT INTO app_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (METER_KEY, json.dumps(meter)),
            )
            await db.commit()
    except Exception:  # noqa: BLE001 - watch-only: never break a turn
        log.debug("loop guard meter update failed", exc_info=True)


async def record_event(
    verdict: dict, *, conversation_id: int, model: str
) -> None:
    """Count one detection event (per shape, per model). Fires at the
    threshold CROSSING only, so a long loop logs once, not per call."""
    shape = verdict.get("shape", "?")
    log.info(
        "loop guard: %s (streak=%s) conv=%s model=%s sig=%.120s",
        shape,
        verdict.get("streak"),
        conversation_id,
        model,
        verdict.get("signature", ""),
    )
    await _bump_meter(model, {"events": {shape: 1}})


async def record_action(
    action: str, verdict: dict, *, conversation_id: int, model: str
) -> None:
    """Count one ENFORCEMENT action (narrate/deny/stop) per model, so
    the meter answers both halves of #1226's question: how often does
    the guard fire, and how often does each tier have to escalate."""
    log.info(
        "loop guard action: %s conv=%s model=%s streak=%s",
        action, conversation_id, model, verdict.get("streak"),
    )
    await _bump_meter(model, {"actions": {f"{action}_steps": 1}})


async def flush_turn_summary(
    state: "LoopGuardState", *, conversation_id: int, model: str
) -> None:
    """Persist the turn-level counters from the run's finally block, so
    a consumer disconnect mid-loop still lands the dry-run data."""
    await _bump_meter(model, state.turn_summary())


async def read_meter() -> dict:
    """Read the meter back (tests + ops one-liner). Uses open_db so the
    connection closes (see _bump_meter)."""
    async with open_db() as db:
        row = await (
            await db.execute(
                "SELECT value FROM app_meta WHERE key = ?", (METER_KEY,)
            )
        ).fetchone()
    try:
        return json.loads(row[0]) if row else {}
    except Exception:
        return {}
