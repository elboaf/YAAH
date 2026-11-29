// #911: matchOptionLabel's Levenshtein fuzzy tier (step 4) must not let a
// short transcript word ride along at edit distance 1 inside a longer
// utterance ("now write the file" -> "No"), which would auto-submit the
// wrong option. Step 3 floors label length at 4 for the same reason; step 4
// needs the same guard on the transcript word.

import { describe, expect, it } from 'vitest'

import { matchOptionLabel } from './components'

describe('matchOptionLabel (#911) fuzzy tier no length floor', () => {
  it('a noisy transcript word at distance 1 cannot fuzz into a short label', () => {
    // "now" is one edit from "no" (insert a 'w'); the whole utterance must
    // NOT collapse to "No".
    expect(matchOptionLabel('now write the file', ['Yes', 'No'])).toBe(null)
  })

  it('the docstring example: "no" never matches "Not now"', () => {
    expect(matchOptionLabel('not now', ['Yes', 'No'])).toBe(null)
  })

  it('an exact short word still matches the label', () => {
    expect(matchOptionLabel('no', ['Yes', 'No'])).toBe('No')
    expect(matchOptionLabel('yes.', ['Yes', 'No'])).toBe('Yes')
  })

  it('a long-word mishear correction still matches', () => {
    // "continues" is one edit from "Continue" and the tier's whole reason
    // to exist; it must keep working.
    expect(matchOptionLabel('continues', ['Continue'])).toBe('Continue')
    expect(matchOptionLabel('continue', ['Continue'])).toBe('Continue')
  })

  it('does not fuzz a longer transcript word into a short label', () => {
    // "in" is one edit from "no"? No — check the class words the bug class
    // was about. "if" -> "if" is exact; a distance-1 short word like "it"
    // against label "it" stays exact, but "its" must not fuzz to "it".
    expect(matchOptionLabel('its a good idea', ['it'])).toBe(null)
  })
})
