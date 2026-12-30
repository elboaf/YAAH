import { useEffect } from 'react'

// Shared push-to-talk answer routing for approval cards.
// Each card type has different answer vocabulary, but the event-parse/guard/subscribe
// shape is identical: subscribe to a window event, filter by callId and submitted state,
// then hand the raw answer text to a card-specific interpretation callback.
export function useVoiceAnswer(
  event: string,
  callId: string,
  submitting: boolean,
  onAnswer: (answer: string) => void
) {
  useEffect(() => {
    const onVoiceAnswer = (e: Event) => {
      // #1456 review round 4: the round router may carry the resolved
      // PAIR as an object (roundHit: {row, label}) instead of a bare
      // answer string; the callback receives the pair serialized as
      // "row:<n>|label:<text>" so the card can pin the row directly.
      const d = ((e as CustomEvent<{ callId: string; answer?: string; roundHit?: { row: number; label: string } }>).detail ?? {}) as {
        callId?: string; answer?: string; roundHit?: { row: number; label: string }
      }
      if (d.callId !== callId || submitting) return
      if (d.roundHit) {
        onAnswer(`row:${d.roundHit.row}|label:${d.roundHit.label}`)
        return
      }
      if (!d.answer) return
      onAnswer(d.answer)
    }
    window.addEventListener(event, onVoiceAnswer)
    return () => window.removeEventListener(event, onVoiceAnswer)
  }, [event, callId, submitting, onAnswer])
}
