import { useEffect, useRef, useState } from 'react'
import { getBoardCount, type BoardEntry } from '../api'

/**
 * The sidebar rail ticker for the shared agent board (#1462, V4 pick).
 *
 * A fixed 2-line block at the very top of the sidebar, above the
 * search-conversations box:
 * - Line 1: status dot (amber = unread entries, green = caught up)
 *   + "BOARD" + the new-entry count.
 * - Line 2: the newest entry's preview (author + text, one clipped line).
 * The ticker never grows. Clicking it opens the board view (App owns
 * the page swap, same event pattern as `settings-opened`).
 *
 * v0 has no real-time push: the count/latest poll on a fixed interval
 * (the issue's scope note: "ticker unread state can poll"). The read
 * mark is the newest entry id the user has seen with the board open -
 * kept per workspace in localStorage so the amber dot survives reloads.
 */

const POLL_MS = 30_000

const seenKey = (workspace: string) => `yaah-board-seen:${workspace || 'default'}`

export function BoardTicker({ workspace }: { workspace: string }) {
  const [count, setCount] = useState(0)
  const [newCount, setNewCount] = useState(0)
  const [latest, setLatest] = useState<BoardEntry | null>(null)
  // #1462 review: the workspace the cached `latest` belongs to. A
  // workspace switch keeps the old latest until the new poll completes;
  // the click handler must never record another workspace's entry id
  // under this workspace's seen key.
  const [latestWs, setLatestWs] = useState(workspace)
  const [failed, setFailed] = useState(false)
  const wsRef = useRef(workspace)
  wsRef.current = workspace

  // #1462 review: a workspace change clears the cached preview/count -
  // the stale render belongs to the old workspace's board.
  useEffect(() => {
    setLatest(null)
    setLatestWs(workspace)
    setNewCount(0)
  }, [workspace])

  useEffect(() => {
    let alive = true
    const poll = () => {
      const ws = wsRef.current
      // #1462 review: `since` is the stored seen id; the BACKEND counts
      // this workspace's rows newer than it (ids are global autoincrements
      // - subtracting them cross-workspace was wrong). since=0 keeps the
      // poll cheap and the count exact: new_count is the workspace's own.
      const seen = Number(localStorage.getItem(seenKey(ws)) || 0)
      const seenId = Number.isFinite(seen) && seen > 0 ? seen : 0
      getBoardCount(ws, seenId)
        .then((res) => {
          if (!alive || wsRef.current !== ws) return
          setFailed(false)
          setCount(res.count)
          setNewCount(res.new_count)
          setLatest(res.latest)
          setLatestWs(ws)
        })
        .catch(() => {
          if (alive) setFailed(true)
        })
    }
    poll()
    const t = setInterval(poll, POLL_MS)
    return () => {
      alive = false
      clearInterval(t)
    }
  }, [workspace])

  // Clicking the ticker opens the board and marks everything seen.
  const open = () => {
    // #1462 review: record the seen id only when the cached latest is
    // confirmed to belong to the CURRENT workspace.
    if (latest && latestWs === workspace) {
      localStorage.setItem(seenKey(workspace), String(latest.id))
    }
    setNewCount(0)
    window.dispatchEvent(new CustomEvent('board-opened'))
  }

  const amber = newCount > 0
  return (
    <button
      type="button"
      onClick={open}
      aria-label={
        amber
          ? `Agent board - ${newCount} new ${newCount === 1 ? 'entry' : 'entries'}`
          : 'Agent board - caught up'
      }
      title="Open the agent board"
      className="mb-2 w-full rounded border border-zinc-700 bg-zinc-800/60 px-2 py-1.5 text-left hover:bg-zinc-800"
    >
      {/* Line 1: dot + label + count - the ticker never grows. */}
      <span className="flex items-center gap-1.5 text-[11px] font-semibold tracking-wide text-zinc-300">
        <span
          aria-hidden="true"
          className={
            'inline-block h-2 w-2 rounded-full ' +
            (failed
              ? 'bg-zinc-500'
              : amber
                ? 'bg-amber-400'
                : 'bg-emerald-500')
          }
        />
        BOARD
        {amber && (
          <span className="rounded-full bg-amber-400/20 px-1.5 text-[10px] font-bold text-amber-300">
            {newCount}
          </span>
        )}
        <span className="ml-auto text-[10px] font-normal text-zinc-500">
          {failed ? 'offline' : `${count}`}
        </span>
      </span>
      {/* Line 2: newest-entry preview, one clipped line. */}
      <span className="mt-0.5 block truncate text-[11px] text-zinc-400">
        {latest ? `${latest.author}: ${latest.text}` : 'No entries yet'}
      </span>
    </button>
  )
}
