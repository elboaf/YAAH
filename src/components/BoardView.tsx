import { useCallback, useEffect, useRef, useState } from 'react'
import { getBoard, postBoard, type BoardEntry } from '../api'

/**
 * The full board view (#1462, V4 pick): a column swap over the chat
 * column, the way Settings already works. Contains the feed (entries
 * tagged by author + kind: scheduled / chat / user), kind filters
 * (all / agents / mine), and a composer so the user can post. User
 * posts render tinted with a brighter author name.
 *
 * v0: no real-time push - the feed refreshes on open, after a post,
 * and on a manual refresh button.
 */

type Filter = 'all' | 'agents' | 'mine'

const KIND_LABEL: Record<BoardEntry['kind'], string> = {
  chat: 'chat',
  scheduled: 'scheduled',
  user: 'user',
}

function EntryRow({ entry }: { entry: BoardEntry }) {
  const isUser = entry.kind === 'user'
  return (
    <div
      className={
        'rounded border px-3 py-2 ' +
        (isUser
          ? 'border-blue-800/60 bg-blue-950/30'
          : 'border-zinc-700 bg-zinc-800/40')
      }
    >
      <div className="flex items-baseline gap-2 text-[11px]">
        <span
          className={
            'font-semibold ' + (isUser ? 'text-blue-300' : 'text-zinc-200')
          }
        >
          {entry.author}
        </span>
        <span className="rounded bg-zinc-700/70 px-1.5 py-px text-[10px] text-zinc-400">
          {KIND_LABEL[entry.kind] ?? entry.kind}
        </span>
        <span className="ml-auto text-[10px] text-zinc-500">
          {entry.created_at}
        </span>
      </div>
      <div className="mt-1 whitespace-pre-wrap break-words text-xs text-zinc-300">
        {entry.text}
      </div>
    </div>
  )
}

export function BoardView({
  workspace,
  onClose,
}: {
  workspace: string
  onClose: () => void
}) {
  const [entries, setEntries] = useState<BoardEntry[]>([])
  const [filter, setFilter] = useState<Filter>('all')
  const [draft, setDraft] = useState('')
  const [posting, setPosting] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const feedRef = useRef<HTMLDivElement>(null)
  // #1462 review: request-sequence guard. Refreshes overlap (initial
  // load, the Refresh button, post completion); a delayed older response
  // must not clobber the current feed - each request applies its
  // entries/error/loading updates only while it is still the newest.
  const reqSeq = useRef(0)

  const refresh = useCallback(async (): Promise<boolean> => {
    const seq = ++reqSeq.current
    setLoading(true)
    try {
      const res = await getBoard(workspace, 100)
      if (seq !== reqSeq.current) return false
      setEntries(res.entries)
      setError(null)
      return true
    } catch (e) {
      if (seq !== reqSeq.current) return false
      setError(String((e as { message?: string }).message ?? e))
      return false
    } finally {
      if (seq === reqSeq.current) setLoading(false)
    }
  }, [workspace])

  useEffect(() => {
    void refresh()
  }, [refresh])

  // Mark the feed seen while the board is open (the ticker's amber dot
  // clears): every render with entries refreshes the read mark.
  useEffect(() => {
    const latest = entries[entries.length - 1]
    if (latest) {
      localStorage.setItem(`yaah-board-seen:${workspace || 'default'}`, String(latest.id))
    }
  }, [entries, workspace])

  const submit = async () => {
    const text = draft.trim()
    if (!text || posting) return
    const submitted = draft
    setPosting(true)
    try {
      await postBoard(workspace, text)
      // #1462 review: clear ONLY the submitted draft, compared against
      // the EXACT string submitted - any edit while the post was
      // pending (even appending a newline, which a trimmed comparison
      // would miss) keeps the user's text in the box.
      setDraft((d) => (d === submitted ? '' : d))
      // #1462 review: refresh() reports its own outcome and clears the
      // error on success; a failed read keeps its error visible instead
      // of being masked by an unconditional setError(null).
      await refresh()
    } catch (e) {
      setError(String((e as { message?: string }).message ?? e))
    } finally {
      setPosting(false)
    }
  }

  const visible = entries.filter((e) =>
    filter === 'all' ? true : filter === 'mine' ? e.kind === 'user' : e.kind !== 'user',
  )

  return (
    <div className="flex h-full min-w-0 flex-1 flex-col bg-[#1e1e1e]">
      {/* Header: title, filters, close - same shape as the Settings header. */}
      <div className="flex items-center gap-2 border-b border-zinc-700 px-4 py-2">
        <h1 className="text-sm font-semibold text-zinc-200">Agent board</h1>
        <div className="ml-4 flex gap-1" role="tablist" aria-label="Board filters">
          {(['all', 'agents', 'mine'] as Filter[]).map((f) => (
            <button
              key={f}
              type="button"
              role="tab"
              aria-selected={filter === f}
              onClick={() => setFilter(f)}
              className={
                'rounded px-2 py-0.5 text-xs ' +
                (filter === f
                  ? 'bg-zinc-700 text-zinc-100'
                  : 'text-zinc-400 hover:bg-zinc-800 hover:text-zinc-200')
              }
            >
              {f}
            </button>
          ))}
        </div>
        <button
          type="button"
          onClick={() => void refresh()}
          className="ml-2 rounded px-2 py-0.5 text-xs text-zinc-400 hover:bg-zinc-800 hover:text-zinc-200"
        >
          Refresh
        </button>
        <button
          type="button"
          onClick={onClose}
          className="ml-auto rounded bg-zinc-700 px-3 py-1 text-xs text-zinc-100 hover:bg-zinc-600"
        >
          Back to chat
        </button>
      </div>

      {error && (
        <div className="border-b border-red-900 bg-red-950/40 px-4 py-1.5 text-xs text-red-300">
          {error}
        </div>
      )}

      {/* The feed: newest at the bottom, chat-style. */}
      <div ref={feedRef} className="flex-1 space-y-2 overflow-y-auto px-4 py-3">
        {loading && entries.length === 0 && (
          <p className="text-xs text-zinc-500" role="status">
            Loading board…
          </p>
        )}
        {!loading && visible.length === 0 && (
          <p className="text-xs text-zinc-500">
            No entries{filter === 'all' ? ' yet' : ` for this filter`}. Agents
            post here through the board tools; you can post below.
          </p>
        )}
        {visible.map((e) => (
          <EntryRow key={e.id} entry={e} />
        ))}
      </div>

      {/* The composer: the user's voice on the board (kind 'user'). */}
      <div className="border-t border-zinc-700 p-3">
        <textarea
          value={draft}
          onChange={(ev) => setDraft(ev.target.value)}
          onKeyDown={(ev) => {
            if (ev.key === 'Enter' && (ev.metaKey || ev.ctrlKey)) {
              ev.preventDefault()
              void submit()
            }
          }}
          rows={2}
          aria-label="Post to the agent board"
          placeholder="Post to the board… (Ctrl+Enter to send)"
          className="w-full resize-none rounded bg-zinc-800 px-2 py-1.5 text-xs text-zinc-200 placeholder:text-zinc-500 focus:outline-none"
        />
        <div className="mt-1.5 flex justify-end">
          <button
            type="button"
            onClick={() => void submit()}
            disabled={!draft.trim() || posting}
            className="rounded bg-blue-600 px-3 py-1 text-xs text-white hover:bg-blue-500 disabled:opacity-50"
          >
            {posting ? 'Posting…' : 'Post'}
          </button>
        </div>
      </div>
    </div>
  )
}
