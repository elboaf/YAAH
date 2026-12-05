/**
 * Thought-level resolution (#1027, ADR 0029): server caps > curated
 * table > blind ladder.
 *
 * The first source that knows the model wins; sources never merge.
 *  1. Server caps — llama.cpp /props detection, surfaced by the backend
 *     as `detected_effort_levels` on the model_info entry (and, for
 *     hosted providers like OpenRouter, the catalog's advertised
 *     `reasoning_efforts`). Known tier.
 *  2. Curated table — shipped IN THE BUILD (never local config), keyed
 *     by model-family regex. Known tier: it rides the build exactly
 *     like the code that sends the parameter.
 *  3. Blind ladder — offered when neither source knows the model.
 *     Blind tier: grey rungs, pickable, but a directive, not a
 *     guarantee.
 *
 * Off is a level ("off" asks the server to disable thinking); Default
 * ("") is the absence of a level and is never part of a resolved list.
 */

/** A model_info entry as the /models probe returns it (src/api.ts). */
export interface ThoughtLevelSource {
  id: string
  reasoning_efforts: string[]
  supports_reasoning: boolean
  detected_effort_levels?: string[] | null
}

export type ThoughtLevelTier = 'known' | 'blind'

export interface ResolvedThoughtLevels {
  /** Resolved levels, in the source's own order. Never contains "". */
  levels: string[]
  tier: ThoughtLevelTier
}

/** The blind ladder: Default, Off, minimal, low, medium, high, xhigh
 *  (ADR 0029). "Default" itself is rendered separately — this list is
 *  the pickable rungs below it.
 *
 *  A blind rung is NOT a confirmation: on a model switch a pick that
 *  only the blind ladder carries resets to Default (issue #1027's
 *  acceptance criterion — "switching to a model that does not confirm
 *  the picked level resets it"). Confirmed membership is therefore
 *  checked against the SERVER-CAPS/CURATED-TABLE list, never this. */
export const BLIND_LADDER = ['off', 'minimal', 'low', 'medium', 'high', 'xhigh'] as const

/** #1027 (ADR 0029): curated per-model-family ladders, shipped in the
 *  build. Keys are matched against the model id (case-insensitive).
 *  Most ladders start with "off" — disabling thinking is a level by
 *  definition for local/reasoning templates. A hosted API whose contract
 *  does not list "off" (o3-mini) omits it. Extend, don't reorder: the
 *  composer renders in this order (lowest to highest, matching
 *  llama.cpp's own convention). */
export const CURATED_TABLE: Record<string, string[]> = {
  qwen: ['off', 'low', 'medium', 'xhigh'],
  'gpt-oss': ['off', 'minimal', 'low', 'medium', 'high'],
  // #1046: Claude's ladder stops at HIGH. Anthropic's own effort ladder
  // (low..max) rides a DIFFERENT wire channel (output_config.effort);
  // YAAH's only channel is the OpenAI-compatible top-level reasoning_effort,
  // whose documented claude values are minimal/low/medium/high. The o3-mini
  // row below states the rule: a curated rung must match what the wire
  // accepts - "max"/"xhigh" here were a green, confirmed-looking pick that
  // 400s every turn on OpenAI-compatible claude routing. A provider that
  // advertises more (server caps / catalog efforts) still offers them.
  claude: ['off', 'low', 'medium', 'high'],
  openai: ['off', 'minimal', 'low', 'medium', 'high'],
  // o3-mini documents only low/medium/high (openai.com/index/openai-o3-mini)
  // — no "minimal", and OpenAI's API reference does not list "off"/"none"
  // for it either (an OpenAI-compatible endpoint enforcing that contract
  // may reject it). A more specific family MUST win over the generic one.
  'o3-mini': ['low', 'medium', 'high'],
  gemini: ['off', 'low', 'medium', 'high'],
  'deepseek-r1': ['off', 'low', 'medium', 'high'],
}

/** Family regexes, applied to the model id in order — FIRST match wins,
 *  so specific families precede the generic OpenAI ladder. Anthropic's
 *  own hosted Claude ids arrive as "claude-*"; OpenRouter-style ids
 *  arrive as "anthropic/claude-*". OpenAI's reasoning models are gpt-*
 *  and the o-series (o1, o3, o4-mini). */
const FAMILY_PATTERNS: Array<[RegExp, string]> = [
  [/qwen/i, 'qwen'],
  [/gpt-oss/i, 'gpt-oss'],
  [/claude/i, 'claude'],
  [/o3-mini/i, 'o3-mini'],
  [/^(openai\/)?(gpt-|o[1-9])/i, 'openai'],
  [/gemini|gemma/i, 'gemini'],
  [/deepseek-r1/i, 'deepseek-r1'],
]

const clean = (levels: string[]): string[] =>
  Array.from(new Set(levels.filter((v) => typeof v === 'string' && v && v !== '')))

/** Resolve the thought levels for one model against its provider
 *  catalog entries. `sources` are the model_info entries for the
 *  resolved model (usually one); the first source that knows the model
 *  wins. */
export function resolveThoughtLevels(sources: ThoughtLevelSource[]): ResolvedThoughtLevels {
  for (const source of sources) {
    // Source 1a: server-detected caps (llama.cpp /props).
    if (source.detected_effort_levels && source.detected_effort_levels.length > 0) {
      return { levels: clean(source.detected_effort_levels), tier: 'known' }
    }
    // Source 1b: catalog-advertised efforts (OpenRouter publishes them).
    if (source.reasoning_efforts && source.reasoning_efforts.length > 0) {
      return { levels: clean(source.reasoning_efforts), tier: 'known' }
    }
  }
  // Source 2: the curated table, keyed by model family.
  const id = sources[0]?.id ?? ''
  for (const [pattern, family] of FAMILY_PATTERNS) {
    if (pattern.test(id)) {
      return { levels: [...CURATED_TABLE[family]], tier: 'known' }
    }
  }
  // Source 3: the blind ladder.
  return { levels: [...BLIND_LADDER], tier: 'blind' }
}

/** Where a stored (or freshly picked) level sits for the current model:
 *  'default' = "" (no level), 'known' = green, 'blind' = grey pickable
 *  rung, 'unconfirmed' = not in the resolved list at all (the model
 *  switch reset rule drops these to Default). */
export type LevelPlacement = 'default' | 'known' | 'blind' | 'unconfirmed'

export function thoughtLevelTier(
  resolved: ResolvedThoughtLevels,
  level: string,
): LevelPlacement {
  if (!level) return 'default'
  if (!resolved.levels.includes(level)) return 'unconfirmed'
  return resolved.tier
}
