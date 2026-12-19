# ADR 0037: Persistent memory ships enabled by default

**Status:** accepted — supersedes the default-OFF owner decision recorded in issue #169 (2026-09-30).

Issue #169 shipped the `memory.enabled` Settings toggle as opt-in with default OFF, recorded as an owner decree with no written technical rationale. The owner revisited the decision and ruled that persistent memory should ship **enabled by default**: the built-in default flips from `false` to `true` in the config defaults.

The flip is deliberately a **plain default change** — no migration, no first-run notice, no audit log:

- Installs that **never touched the toggle** get memory ON silently (the config system has no unset-vs-stored distinction; this is accepted, matching how other defaults such as `sandbox.enabled` shipped).
- Installs that **explicitly toggled OFF** keep their stored `false` — the new default does not override a recorded user decision.
- The Settings toggle remains the escape hatch; "the toggle gates, never deletes" (#169) is unchanged.

**Accepted consequences** (chosen, not overlooked):

- Background memory-extraction (#341) rides the same gate, so defaults-on means extraction model-calls fire after turns on every untouched install. Extraction stays under the same single toggle — no separate gating.
- Memories already on disk under `~/.yaah/memory/` re-activate for anyone who had saved some before toggling off.
- Junk-accumulation pressure grows unattended. Mitigation is the existing charter, not new machinery: **ADR-0009 stands unchanged** — memory is a model of the owner (user facts + working feedback only), never a log of actions.

**Considered options:** new-installs-only flip (rejected: requires building an unset-vs-stored distinction the config system doesn't have); metered/watch-only rollout à la loop-guard (rejected: owner chose the direct flip); overriding stored explicit-offs (raised, then withdrawn — explicit-offs stay off).