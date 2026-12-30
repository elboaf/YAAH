import { useEffect } from 'react'

// Shared push-to-talk answer routing for approval cards.
// Each card type has different answer vocabulary, but the event-parse/guard/subscribe
// shape is identical: subscribe to a window event, filter by callId and submitted state,
// then hand the raw answer text to a card-specific interpretation callback.
export function useVoiceAnswer(
  event: string,
  callId: string,
  submitting: boolean,
  onAnswer: (answer: string, detail?: { roundIdx?: number }) => void
) {
  useEffect(() => {
    const onVoiceAnswer = (e: Event) => {
      const d = ((e as CustomEvent<{ callId: string; answer: string; roundIdx?: number }>).detail ?? {}) as {
        callId?: string; answer?: string; roundIdx?: number
      }
      if (d.callId !== callId || !d.answer || submitting) return
      onAnswer(d.answer, { roundIdx: d.roundIdx })
    }
    window.addEventListener(event, onVoiceAnswer)
    return () => window.removeEventListener(event, onVoiceAnswer)
  }, [event, callId, submitting, onAnswer])
}
