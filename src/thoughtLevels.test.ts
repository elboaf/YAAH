/**
 * Issue #1027 (ADR 0029): thought-level resolution — server caps >
 * curated table > blind ladder. First source that knows the model wins;
 * sources never merge.
 */
import { describe, expect, it } from 'vitest'
import {
  BLIND_LADDER,
  CURATED_TABLE,
  resolveThoughtLevels,
  thoughtLevelTier,
  type ThoughtLevelSource,
} from './thoughtLevels'

const src = (
  id: string,
  detected: string[] | null = null,
  advertised: string[] = [],
): ThoughtLevelSource => ({
  id,
  reasoning_efforts: advertised,
  supports_reasoning: advertised.length > 0,
  detected_effort_levels: detected,
})

describe('resolveThoughtLevels (#1027)', () => {
  it('server-detected levels win, all Known', () => {
    const r = resolveThoughtLevels([src('qwen3', ['off', 'low', 'medium', 'xhigh'])])
    expect(r.tier).toBe('known')
    expect(r.levels).toEqual(['off', 'low', 'medium', 'xhigh'])
  })

  it('catalog-advertised efforts (OpenRouter) are Known too', () => {
    const r = resolveThoughtLevels([src('o3', null, ['low', 'high'])])
    expect(r.tier).toBe('known')
    expect(r.levels).toEqual(['low', 'high'])
  })

  it('detected levels outrank advertised ones for the same model', () => {
    const r = resolveThoughtLevels([src('m', ['off', 'low'], ['low', 'high', 'max'])])
    expect(r.levels).toEqual(['off', 'low'])
  })

  it('the curated table knows Qwen families when no server says anything', () => {
    for (const id of ['qwen3-30b-a3b', 'Qwen/Qwen3.8-27B', 'qwen2.5-coder:7b']) {
      const r = resolveThoughtLevels([src(id)])
      expect(r.tier, id).toBe('known')
      expect(r.levels, id).toContain('off')
      expect(r.levels, id).toContain('low')
    }
  })

  it('the curated table knows gpt-oss, Claude, OpenAI, Gemini, DeepSeek-R1', () => {
    expect(resolveThoughtLevels([src('gpt-oss-20b')]).tier).toBe('known')
    expect(resolveThoughtLevels([src('claude-sonnet-4-5')]).tier).toBe('known')
    expect(resolveThoughtLevels([src('o4-mini')]).tier).toBe('known')
    expect(resolveThoughtLevels([src('gemini-2.5-pro')]).tier).toBe('known')
    expect(resolveThoughtLevels([src('deepseek-r1-distill-llama-8b')]).tier).toBe('known')
  })

  it('curated levels carry Off (except hosted APIs that reject it) but never Default', () => {
    for (const [family, levels] of Object.entries(CURATED_TABLE)) {
      expect(levels, JSON.stringify(levels)).not.toContain('')
      // o3-mini is the documented exception: OpenAI's contract lists no
      // "off"/"none" for it.
      if (family !== 'o3-mini') {
        expect(levels, family).toContain('off')
      }
    }
  })

  it('an unknown model falls to the blind ladder, tier blind', () => {
    const r = resolveThoughtLevels([src('mystery-model-7b')])
    expect(r.tier).toBe('blind')
    expect(r.levels).toEqual(BLIND_LADDER)
    // The blind ladder is pickable and includes Off, but nothing else is
    // offered beyond it (acceptance: non-ladder levels are not offered).
    expect(BLIND_LADDER).toContain('off')
  })

  it('a model with no source at all still gets the blind ladder', () => {
    const r = resolveThoughtLevels([])
    expect(r.tier).toBe('blind')
    expect(r.levels).toEqual(BLIND_LADDER)
  })

  it('empty detected list is not a claim — falls through to the next source', () => {
    const r = resolveThoughtLevels([src('qwen3', [])])
    expect(r.tier).toBe('known') // the curated table still knows Qwen
  })

  it('dedupes and keeps source order within one source', () => {
    const r = resolveThoughtLevels([src('m', ['off', 'low', 'low', 'high'])])
    expect(r.levels).toEqual(['off', 'low', 'high'])
  })
})

describe('thoughtLevelTier (#1027)', () => {
  const known = resolveThoughtLevels([src('qwen3', ['off', 'low'])])
  const blind = resolveThoughtLevels([src('mystery')])

  it('a level offered by a Known source is green', () => {
    expect(thoughtLevelTier(known, 'off')).toBe('known')
    expect(thoughtLevelTier(known, 'low')).toBe('known')
  })

  it('a blind-rung level is grey, not known', () => {
    expect(thoughtLevelTier(blind, 'high')).toBe('blind')
  })

  it('Default is neither — it is the absence of a level', () => {
    expect(thoughtLevelTier(known, '')).toBe('default')
    expect(thoughtLevelTier(blind, '')).toBe('default')
  })

  it('a stored pick outside the resolved list is unconfirmed', () => {
    expect(thoughtLevelTier(known, 'xhigh')).toBe('unconfirmed')
    expect(thoughtLevelTier(blind, 'max')).toBe('unconfirmed')
  })
})

describe('the curated table matches the ADR 0029 ladders', () => {
  it('Qwen: off/low/medium/xhigh (no "high", no "minimal")', () => {
    expect(CURATED_TABLE['qwen']).toEqual(['off', 'low', 'medium', 'xhigh'])
  })
  it('gpt-oss: off/minimal/low/medium/high', () => {
    expect(CURATED_TABLE['gpt-oss']).toEqual(['off', 'minimal', 'low', 'medium', 'high'])
  })
  it('Claude: off/low/medium/high only - the wire channel stops here (#1046)', () => {
    // Anthropic's own ladder runs to max, but on a DIFFERENT parameter
    // (output_config.effort). YAAH sends the OpenAI-compatible
    // reasoning_effort, whose documented claude values are
    // minimal/low/medium/high - offering max/xhigh as Known rungs 400s
    // every turn on OpenAI-compatible claude routing.
    expect(CURATED_TABLE['claude']).toEqual(['off', 'low', 'medium', 'high'])
  })
  it('OpenAI: off/minimal/low/medium/high', () => {
    expect(CURATED_TABLE['openai']).toEqual(['off', 'minimal', 'low', 'medium', 'high'])
  })
  it('o3-mini: low/medium/high only — no minimal, no off (#1032 review)', () => {
    // OpenAI's API reference lists neither "minimal" nor "off"/"none" for
    // o3-mini; an endpoint enforcing that contract rejects both.
    expect(CURATED_TABLE['o3-mini']).toEqual(['low', 'medium', 'high'])
    // The specific family must win over the generic OpenAI ladder.
    const r = resolveThoughtLevels([src('o3-mini')])
    expect(r.tier).toBe('known')
    expect(r.levels).toEqual(['low', 'medium', 'high'])
    // ...while the generic ladder still applies to other OpenAI models.
    expect(resolveThoughtLevels([src('gpt-4o')]).levels).toEqual(CURATED_TABLE['openai'])
  })
  it('Gemini: off/low/medium/high', () => {
    expect(CURATED_TABLE['gemini']).toEqual(['off', 'low', 'medium', 'high'])
  })
  it('DeepSeek-R1: off/low/medium/high', () => {
    expect(CURATED_TABLE['deepseek-r1']).toEqual(['off', 'low', 'medium', 'high'])
  })
})
