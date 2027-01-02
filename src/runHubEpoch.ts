// #1375 review round 1: a hub-reconnect epoch signal for components that
// must re-sync state WITHOUT being a reconciler themselves.
//
// runHub's own reconcileCallbacks (hubOnReconnect) exist for the hub's
// wake/reconcile contract - RunHubMirror and the send path ride those.
// The sidebar's parked-background-chat restore (ConversationList) needs
// the same "the socket came back" moment but only to re-read tape
// registrations; registering there would join the wake-settle ordering
// the reconcile callbacks carry. This module keeps that separation: a
// monotonically increasing epoch bumped on every (re)connect, consumed
// through a plain useEffect dependency.

import { useEffect, useState } from 'react'
import { hubOnAck } from './runHub'
import type { RunHubAckFrame } from './runHub'

let epoch = 0

/** Bump the epoch. Called by runHub when the socket (re)opens. */
export function noteHubEpochBump(): void {
  epoch += 1
  for (const fn of [...listeners]) {
    try {
      fn()
    } catch {
      // one bad listener must not block the others
    }
  }
}

const listeners = new Set<() => void>()

/** Subscribe to epoch bumps (returns an unsubscribe). */
export function onHubEpochBump(fn: () => void): () => void {
  listeners.add(fn)
  return () => listeners.delete(fn)
}

/** The current epoch value (for non-hook callers). */
export function hubEpochValue(): number {
  return epoch
}

/** React hook: the hub epoch as reactive state. A component holding it
 *  re-runs its effects whenever the hub socket (re)connects.
 *
 *  The bump source is registered LAZILY (inside the effect, not at module
 *  top level): the 'subscribed' ack is the server's own proof the
 *  subscription landed - it fires on the first connect AND on every
 *  re-subscribe after a reconnect, which is exactly the moment a
 *  background restore should re-run. A top-level registration would run
 *  hubOnAck() at import time, breaking every test that partial-mocks
 *  './runHub' (the mock lacks the export; the import throws and the
 *  broken mock leaks into the rest of the file). The epoch only matters
 *  to mounted components, so the lazy registration preserves the
 *  behavior: ConversationList (the only consumer) mounts for the whole
 *  app lifetime, so the epoch still bumps on every reconnect. */
export function useHubEpoch(): number {
  const [value, setValue] = useState(epoch)
  useEffect(() => {
    const offBump = onHubEpochBump(() => setValue(epoch))
    const offAck = hubOnAck((frame: RunHubAckFrame) => {
      if (frame.type === 'subscribed') noteHubEpochBump()
    })
    return () => {
      offBump()
      offAck()
    }
  }, [])
  return value
}