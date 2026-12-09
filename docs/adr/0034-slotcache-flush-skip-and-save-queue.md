# Slot-cache flush: growth-threshold skip plus a latest-wins save queue

**Status:** Accepted (2026-12-10, owner decision via grilling; supersedes
the inline-await rationale in loop.py's turn-end flush, #1123)

## Context

The turn-end flush saves the ENTIRE slot state to disk on every completed
turn, unconditionally, and the save is awaited inline in the turn. A conv
bin is gigabytes for a large model, so every turn — including one that
only answered "ok" — pays a multi-GB write on the router's disk before the
turn can finish. The inline await exists because a fast follow-up turn
could race an in-flight save; that rationale predates any coalescing rule.

## Decision

The flush becomes two mechanisms working together:

- **Growth-threshold skip.** The flush compares the probed slot's token
  count against the recorded entry and skips the save when growth is under
  a percentage of the slot's total tokens. The exact percentage is chosen
  from measurement of typical turn growth on the real router and recorded
  here at implementation time. The skip fires ONLY when the tools
  fingerprint and the slot's task-derived state also match the recorded
  entry — a changed tools fingerprint, a reloaded slot, or a missing entry
  always saves. A skipped save leaves the bin stale by at most the
  threshold; the next restore re-prefills that much, never the whole
  history.
- **Latest-wins save queue.** Saves that survive the threshold go through a
  serialized per-slot save queue instead of blocking the turn: rapid
  follow-up turns coalesce, and the queue guarantees the next gate's
  observation is a consistent save — the latest state wins. The turn no
  longer waits on the write; the race the inline await was guarding
  against is replaced by the queue's ordering rule.
- **One probe, shared.** The flush's slot probe is passed to the post-task
  recorder instead of the recorder probing again immediately after the
  save — one round-trip per flush, not two.

## Consequences

- A turn that changed little costs zero bytes of disk I/O; a turn that
  changed much never blocks the next one inline. Total bytes written drop
  on both axes.
- "Why did the turn NOT save?" is now a designed question: the answer is
  the skip rule. The recorded entry keeps the skip decision observable —
  a skipped flush is recorded as skipped, not silently absent.
- A banked bin can be up to the threshold stale; the worst-case restore
  cost is bounded and known.
- The inline-await comment in loop.py's flush site no longer binds; the
  queue's ordering rule is the race guard.