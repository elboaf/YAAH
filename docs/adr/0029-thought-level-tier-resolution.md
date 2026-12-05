# ADR 0029: Thought levels — resolution order, trust tiers, and the blind ladder

Date: 2026-12-06
Status: Accepted
Driven by: the greyed-out effort picker (llama.cpp servers never advertise
reasoning levels through /models, so the field stayed stuck at Default)

## Context

The composer's thought-level picker renders options only when the provider's
`/models` catalog advertises the model. llama.cpp servers publish no such
metadata, so with local models the picker was permanently grey and stuck at
Default even though the whole wire path (`reasoning_effort`, per-chat and
per-agent storage, lockstep default) already works. The scheduled-agent
editor hardcodes a low/medium/high list that is wrong for most reasoning
models (Qwen has no "medium"; Claude has no "low"-equivalent gap).

Facts verified during the grill (2026-12):

- Current llama.cpp master DOES detect effort support: at startup it probes
  the chat template with each candidate level and publishes
  `chat_template_caps.supports_reasoning_effort`,
  `reasoning_effort_levels`, and `reasoning_effort_rejected` in `GET /props`.
  It parses an incoming `reasoning_effort` (off/none disables thinking; a
  rejected level is a loud 400 listing supported levels). Older builds
  silently drop the field.
- Effort is model-specific: no universal ladder exists. YCode's registry
  alone carries 17 distinct per-model level sets. Qwen 3.8: off/low/medium/
  xhigh; gpt-oss: minimal–high; Claude: low–max; OpenAI: minimal–high.
- The dominant harness pattern is a fallback chain: server detection (Pi's
  pi-llama-cpp), curated per-model tables (YCode), provider-advertised
  efforts (OpenRouter).

## Decision

**Resolution order: server caps > curated table > blind ladder.**
First source that knows the model wins; sources never merge.

1. **Server caps** — probe `GET {api_base}/props` for OpenAI-compatible
   servers; `chat_template_caps.reasoning_effort_levels` is that model's
   list, minus `reasoning_effort_rejected`.
2. **Curated table** — a small table shipped IN THE BUILD (never local
   config), keyed by model-family regex: Qwen, gpt-oss, Claude, OpenAI,
   Gemini, DeepSeek-R1.
3. **Blind ladder** — Default, Off, minimal, low, medium, high, xhigh,
   offered when neither source knows the model. On by default.

**Two trust tiers, one color each.** Sources 1 and 2 are both *Known
levels*: rendered green — the build or the server itself confirms them.
Source 3 rungs are *Blind levels*: rendered grey with a "?" marker and a
tooltip ("not advertised by this model; sent as a directive, not a
guarantee"). Blind rungs stay PICKABLE — a grey pick is a directive, not
a guarantee. The curated table counts as known because it ships in the
build, exactly like the code that sends the parameter.

**Model switch resets unconfirmed picks to Default.** A switch resets a
pick unless the new model CONFIRMS it — server caps or the curated table
are confirmations; a blind-ladder rung is NOT, however convenient: the
ladder offers its rungs to nobody in particular, so a `high` pick resting
only on the blind ladder resets to "" on a switch (issue #1027's
acceptance criterion: "switching to a model that does not confirm the
picked level resets it"). Blind rungs stay pickable WITHIN a model — a
grey pick is a directive — but never survive a switch. The cold-catalog
hold applies: while the destination provider's probe has not answered,
the pick is held, not reset on a guess.

**Off is a level, Default is the absence of one.** "" sends no parameter;
"off"/"none" asks the server to disable thinking. They are distinct options
and never conflated.

**Errors surface.** When a server rejects a sent level (modern llama.cpp
400s with its supported list), YAAH shows the server's text — the picker's
colors are advisory, the server's verdict is final.

## Considered options

- **Three trust tiers (detected / curated / blind)** — rejected for UI
  simplicity: the curated table ships in the build and is as trustworthy
  as the sender code, so it earns the same green as detection.
- **Reset-to-Default vs keep-grey-on-model-switch** — the user chose
  reset-by-confirmation: a pick survives only when the new model CONFIRMS
  it (server caps or curated table); a blind-rung pick drops to Default,
  so silent retention of unconfirmed picks contradicts "a pick is a
  directive" and re-introduces the invisible-state problem this feature
  exists to fix.
- **Budget mapping (Off/low → reasoning_budget_tokens) in this feature** —
  deferred to a separate issue: llama.cpp maintainers are still debating
  preset ladders for models not trained on effort levels, and the
  budget-message interaction has known quality traps.

## Consequences

- The picker becomes a trust signal, not just a menu: green = known,
  grey = directive. Color alone is never the only signal (marker + tooltip
  for accessibility); the closed control's marquee mirror carries the same
  color.
- Green must never mean "we sent it and saw no error" — old llama.cpp
  builds drop the field silently. Green means a source confirmed it.
- **Amendment (#1046):** the curated table's Known tier is scoped to the
  WIRE channel YAAH actually sends on — the OpenAI-compatible top-level
  `reasoning_effort`. A family whose native ladder lives on a different
  parameter (Anthropic's `output_config.effort`, rungs up to max) must not
  offer rungs that channel does not carry as Known: the claude row stops
  at high. A provider that advertises more (server caps, catalog efforts)
  still offers them — the amendment scopes the curated table, not
  detection.
- The scheduled-agent editor stops hardcoding low/medium/high and reuses
  the same resolution logic as the chat picker.
- Terms recorded in GLOSSARY.md under "Thought levels": Thought level,
  Known level, Blind level, Off vs Default, Level resolution.
