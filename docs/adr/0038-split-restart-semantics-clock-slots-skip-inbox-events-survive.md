# Split restart semantics: clock slots skip, inbox events survive

Scheduled fires are time, not work: a clock slot missed while YAAH is closed
is skipped silently and rolls forward to the next future slot (#41's
owner-settled posture, unchanged). The event inbox (#1261) inverts that for
everything else: inbox events are work, they live in a durable SQLite table,
and they survive crashes and restarts - a pending event drains at the next
tick (or on an arrival trigger), a run that dies mid-drain leaves the event
pending for re-drain, and only a run that completes successfully retires it.

## Considered Options

- Generalizing #41's skip-missed posture to all trigger sources: rejected -
  silently losing queued work on a crash contradicts the always-on framing
  (owner sign-off, #1251 grilling).
- Making clock slots durable too (backlog catch-up fires on boot): rejected -
  a backlog of stale fires is noise, not work; overdue slots collapse into
  the next future slot instead.

## Consequences

- The dedupe key is producer-assigned per source (slot timestamps, wake batch
  ids, API uuids), so a replayed producer never double-appends.
- The wake bridge keeps its forget-history-at-boot posture: only events
  already IN the inbox survive restarts; journal lines written while YAAH was
  closed are still skipped.
- A failed drain run retries in place (global retry settings) up to a capped
  attempt count, then dead-letters (state `dead`, logged) - inbox work is
  never silently dropped.