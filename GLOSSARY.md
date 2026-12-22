# YAAH

An agent harness where multiple chats and sub-agents can work in the
same workspace. The vocabulary below is the direct world (ADR-0017):
runs execute directly in the workspace's checkout — one tree, no
isolation machinery.

## Language

### Workspace

**Workspace checkout**:
The workspace's one git checkout, exactly as the human opened it. Every
run, chat, and sub-agent works directly in it; there is no second tree,
no per-chat copy, and no tree agents are forbidden to touch. Concurrent
writers on one checkout can clobber each other's uncommitted edits —
a risk accepted with eyes open (ADR-0017).
_Avoid_: primary worktree, main tree, chat worktree (isolation-era
terms, dead with ADR-0010)

**Branch switch**:
A plain `git checkout` of the workspace, on the user's request, via the
`branch_select` tool. Git's own refusals are the guard (uncommitted
changes that would be clobbered, unknown branch, a branch checked out
in another worktree); the branch is created first when asked. Nothing
is stored: no per-chat branch identity, no pin, no origin.
_Avoid_: branch selector, branch pin (stored per-chat value, removed
with ADR-0010); "switches the branch for every chat" (there is one
checkout and it belongs to no chat)

**Remote workspace**:
A workspace whose tree lives on another host — a second YAAH instance
reached through its exec channel (`remote:<host>:<path>`). Everything
about the chat is local except the tree: workspace tools execute
there (#305).
_Avoid_: treating it as metadata-only; assuming the repo exists on the
client; hiding features instead of stating where they run

**Host offline**:
The explicit state a remote workspace’s git surfaces show when the host
cannot be reached over the channel (#333) — rendered as its own chip,
never read as data (a missing repo is data; unreachability is not).
_Avoid_: silent absence; conflating a non-repo workspace with an
unreachable host

### Sidebar

**Pinned chat**:
A chat the user parked mid-job and means to return to. Pinning reorders
only: the chat floats above unpinned chats but below agent chats within
its workspace group. The user sets and clears pins freely; the agent
living in a chat may pin that chat, and may unpin it only after the
user confirms the chat's actual job is plainly complete — a finished
run is not a finished job.
_Avoid_: pinned scope (per-chat model/effort selection); the agent-chat
precedence (that's chat_type, not a pin); branch pin (removed with
ADR-0010); star (the independent favorite marker)

**Starred chat**:
A user-only favorite marker on a chat. A star changes nothing about
ordering, visibility, or behavior — it marks the row so the user can
find it again. Agents never set or clear stars; the user alone
controls them.
_Avoid_: using star as an ordering signal; agent-written stars

### Conversation history

**Conversation transcript**:
The ordered, user-reviewable record of a conversation, including persisted messages and tool activity. It is preserved independently of model context.
_Avoid_: unqualified history when the transcript or model context is meant

**Model context**:
The system instructions and selected/replayed conversation content sent to the model for a particular call. It may be smaller than the transcript.
_Avoid_: transcript

**Prompt summary**:
A bounded, cumulative summary of transcript messages used in place of an older prefix in future model context. It does not replace or edit transcript messages.
_Avoid_: compacted history, replacement transcript

**Fold**:
Compressing the oldest rounds of a conversation's history into one stored prompt summary, so the model sees the summary plus the most recent rounds instead of the full transcript. A fold updates only the conversation row; message rows are never edited.
_Avoid_: compaction (the removed pre-ADR-0020 feature had a different trigger model); deleting or trimming transcript rows

**Round**:
An assistant message plus the rows that follow it (its tool results and follow-up turns) until the next assistant message. The fold's atomic unit: a cut always lands on a round boundary, so a folded prompt never straddles a tool pair.
_Avoid_: turn (a user message plus its rounds is a turn); message

**Watermark**:
The id of the newest folded row. Replay injects the prompt summary and skips rows at or before the watermark; transcript review, export, and search still read every original row.
_Avoid_: cut point, boundary

**Calibrated estimate**:
A local token estimate of a prompt scaled by a per-conversation ratio measured from real provider usage (`usage.prompt_tokens` divided by the same prompt's local estimate). The fold's trigger fires on measured real tokens, so its cut must spend calibrated estimates, never raw character-based guesses. Unmeasured conversations use a conservative default ratio that over-estimates, so a fold fires early and never late; the ratio is discarded when the conversation's model changes.
_Avoid_: raw estimate, chars-per-token count

### Retrieval

**Conversation search**:
FTS5 keyword retrieval over the conversation transcript store. The
human searches across all workspaces from the UI; an agent searches its
current workspace plus any configured related workspaces; sub-agents stay
pinned to their own conversation. Results label their kind — chat text,
tool activity, sub-agent transcripts — so humans can separate them.
_Avoid_: RAG (acronym jargon; say what is searched); conflating the
human reach with the agent reach

**Related workspaces**:
The configured set of other workspaces whose conversations an agent's
search may additionally see — for projects whose applications interact
even though their codebases are separate.
_Avoid_: global agent search (agent reach is always explicit)

### Model scoping

**Model scope**:
What model (and routing provider) a chat, draft, or agent runs on: a stored value that must be COMPLETE (`provider::model`) or EMPTY (follow the global default). A complete scope is self-describing — the row names the provider that hosts its model, so later changes to the default cannot re-route it (#132).
_Avoid_: half-scope; "the model follows the sidebar" (the sidebar has no model picker)

**Bare id**:
A model id stored or sent WITHOUT its provider (`llama-3.3-70b`, not `groq::llama-3.3-70b`). Storage never writes this shape (qualify at write; boot repair fixes legacy rows); the resolver's bare branch is back-compat only and routes through the ambient active provider.
_Avoid_: storing bare ids; treating bare as a legal stored scope

**Default model**:
The global default for NEW chats and for scopes that are empty — the active provider plus its remembered model. Its only writer is the composer rail (#685): a pick in a fresh draft or a normal chat sets that chat's scope AND moves the default (lockstep); agent chats are exempt — their picks write through to the owning agent only. Changing it must never affect a chat whose scope is complete.
_Avoid_: "current model" (which chats read as their own scope); "sidebar default" (the sidebar picker was removed — the composer rail is the sole default writer)

**Default effort**:
The global default thought level for new chats (config `reasoning_effort`), written by the same lockstep rule as the Default model: an effort pick in a draft or normal chat is also the default effort; agent-chat picks are exempt. Existing chats keep their pinned effort.
_Avoid_: setting it from the sidebar (the strip picker was removed with #685)

**Thought level** (#1027, ADR 0029):
One `reasoning_effort` rung offered to a model. Two trust tiers: KNOWN levels — confirmed by the server (llama.cpp `/props` chat-template caps) or by the curated per-model table shipped in the build — render plain; BLIND levels — the fallback ladder when neither source knows the model — render grey with a "?" marker and stay pickable (a grey pick is a directive, not a guarantee). Off is a level ("off" asks the server to disable thinking); Default ("") is the absence of a level and is never part of a resolved list. Resolution order: server caps > curated table > blind ladder — first source that knows the model wins; sources never merge.
_Avoid_: "effort level" as a third word for the same thing in prose (the wire field is `reasoning_effort`; the UI concept is the thought level); conflating Off with Default

**Thought-level resolution** (#1027, ADR 0029):
The chain that decides which levels a model gets: 1. server caps — `GET {server root}/props` (a terminal `/v1` is stripped — llama.cpp serves `/props` at the root, not under `/v1`) `chat_template_caps.reasoning_effort_levels` minus `reasoning_effort_rejected`; 2. curated table — model-family regexes (Qwen, gpt-oss, Claude, OpenAI, Gemini, DeepSeek-R1), shipped in the build, never local config; 3. blind ladder — Default, Off, minimal, low, medium, high, xhigh, on by default. A model switch resets any pick the new model does not CONFIRM — server caps or the curated table; a blind rung never confirms, so a grey pick resets on a switch even when the new model's ladder happens to carry the same rung. A server 400 on a sent level surfaces the server's text — picker colors are advisory, the server's verdict is final.
_Avoid_: merging levels across sources; treating "we sent it and saw no error" as confirmation (older llama.cpp builds drop the field silently)

**Sub-agent scope**:
Where a chat's spawn_agent delegations run: a stored value that must be COMPLETE (`provider::model`) or EMPTY ("sub-agent: auto"). Resolution: the chat's pin > the global sub-agent scope (Settings) > the chat's own model. Same rules as any Model scope — never bare, dead-provider scopes fail the spawn. (#383, ADR-0018)
_Avoid_: "sub-agent provider" (the global layer alone); routing per agent type (the frontmatter layer, removed)

### Prompt surface

**Prompt surface**:
Everything YAAH can send to the model as instructions or tool descriptions, across every runtime configuration. The complete object a prompt review must walk.
_Avoid_: "the system prompt" (names only the base), prompt text

**Base prompt**:
The instructions sent with every chat turn before conditional additions. An override replaces it wholesale — it never composes with one.
_Avoid_: default prompt; system prompt (when the base is meant)

**Conditional fragment**:
A section of the prompt included only when its trigger condition holds at assembly time.
_Avoid_: dynamic prompt, optional section

**Injected content**:
Model-context text authored outside the harness at runtime — project notes, the memory index, skill bodies — that the prompt surface carries but does not author.
_Avoid_: dynamic content; attachments (those ride messages, not the prompt)

**Auxiliary prompt**:
A one-off prompt for a model call that is not a chat turn, such as title generation.
_Avoid_: side prompt, internal prompt

**Sub-agent prompt**:
The system prompt assembled for a spawned sub-agent, composed separately from the chat base prompt.
_Avoid_: nested prompt

**Render matrix**:
The complete set of prompts the harness can assemble, enumerated across every fragment's trigger conditions; produced by the manifest harness for review and drift checks.
_Avoid_: prompt snapshots (implies byte-goldens)

**Fact bases**:
Where prompt-surface truth lives. Measured facts — sizes, section breakdowns, rendered bytes — live in the committed manifests under `backend/prompt_manifests/`, regenerated and byte-drift-guarded against the code. Orientation lives in this section and in ADR-0011. There is no hand-pinned line-number document; those rot (ADR-0011 records the deletion of the prose inventory/findings docs).
_Avoid_: `docs/research/prompt-surface-*.md` (deleted); re-deriving sizes by hand instead of reading a manifest

### Memory

**Memory**:
The per-project store of durable facts about the owner — user facts and working feedback — injected into every session's prompt. It models the owner, never workflow or project state (ADR-0009). It ships **enabled by default** (ADR-0037); the Settings toggle is an escape hatch that gates, never deletes.
_Avoid_: project memory (implies project-state storage), audit trail

**Retention test**:
The gate for saving a memory: would a fresh session, handed only the repo and the tracker, work differently for this user without it? If no, do not save.
_Avoid_: "might be useful later"

### Voice

**Spoken briefing**:
The short text the voice channel reads aloud for a completed model emission. The model authors it inside a `<say>` tag on its message; when the tag is missing or unusable, a heuristic (first/last sentence) fallback speaks instead. The briefing lives outside the conversation transcript — it is stripped from stored chat content, shipped on its own `say` wire event, and persisted on the row for reloads and export. The `spoken_line` normalization (numbers spelled out, markdown flattened, length cap) is a speak-time pass over the briefing; the raw model text is what persists.
_Avoid_: conflating the spoken briefing with the chat transcript (it is never part of it); conflating the briefing with the `spoken_line` normalization output (one is authored content, the other a TTS rendering of it); "say message" (the briefing is not a message)
The write-for-the-ear shaping (spoken numbers, letter-spelled acronyms, phonetic homographs) is Kokoro-family-only (#451): non-espeak voices get the engine-neutral pass and the written forms.

### Settings

**Settings draft**:
The unsaved working copy of a Settings section (e.g. the read-aloud draft). Controls write into the draft; the saved config is the single source of truth and changes only when Save commits the draft. Every draft write must merge into the CURRENT draft, never a snapshot captured at render time — a control whose write replays a stale snapshot silently drops edits made between the click and the commit (#1010).
_Avoid_: writing a control straight to the saved config (edits would land without Save); spreading a render-captured draft snapshot in a handler; treating the draft as authoritative after a failed Save

### Access modes

**Access mode**:
The global gate on mutating and shell tool calls: ask before changes
(default), plan mode, or full access. It is honored on EVERY path that runs
a turn — local chats, sub-agents, and remote-owned turns alike (ADR-0030);
no surface is exempt, and a surface that cannot show the approval is not a
legal host for a gated turn.
_Avoid_: treating it as a local-chat setting; "the remote path ignores it"
(that was the #1022 bug, not a policy)

**Approval card**:
The surface a gated tool call blocks on: the tool, its arguments, and
approve/deny/free-text answers. Free text denies with the text as guidance
for the model. It renders on every surface that can host a turn — the local
chat, the remote-transcript dialog, and the thin client — because a turn
parked on a card nobody can answer strands the conversation.
_Avoid_: conflating with the ask_user question card (same machinery,
different meaning: a question is not a gated action); plan-exit approval
(the plan card approves a plan and flips the mode, it does not gate one
call)

### Networking

**Remote-exec server**:
The packaged headless service (`yaah-server-setup` / the `YaahServer`
service, built from `scripts/server_entry.py`): a peer host executing
workspace tools for desktop instances, port 8765, gated by the Connect
passphrase. SERVER-SETUP.md is its manual (ADR-0028).
_Avoid_: headless host, YAAH server, server hosting (unqualified names
that collide with LAN hosting); `scripts/backend_entry.py` (that is the
desktop sidecar, not this service)

**Desktop sidecar**:
The backend process the Tauri desktop shell spawns
(`scripts/backend_entry.py`, PyInstaller-frozen by
`scripts/build_sidecar.sh`), bound to `127.0.0.1:8765`. Same app
object, different package than the remote-exec server.
_Avoid_: headless server, server binary (it is neither packaged nor
headless)

**LAN hosting**:
The desktop's thin-client feature (#988): a second listener (default
port 8766) serving the built frontend and the same API app, so a phone
or laptop browser is a live remote control of this one desktop
instance. Off by default; `YAAH_NO_HOSTING=1` forces it off for a run.
_Avoid_: unqualified "hosting"; server feature (it is desktop-only and
changes nothing about the remote-exec server); APK thin client
(superseded)

**Pairing token**:
The per-device secret LAN hosting mints after one passphrase match:
random, stored server-side in `~/.yaah/lan_sessions.json`, carried by
the browser on every call, no expiry, revoked from Settings.
_Avoid_: session cookie (it is not HTTP-session machinery); token in
config.json (sessions were moved out of the config store)

**Connect passphrase**:
The stored peer secret (`remote.passphrase`) desktop instances and
YAAH agents present to reach this machine as a host. Also LAN
hosting's fallback pairing secret when no dedicated pairing passphrase
is set; masked to `"set"` in every response served off the machine.
_Avoid_: LAN passphrase (unqualified); the pairing passphrase (that is
the dedicated `lan_hosting.pair_passphrase` override)

**Run stream**:
One run's live UI-event sequence. Every run path (interactive turns,
scheduled fires, remote-owned turns) is driven by a server-side task and
publishes to the event hub; clients read the hub, never a per-request
response stream (ADR-0036 retires the #1182 dual-path NDJSON shape).
Saved remote devices use a separate owner-scoped stream, outside the
local hub (#1183).
_Avoid_: event stream (unqualified); tape (that is the REST catch-up
buffer, not the live stream); NDJSON turn response (that was the
pre-ADR-0036 dual-path shape)

**Event hub**:
The process-local WebSocket fan-out (#1182): one `/ws` endpoint on both
listeners, per-conversation subscribe/unsubscribe, every run event
published to subscribed clients. The ONLY live-event channel (ADR-0036;
the POST turn response no longer streams). Live-tail only - a client
that missed events catches up from the tape buffer over REST; the hub
never replays.
_Avoid_: push channel (the hub is a tail surface, not a notification
channel); SSE (the surface is WebSocket); mirror (pre-ADR-0036 framing:
the hub is not additive to a POST stream, it replaced it); the event inbox
(a different primitive - the hub is a live-view fan-out, the inbox is a
durable queue of agent work; they share the word "event")

**Live mirror**:
A client that is NOT initiating a run but renders it anyway: transcript
rows, telemetry tape, the ask_user card, and status from the hub's
frames, read-only. Sending, steering, answering, and cancelling stay on
the REST routes; rows reconcile with the persisted transcript through
the existing history-load path. Under server-owned runs (ADR-0036) the
distinction softens: every client is a hub reader, and the initiator is
simply the client whose send started the run.
_Avoid_: shadow client; secondary view (the mirror is a first-class
read-only view of the same run)

**Server-owned run**:
A run whose lifecycle belongs to a backend task, not to the HTTP request
that started it (ADR-0036). A client disconnect detaches the client's
view; it never kills the run. The run ends only by completion, parking
on user input (ask_user, access-mode gate), explicit cancel, or backend
lifecycle events (shutdown, conversation deletion) - never by network
silence. Detach covers client loss, not backend loss: a backend restart
still kills detached runs.
_Avoid_: detached run (that name is taken by the spawn_detached process
registry, issue #770); background run (implies fire-and-forget; a
server-owned run has a live, reattachable audience)

**Reattach**:
A client that reconnects to a still-running server-owned run resuming
its view: catch up from the tape buffer over REST, then follow the hub
live. Driven by backend truth (the running/pending endpoints, #457):
running means follow, ended means show where the transcript ended -
there is no user choice dialog.
_Avoid_: resume (that word is taken by the interrupted-turn replay
path, `persist_user=false`); reconnect (that is the socket-level event;
reattach is what the client does with it)

### Browser control

**Interceptor**:
The third-party CLI (elboaf/Interceptor fork, browser-only build) that gives YAAH agents control of the user's real, signed-in Chrome/Brave/Edge session — open/read/act on background tabs, DOM and network reads, screenshots. Installed per-user by YAAH's pinned one-click flow (ADR-0024); shipped as a Settings → Automate section, never preinstalled. The agent drives it through the junctioned skill packs plus the baked `browser-control-setup` skill.
_Avoid_: "browser automation tool" generically (the product name is load-bearing — skills and manifest reference it); treating it as part of YAAH (it is an independent app YAAH installs and leaves alone on uninstall)

**Browser control**:
The capability YAAH ships on demand: agent-driven control of the user's real browser session, delivered as the Settings → Automate section (status chip + Install button + guided panel). Windows-only; the Linux build omits the section. Has exactly three states: not installed / installed, extension missing / ready — partial setup (extension missing) is valid, not an error.
_Avoid_: computer use (YAAH's separate, host-wide desktop-control surface — removed; browser control is scoped to the browser session only); assuming it works headless — it drives the user's real, signed-in session

**Skill junction**:
One of the three directory junctions YAAH creates post-install, linking `~/.yaah/skills` to Interceptor's installed skill packs (router / browser / research). Links, not copies — upstream updates flow through — idempotent, never overwriting a real directory, and never written into other agent runtimes' folders (`~/.claude`, `~/.agents`). Interceptor uninstalling externally dangles them; the skills loader then hides them naturally.
_Avoid_: "adopted skills" (YAAH deliberately does not run `interceptor skills adopt` — that writes into other runtimes); copying pack files (junctions, so updates propagate)

**Pinned installer manifest**:
The committed `backend/agent/interceptor_manifest.json` recording the exact release asset URL + SHA-256 YAAH will download and silently run, plus the upstream version and the Elastic License 2.0 note. The only way what YAAH installs ever changes is a deliberate, reviewable one-line bump of this file — never a live refetch. Read fresh on every status call; a hash mismatch or 404 fails the install cleanly with no side effects.
_Avoid_: "the pinned version" alone (the pin is URL + hash, not a version number); bumping the pin casually (it is the trust boundary — treat like a dependency-lock edit)

### Slot cache

**Persona**:
One cache identity: a (router, model, system prompt, tools fingerprint) combination. Bins never cross personas — a bin banked under one persona is never restored by another.
_Avoid_: "model" alone (the persona is wider than the model); prompt cache (unqualified)

**Bin**:
One saved copy of the model slot's state on the router's disk, named under its persona. Two kinds: BASE and conv.
_Avoid_: checkpoint file (implies llama.cpp's own wording); cache file

**BASE bin**:
The persona's bare system-prompt state, banked at the first message that needs it. Every NEW conversation on the persona restores it at the gate instead of re-prefilling the system prompt.
_Avoid_: base cache; system cache

**Conv bin**:
One conversation's own saved state (`conv-<id>.bin`), overwritten by the turn-end flush. A conversation that went cold restores its own last conv bin instead of re-prefilling its whole history from the BASE.
_Avoid_: session bin; chat cache

**Bank**:
To save a bin to disk after the slot holds the state worth keeping. Banking happens at the gate (BASE) or at the flush (conv); a bank that never happened leaves the next turn to re-prefill.
_Avoid_: persist (implies the database); write-back

**Turn-start gate**:
The check that runs BEFORE a turn's first model call — never mid-run — deciding what the slot must restore (the conversation's conv bin, or the persona's BASE) and warming the router child when needed.
_Avoid_: pre-turn hook; slot warmup (the gate decides; warming is one outcome)

**Turn-end flush**:
The save that runs AFTER a turn's model activity is done — the point where the conversation's conv bin is (re)banked.
_Avoid_: post-turn save (unqualified); commit

**Tools fingerprint**:
The hash of the tool schemas a call carries, folded into the BASE bin's identity. Chat templates render tools at the HEAD of the prompt, so a bin banked under a different tool set shares no usable prefix with the next turn — the fingerprint makes that bin's mismatch visible instead of silent.
_Avoid_: tool hash (the fingerprint covers schemas, not names); toolset version

### Always-on agents (#1251)

**Event inbox**:
The durable table of queued agent work: producers append events, and one
drain per agent folds that agent's pending events into a single run. Inbox
events are work, not time - they survive crashes and restarts and drain at
the next tick or on arrival (ADR-0038).
_Avoid_: message queue (that is the in-memory busy-target queue inside a
live run); event bus (there is no fan-out - one drain consumes per agent);
queue (unqualified; "the queue" means the in-memory steering queue)

**Producer**:
Anything that appends an event inbox entry: the scheduler tick (due clock
slots and run-now), the wake bridge, and LAN/API posts aimed at agent
conversations. Repo watchers are a named future producer (#1251), deferred.
_Avoid_: trigger (a source fires into the inbox; the durable record is the
event, not the trigger)

**Drain**:
The pass that folds one agent's pending inbox events into a single run:
agent prompt, standing instructions, and a source-labeled block of the
pending event payloads. Events leave the inbox only when that run
completes successfully; a failed run retries in place under the global
retry settings, up to a capped attempt count, then dead-letters.
_Avoid_: poll (the drain is a fold into one run, not a read loop); one run
per event (batching per agent per drain is the settled shape)

**Clock slot**:
A scheduled fire time on an agent. Missed slots are skipped silently and
roll forward to the next future slot - never backlogged (ADR-0038). Time,
not work.
_Avoid_: schedule (that is the recurring rule a slot is computed from);
slot cache (the llama.cpp KV-cache surface - unrelated names)

**Steering**:
A message folded into an in-flight run at a step boundary, so a running
agent sees it without being interrupted. In-memory and transient: steering
joins a run that already has a live audience and is never an inbox event.
_Avoid_: inbox event (steering never queues work awaiting a new run);
interrupt (steering is deliberately non-interrupting)

**Follow-up timer**:
A durable, one-shot row an agent creates to schedule its own return: it
waits `pending`, fires by appending exactly one event into a target
agent's inbox, and becomes `done` (or `cancelled` when pulled before
firing). Retries and dead-lettering are the inbox's job, not the
timer's. _Avoid_: clock slot (a slot is a recurring rule's next fire
time, owned by the schedule; a timer is one-shot and agent-set);
deferred question (a question parks a run waiting for an answer; a
timer parks nothing - it schedules a future run)

**Timer chain depth**:
The generation counter a timer carries: a human-initiated run creates
depth-0 timers; a run dispatched by a depth-0 timer may create
depth-1 timers, up to a maximum of 5. Bounds self-sustaining timer
chains without blocking long-horizon work. _Avoid_: recursion guard
(the guard is the depth bound, enforced by carry-through, not a
ban on timers from automation-dispatched runs)

**Timer target**:
The agent conversation a follow-up timer fires into. Defaults to the
creator's own pinned conversation; cross-agent targeting is allowed -
the event lands in the target agent's inbox and drains under the
target's profile, while the creator's pending-timer cap is charged.
_Avoid_: owner (the creator owns the timer row and its cap accounting;
the target only receives the fire)

**Parked question**:
A durable row written when any run calls `ask_user`: the question
persists as `parked` while the run's wait is live, and survives the
run's end or a process crash. It waits indefinitely - no timeout -
and resolves on answer (flip to `answered`, enqueue a resume event)
or run cancel (flip to `cancelled`). It dies with its conversation
(FK cascade). A resumed run replays the parked run's own messages -
the one place the fixed profile's fresh-context rule yields.
The durable row is local-conversation-scoped: a park on a REMOTE
turn (ask_user or exit_plan) stays in-memory only - no durable row,
no crash recovery - and the live answer path resolves it while the
run is parked (#1294 exemption ruling).
_Avoid_: deferred question (the super-issue's feature name; the
mechanic word in code and glossary is park); timeout (there is none -
indefinite wait is the settled posture)

**Resume event**:
The inbox event an answer to a parked question enqueues (source
`ask_answer`, source-ID `park:{row_id}` for dedupe): it restarts the
agent's session with the question, the answer, and the replayed
parked-run context as explicit prompt text. Drains are per-agent, so
the event carries the agent id alongside the conversation.

**Goal (agent goal column)**:
The agent row's durable `goal` text - the owner- or agent-set intent every
scheduled fire reads (#1265). Written by the editor form or the `set_goal`
tool; empty goal = goal mode inactive and the fire prompt stays exactly as
today. Independent of the conversation's `session_goal` (#844, the
per-run objective): no coupling. Changing or clearing the goal text resets
the completion flag and cancels the agent's pending timers and parked
questions with transcript notes.
_Avoid_: session_goal / goal card (that is the conversation's per-run
objective, a different column with a different job); goal mode block (the
rendered prompt text, not the stored column)

**Goal mode block**:
The delimited `<goal_mode>` block a scheduled fire of a goal-carrying agent
reads: goal text + the session todo list as progress + the four-way
decision line (act / set a timer / ask / report). Explicit prompt text -
the same pattern as the drain block - never a narrow-read widening.
_Avoid_: goal card (that is #844's conversation objective render); system
prompt section (the block rides as a tail message, keeping the frozen head
byte-stable)

**Completion**:
The `goal_completed` flag on the agent row, set by the separate
`complete_goal` tool. The agent stays scheduled: completed fires are cheap
no-op reports until a new goal is set - no auto-pause, no schedule change.
_Avoid_: pause (completion never pauses the agent); goal tool flag (there
is no flag on `set_goal` - completion is its own tool)
_Avoid_: steering (a resume starts a NEW run; steering joins a live
one); timer fire (a timer schedules future work; a resume answers
work already parked)
### Chat diagrams (#1140)

**Diagram fence**:
A fenced code block whose info string is `mermaid` (case-insensitive) in an agent chat message, drawn as a themed SVG diagram (Pele) instead of a code block. Distinct from an ordinary code fence: an incomplete or unparsable source renders as the plain code block, and a source that has drawn stays drawn (no flip-flop mid-stream). Tool results, file previews, and the composer never draw diagrams.
_Avoid_: "mermaid block" (the fence is mermaid; the renderer is Pele); diagram card (there is no card - it is the message body)

**Sanitize-then-insert**:
The one documented exception to the chat markdown renderer's no-raw-HTML stance: a Pele render output is an SVG string built from untrusted mermaid text, so it is parsed in an inert document and verified (single `<svg>` root, no `<script>`, no `<foreignObject>`, no `on*` attributes, SVG-namespace-only elements) before its node is imported into the live DOM. Anything failing verification falls back to the plain code block.
_Avoid_: "sanitizer" alone (this verifies and rejects; it does not rewrite); dangerouslySetInnerHTML (never used - the node is imported, the string never inserted)

### Code review rounds

**Fix contract**:
The written specification every Live CodeRabbit finding is fixed from: finding, verified anchor, the bot's claim, the concrete edit, a runnable verification target, and an explicit non-scope. Seeded from the finding's embedded "Prompt for AI Agents" block when one exists (verified like any suggested diff), synthesized in the same shape when not. Shown in full in chat before the fix lands; the thread reply carries only a condensed gist. The close-out greps the actual fix against the contract, not against the plan in the agent's head.
_Avoid_: "the bot's prompt" (the block is input to the contract, not the contract); TODO note (a contract is verified and audited, not a scratch note)

**Partial round**:
The close state of a CodeRabbit review round the user stopped mid-work: worked vs deferred reported, every posted verdict stays posted, and the deferred list names what a future round picks up. The full five-item exit checklist applies only to full closes; a partial close checks criteria 1-4 against every VERIFIED finding and moves unworked groups to the deferred list instead of blocking the exit.
_Avoid_: "abandoned round" (a partial round is an artifact, not a shrug); "incomplete" (the round closed deliberately, by the user's stop)

**Probe**:
The free CodeRabbit quota check - the PR comment `@coderabbitai reviews remaining?`, which answers with the calling identity's remaining reviews without starting one. The skill's first move before any manual review trigger: the user is asked with the real number attached. Quota is per developer identity with rolling adaptive refill - never framed as a shared repo-wide slot.
_Avoid_: "rate-limit check" (the probe asks remaining, not limits); manual trigger (the probe never triggers a review)
