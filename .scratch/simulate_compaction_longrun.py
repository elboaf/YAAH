"""Simulate a long-running session to see if the fold keeps the counter
bounded, or whether it lets the prompt reach the model's ceiling.

Drives the REAL pure policy (backend.agent.compaction) to compute the trigger
and keep budget for a given window, then simulates turns where each turn the
prompt grows by new content + fixed overhead (system + tools + user message),
and folds when it exceeds the trigger. Reports the counter trajectory.
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.agent import compaction as _policy


def simulate(window, turns=40, growth=6000, overhead=7000, seed_prompt=40000):
    """Simulate N turns. Returns (max_counter, folds, trajectory)."""
    eff = _policy.effective_context_window(
        window, _policy.DEFAULT_OUTPUT_RESERVE_TOKENS,
        _policy.DEFAULT_OUTPUT_SAFETY_MARGIN_TOKENS,
    )
    trigger = _policy.compaction_trigger(
        eff, _policy.DEFAULT_BUFFER_TOKENS, _policy.DEFAULT_THRESHOLD_PERCENT,
    )
    keep = _policy.keep_budget(trigger, _policy.DEFAULT_KEEP_FRACTION, eff)

    # After a fold, the next turn's prompt ~= keep (recent rounds verbatim)
    # + summary + system + tools + new user message. Model the post-fold floor
    # as keep + a small summary + fixed overhead.
    summary_tokens = 4000
    post_fold_floor = keep + summary_tokens

    prompt = seed_prompt
    folds = 0
    max_counter = prompt
    trajectory = []
    for t in range(turns):
        # The fold fires at the START of the turn, based on the PREVIOUS turn's
        # measured prompt (this is how the engine gates: last_compacted_tokens).
        if prompt > trigger and folds == t:
            pass
        # Record the counter for this turn (what the model actually sees).
        max_counter = max(max_counter, prompt)
        trajectory.append((t, prompt))

        # Grow by the new turn's content.
        prompt += growth

        # Fold check: if the measured prompt exceeds the trigger, fold.
        if prompt > trigger:
            folds += 1
            # After fold, the NEXT turn's prompt is bounded by post_fold_floor
            # + that turn's growth. The fold resets the measured size to the
            # post-fold floor.
            prompt = post_fold_floor + growth

    return eff, trigger, keep, max_counter, folds, trajectory


print("=== 256k window ===")
eff, trigger, keep, max_c, folds, traj = simulate(256000)
print(f"  effective window   : {eff}")
print(f"  trigger            : {trigger}  (fold if prompt > this)")
print(f"  keep budget        : {keep}  (recent history kept verbatim)")
print(f"  post-fold floor    : {keep + 4000}  (keep + summary)")
print(f"  peak counter       : {max_c}")
print(f"  number of folds    : {folds} over 40 turns")
print(f"  stays under ceiling: {max_c < 256000}")
print()

print("=== 128k window ===")
eff, trigger, keep, max_c, folds, traj = simulate(128000)
print(f"  effective window   : {eff}")
print(f"  trigger            : {trigger}")
print(f"  keep budget        : {keep}")
print(f"  peak counter       : {max_c}")
print(f"  number of folds    : {folds} over 40 turns")
print(f"  stays under ceiling: {max_c < 128000}")
print()

print("=== 32k window ===")
eff, trigger, keep, max_c, folds, traj = simulate(32000)
print(f"  effective window   : {eff}")
print(f"  trigger            : {trigger}")
print(f"  keep budget        : {keep}")
print(f"  peak counter       : {max_c}")
print(f"  number of folds    : {folds} over 40 turns")
print(f"  stays under ceiling: {max_c < 32000}")
