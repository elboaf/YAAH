import { IS_LAN_PAGE } from './lanPairGate'
import { type InterceptorInstallResult, type InterceptorStatus, type ProviderPreset, type SandboxStatus, getConfig, getInterceptorStatus, getLoraCatalog, getProviders, getSandboxStatus, installInterceptor, listAgents, probeImageProvider, setAgentRetry, transcribeStatus, ttsDownload, ttsStatus, ttsTest, ttsVoices, updateConfig } from './api'
import { type ReactNode, useCallback, useEffect, useRef, useState } from 'react'
import { isWindowsPlatform } from './update'
import { quantizeUiScale } from './jitter'
import { setKokoroShaping, useTts } from './speech'
import { setSoundsEnabled } from './NotificationSounds'
import { useAgent } from './store'
import { ChatPanel, Composer, ConfirmDialog, LanHostingSettingsCard, ModelOptions, PreviewModal, SUBAGENT_AUTO_LABEL, agentInputCls, errorMessage, useModelList } from './components'
import { SettingsCard, settingsInputCls } from './settingsShared'

export function StepBudgetSettingsCard({
  draft,
  onChange,
}: {
  draft: number | ''
  onChange: (v: number | '') => void
}) {
  return (
    <SettingsCard title="Step budget" className="w-full mb-3.5">
      <label className="block text-xs text-zinc-300">Max steps</label>
      <input
        type="number"
        min="0"
        className={`${settingsInputCls} w-32 shrink-0`}
        value={draft}
        onChange={(e) =>
          onChange(e.target.value === '' ? '' : Number(e.target.value))
        }
        aria-label="Global max steps"
        title="Steps per turn before the step-budget message fires. '' = the shipped default; 0 = unlimited."
      />
      <p className="mt-1.5 text-[10px] leading-relaxed text-zinc-600">
        Global cap for every model without its own per-model entry (Settings →
        Providers → a model row overrides this). 0 = unlimited.
      </p>
    </SettingsCard>
  )
}

/** Settings card: the Windows Sandbox toggle (issue #112). Mirrors the
 *  saved `sandbox.enabled` config flag and probes /api/sandbox/status for
 *  feature availability; when the Windows feature is missing it renders the
 *  enable command and the BIOS virtualization hint. Toggling off only flips
 *  the config flag — it never disables the Windows feature destructively. */
export function SandboxSettingsCard() {
  // Windows-only capability (the disposable VM is a Windows fact; the
  // backend sandbox module gates every path on os.name == "nt"). On other
  // platforms the whole section does not exist — not even its status fetch.
  // The guard sits BEFORE the hooks so a Linux/macOS mount never registers
  // them (an effect after a null render would still run and poll).
  if (!isWindowsPlatform()) return null

  const [enabled, setEnabled] = useState(true)
  const [status, setStatus] = useState<SandboxStatus | null>(null)

  useEffect(() => {
    getConfig()
      .then((c) => setEnabled(c.sandbox?.enabled !== false))
      .catch(() => {})
    getSandboxStatus()
      .then(setStatus)
      .catch(() => setStatus(null))
  }, [])

  const toggle = async (next: boolean) => {
    setEnabled(next)
    try {
      await updateConfig({ sandbox: { enabled: next } })
    } catch {
      setEnabled(!next)
    }
  }

  return (
    <div className="space-y-1.5">
      <label className="flex items-center gap-2 text-xs text-zinc-300">
        <input
          type="checkbox"
          className="accent-blue-600"
          checked={enabled}
          onChange={(e) => void toggle(e.target.checked)}
        />
        Windows Sandbox
      </label>
      <p className="text-[10px] leading-relaxed text-zinc-600">
        Disposable Windows VMs the agent can start for live verification and isolated GUI work.
        Only you can change this from the Settings window; the agent is not given this toggle.
        Turning this off never disables the Windows feature itself.
      </p>
      {status && !status.available && (
        <div className="space-y-1 rounded   bg-amber-500/10 p-2 text-[10px] leading-relaxed text-amber-300">
          <p>
            Windows Sandbox is not enabled in Windows. Run this in an elevated PowerShell and
            reboot:
          </p>
          <code className="block font-mono text-amber-200">
            {status.enable_command ||
              "Enable-WindowsOptionalFeature -Online -FeatureName 'Containers-DisposableClientVM' -All"}
          </code>
          <p className="text-amber-300/90">
            {status.bios_hint ||
              'This also requires virtualization to be enabled in the BIOS/UEFI (Intel VT-x / AMD-V).'}
          </p>
        </div>
      )}
    </div>
  )
}

/** Settings card: the Windows-MCP integration master switch (#961).
 *  Mirrors the saved `mcp.enabled` config flag. Windows-only: the MCP
 *  surface (the sandbox GUI layer and host-side control) is a Windows
 *  capability, so on other platforms the section does not exist — the
 *  guard sits BEFORE the hooks so a Linux/macOS mount never registers
 *  them. This is a power switch, not a server-registration form: it
 *  turns the whole MCP surface off, it does not register servers. */
export function McpSettingsCard() {
  if (!isWindowsPlatform()) return null

  const [enabled, setEnabled] = useState(true)
  const [hostEnabled, setHostEnabled] = useState(false)
  // Not-loaded-yet and in-flight-save guard (the MemoryToggle pattern): a
  // slow initial GET whose response says disabled must not overwrite an
  // edit the user already made while it was in flight (#964 review).
  const [loaded, setLoaded] = useState(false)
  const [pending, setPending] = useState(false)

  useEffect(() => {
    getConfig()
      .then((c) => {
        // An edit that raced this response already won: keep the current
        // (optimistic) values, but the card is still usable from now on.
        if (!pending) {
          setEnabled(c.mcp?.enabled !== false)
          setHostEnabled(c.mcp?.host?.enabled === true)
        }
        setLoaded(true)
      })
      .catch(() => {})
    // `pending` is read once at mount: an edit cannot happen before the
    // first render, and it disables both checkboxes for the rest of the
    // flight, so no re-subscription is needed.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const toggle = async (next: boolean) => {
    if (pending) return
    setPending(true)
    setEnabled(next)
    try {
      await updateConfig({ mcp: { enabled: next } })
    } catch {
      // The PUT may have landed even though its response was lost;
      // reconcile against the persisted value instead of assuming
      // failure (#964 review, same treatment as MemoryToggle). If the
      // read also fails, fall back to the optimistic value rather than
      // asserting the opposite of what may be persisted.
      try {
        const c = await getConfig()
        setEnabled(c.mcp?.enabled !== false)
      } catch {
        setEnabled(!next)
      }
    } finally {
      setPending(false)
    }
  }

  const toggleHost = async (next: boolean) => {
    if (pending) return
    setPending(true)
    setHostEnabled(next)
    try {
      await updateConfig({ mcp: { host: { enabled: next } } })
    } catch {
      try {
        const c = await getConfig()
        setHostEnabled(c.mcp?.host?.enabled === true)
      } catch {
        setHostEnabled(!next)
      }
    } finally {
      setPending(false)
    }
  }

  return (
    <div className="space-y-1.5">
      <label className="flex items-center gap-2 text-xs text-zinc-300">
        <input
          type="checkbox"
          className="accent-blue-600"
          checked={enabled}
          disabled={!loaded || pending}
          onChange={(e) => void toggle(e.target.checked)}
        />
        Windows-MCP integration
      </label>
      <p className="text-[10px] leading-relaxed text-zinc-600">
        Lets the agent drive the Windows GUI over the windows-mcp MCP server —
        the sandbox VM's GUI layer and host-side control. Only you can change
        this from the Settings window; the agent is not given this toggle.
        Turning it off does not stop an already-running sandbox server; a
        host-control server stops on the agent's next turn (the host gate is
        rechecked when each prompt is built).
      </p>
      <label
        className={`flex items-start gap-2 text-xs ${
          enabled ? 'text-zinc-300' : 'text-zinc-600'
        }`}
      >
        <input
          type="checkbox"
          className="mt-0.5 accent-amber-500"
          checked={hostEnabled}
          disabled={!loaded || !enabled || pending}
          onChange={(e) => void toggleHost(e.target.checked)}
        />
        <span>
          Let the agent control <b>this PC's</b> desktop
          <span className="block text-[10px] leading-relaxed text-zinc-600">
            Host-side control: the agent can take screenshots of your real
            desktop, list windows, and click/type on it. Off by default; the
            user's physical input always has priority. It stays available
            until the server is stopped from the MCP host status (or the
            feature is turned off) — ending a chat turn does not stop it.
          </span>
        </span>
      </label>
    </div>
  )
}

/** Settings card: the GLOBAL persistent-memory toggle (issue #169; default
 *  ON per ADR-0037 / #1254). Enabling exposes memory_save/read/delete and the
 *  prompt block. Disabling preserves the on-disk store under ~/.yaah/memory/. */
export function MemoryToggle() {
  const [enabled, setEnabled] = useState(false)
  // Not-loaded-yet and in-flight-save guard (CodeRabbit return trip): a slow
  // initial GET must not overwrite a just-saved value, and overlapping PUTs
  // could leave the saved value different from the displayed one.
  const [loaded, setLoaded] = useState(false)
  const [pending, setPending] = useState(false)
  // Return trip #2: if the initial load fails we must NOT show OFF as if it
  // were the persisted state — keep the checkbox disabled and surface why.
  const [loadError, setLoadError] = useState(false)

  useEffect(() => {
    getConfig()
      .then((c) => {
        setEnabled(c.memory?.enabled === true)
        setLoaded(true)
        setLoadError(false)
      })
      .catch(() => {
        // Deliberately leave `loaded` false: an unchecked box here would
        // falsely read as "memory disabled" while the backend still
        // exposes memory tools.
        setLoadError(true)
      })
  }, [])

  const toggle = async (next: boolean) => {
    if (pending) return
    setPending(true)
    setEnabled(next)
    try {
      await updateConfig({ memory: { enabled: next } })
    } catch {
      // The PUT may have landed even though its response was lost; reconcile
      // against the persisted value instead of assuming failure.
      try {
        const c = await getConfig()
        setEnabled(c.memory?.enabled === true)
      } catch {
        setEnabled(!next)
      }
    } finally {
      setPending(false)
    }
  }

  if (loadError) {
    return (
      <div className="space-y-1.5">
        <label className="flex items-center gap-2 text-xs text-zinc-300">
          <input type="checkbox" className="accent-blue-600" checked={false} disabled />
          Enable persistent memory
        </label>
        <p className="text-[10px] leading-relaxed text-red-400" role="alert">
          Could not load the saved memory setting; the toggle is disabled so it cannot
          misrepresent the persisted state. Reopen Settings to retry.
        </p>
      </div>
    )
  }

  return (
    <div className="space-y-1.5">
      <label className="flex items-center gap-2 text-xs text-zinc-300">
        <input
          type="checkbox"
          className="accent-blue-600"
          checked={enabled}
          disabled={!loaded || pending}
          onChange={(e) => void toggle(e.target.checked)}
        />
        Enable persistent memory
      </label>
      <p className="text-[10px] leading-relaxed text-zinc-600">
        Lets the agent save and recall per-project facts. Memories live in ~/.yaah/memory/;
        disabling removes the tools from new turns but preserves everything on disk. Applies
        to new turns and sessions.
      </p>
    </div>
  )
}

/** Settings card: the GLOBAL scheduled-run retry preference (issue #41). */
function AgentsSettingsSection() {
  const [rc, setRc] = useState('2')
  const [rb, setRb] = useState('5')
  const [saved, setSaved] = useState(false)

  useEffect(() => {
    listAgents()
      .then((p) => {
        setRc(String(p.retry.retry_count))
        setRb(String(p.retry.retry_backoff_minutes))
      })
      .catch(() => {})
  }, [])

  const save = async () => {
    await setAgentRetry(parseInt(rc, 10) || 0, parseInt(rb, 10) || 5)
    setSaved(true)
    window.setTimeout(() => setSaved(false), 1500)
  }

  return (
    <>
      <h3 className="mb-1.5 text-xs font-semibold uppercase tracking-wide text-zinc-500">
        Scheduled agents
      </h3>
      <p className="mb-2 text-[10px] leading-relaxed text-zinc-600">
        Agents are created from the silhouette icon on each workspace in the sidebar. Failed runs
        retry with backoff, globally:
      </p>
      <div className="flex items-center gap-1.5">
        <label className="text-[10px] text-zinc-500">
          retry
          <input
            className={`ml-1 w-12 ${agentInputCls}`}
            value={rc}
            onChange={(e) => setRc(e.target.value)}
            aria-label="Retry count"
          />
        </label>
        <label className="text-[10px] text-zinc-500">
          times, backoff
          <input
            className={`ml-1 w-12 ${agentInputCls}`}
            value={rb}
            onChange={(e) => setRb(e.target.value)}
            aria-label="Backoff minutes"
          />
        </label>
        <span className="text-[10px] text-zinc-500">min</span>
        <button
          className="ml-auto rounded   px-2 py-1 text-xs text-zinc-300 hover:bg-zinc-800"
          onClick={() => void save()}
        >
          {saved ? 'Saved ✓' : 'Save'}
        </button>
      </div>
    </>
  )
}

/** Image generation (sd-server): endpoint + default size + live Test
 *  probe (SaySettingsCard precedent). Rendered in Settings -> Connect.
 *  Blank endpoint = unconfigured = no generate_image tool. */
export function ImageGenSettingsCard({
  imageGen,
  onChange,
}: {
  imageGen: { provider: string; api_base: string }
  onChange: (next: { provider: string; api_base: string }) => void
}) {
  const [testState, setTestState] = useState<'idle' | 'busy'>('idle')
  const [testResult, setTestResult] = useState<string | null>(null)
  const [testOk, setTestOk] = useState(false)
  // LoRA scan notice (#398): the backend scans when the provider is saved
  // (background, never blocking); poll briefly for its outcome so the
  // notice appears without a Settings revisit. NEVER an error path.
  const [loraNotice, setLoraNotice] = useState<string | null>(null)
  useEffect(() => {
    if (!imageGen.api_base.trim()) {
      setLoraNotice(null)
      return
    }
    let dead = false
    let tries = 0
    const tick = async () => {
      try {
        const r = await getLoraCatalog()
        if (!dead && r.notice) setLoraNotice(r.notice)
        if (!dead && !r.notice && r.count > 0) setLoraNotice(null)
      } catch {
        // catalog unavailable (old backend): silence, never an error
      }
    }
    void tick()
    const iv = window.setInterval(() => {
      tries += 1
      if (dead || tries > 12) {
        window.clearInterval(iv)
        return
      }
      void tick()
    }, 2500)
    return () => {
      dead = true
      window.clearInterval(iv)
    }
  }, [imageGen.api_base])
  const test = async () => {
    setTestState('busy')
    setTestResult(null)
    try {
      const r = await probeImageProvider(imageGen.api_base)
      setTestOk(!!r.ok)
      setTestResult(
        r.ok
          ? `ok - sd-server reachable (${(r.models ?? []).join(', ')})`
          : (r.error ?? 'unreachable'),
      )
    } catch (e) {
      setTestOk(false)
      setTestResult((e as Error).message)
    }
    setTestState('idle')
  }
  return (
    <SettingsCard title="Image generation" className="w-full mb-3.5">
      <div className="space-y-1.5">
        <div className="flex items-center gap-1.5">
          <input
            className={`${settingsInputCls} flex-1`}
            value={imageGen.api_base}
            placeholder="http://127.0.0.1:1234 (stable-diffusion.cpp server)"
            onChange={(e) => onChange({ ...imageGen, api_base: e.target.value })}
          />
          <button
            className="rounded   bg-zinc-800 px-2 py-1 font-mono text-xs text-zinc-300 hover:bg-zinc-700 disabled:opacity-50"
            disabled={testState === 'busy' || !imageGen.api_base.trim()}
            onClick={test}
          >
            {testState === 'busy' ? '…' : 'Test'}
          </button>
        </div>
        {testResult && (
          <p className={`font-mono text-[10px] ${testOk ? 'text-emerald-400' : 'text-red-400'}`}>
            {testResult}
          </p>
        )}
        {loraNotice && (
          <p className="font-mono text-[10px] text-amber-400" role="status">
            {loraNotice}
          </p>
        )}
        <p className="font-mono text-[10px] text-zinc-600">
          {imageGen.api_base.trim()
            ? 'generate_image tool is available to the agent.'
            : 'Blank = image generation off (no generate_image tool).'}
        </p>

      </div>
    </SettingsCard>
  )
}


/** A flat-settings group: a mono uppercase label above the cards it leads.
 *  Used by the SettingsView command-palette layout, where every section is
 *  stacked in one scroll (no rail, no section-switching). `match` carries
 *  the searchable text for the filter bar (group label + card titles); the
 *  group hides entirely when the filter matches neither. */
function SettingsGroup({
  title,
  match,
  filter,
  children,
}: {
  title: string
  match: string
  filter: string
  children: React.ReactNode
}) {
  const visible =
    !filter ||
    title.toLowerCase().includes(filter.toLowerCase()) ||
    match.toLowerCase().includes(filter.toLowerCase())
  if (!visible) return null
  return (
    <div className="mb-6 last:mb-0">
      <div className="mb-2.5 font-mono text-[10px] font-medium uppercase tracking-[0.12em] text-zinc-600">
        {title}
      </div>
      {children}
    </div>
  )
}

/** Pull the backend's actionable message out of a failed install call.
 *  The api() layer throws `"<status>: <raw body>"`; the install route's
 *  expected failures carry {detail: {code, message}} (hash mismatch,
 *  download failure, installer failure, slot conflict) whose message is
 *  the actionable text — prefer it, fall back to the thrown text. */
function interceptorInstallErrorMessage(e: unknown): string {
  const raw = e instanceof Error ? e.message : String(e)
  const m = /\d+: (.+)$/s.exec(raw)
  if (m) {
    try {
      const detail = (JSON.parse(m[1]) as { detail?: { code?: string; message?: string } | string })
        ?.detail
      if (typeof detail === 'string') return detail
      if (detail?.message) return `${detail.code ?? 'install failed'}: ${detail.message}`
    } catch {
      /* not the JSON error shape: show the raw text below */
    }
  }
  return raw
}

/** Browser control card (issue #635, spec #630): the Windows-only surface
 *  for the baked Interceptor capability. A status chip speaks the
 *  manager's three-state vocabulary — "not installed" / "installed,
 *  extension missing" (the remaining step is the user's: load the
 *  unpacked extension in Chrome) / "ready" — and the Install button runs
 *  the whole setup: download the pinned installer, verify its SHA-256,
 *  run it silently, junction the skill packs. Disabled while in-flight;
 *  on success the chip refreshes from the returned post-install status;
 *  on failure the actionable error is shown and the button re-arms
 *  (retry is a safe idempotent re-click). After a successful install the
 *  guided panel (t6-guided-panel, #636) opens by itself: numbered Chrome
 *  steps, the real unpacked-extension folder with a one-click copy, and
 *  a live poll of the status endpoint that runs only while the panel is
 *  visible and stops once the extension is actually detected (the CLI's
 *  own diagnosis -- never a timeout or an assumption). Ignoring or
 *  closing the panel is a valid partial-setup state; reopening works.
 *  Hidden on Linux builds: the
 *  Linux build omits the section entirely (null render). */
export function BrowserControlSettingsCard() {
  // Windows-only capability (the silent Inno Setup installer and the
  // skill junctions are Windows facts): on other platforms the whole
  // section does not exist — not even its status fetch. The guard sits
  // BEFORE the hooks so a Linux mount never registers them (an effect
  // after a null render would still run and poll); the platform cannot
  // change mid-mount, so the hook set is stable per lifetime.
  if (!isWindowsPlatform()) return null

  const [status, setStatus] = useState<InterceptorStatus | null>(null)
  const [statusFailed, setStatusFailed] = useState(false)
  const [installState, setInstallState] = useState<'idle' | 'busy'>('idle')
  const [installError, setInstallError] = useState<string | null>(null)
  const [installNote, setInstallNote] = useState<string | null>(null)
  // Guided panel (t6-guided-panel, #636): open shows the numbered Chrome
  // steps + the real extension folder + a live status poll. It opens by
  // itself right after a successful install (that is the moment the user
  // faces the one manual step) and stays dismissible -- ignoring it is a
  // valid partial-setup state, and reopening works.
  const [panelOpen, setPanelOpen] = useState(false)
  // The poll's one-shot flip: once the panel has been open (its effect
  // ran) and the status lands ready, the green confirmation line shows.
  // A mount that is already ready never shows it (the panel never ran),
  // and a manual dismissal before detection shows nothing (not ready).
  const panelWasOpenRef = useRef(false)
  const [pathCopied, setPathCopied] = useState(false)
  // Status-request generation: bumped whenever the install flow is
  // started, and captured by each status fetch. An answer from an older
  // generation (the mount GET still in flight when the user already
  // installed, or its error) is dropped instead of overwriting the
  // freshly installed state.
  const installGenerationRef = useRef(0)

  // Two fences guard every status answer. installGenerationRef is bumped
  // by the install flow, so an answer from before an install can never
  // land over the installed state. fetchSeqRef is a per-refresh
  // monotonic counter: overlapping refreshes (the 3s poll can start a
  // request before the previous one finished) answer out of order on a
  // slow backend, and only the newest-started request may write state --
  // a slow "ready" landing after a fresh "extension missing" must not
  // resurrect the old status and stop the poll on stale evidence.
  const fetchSeqRef = useRef(0)

  // Returns the in-flight promise so the panel's poll effect can chain a
  // retry (a failed GET must not kill the poll -- the panel stays honest
  // with "live check unavailable" and tries again on the next tick).
  const refresh = useCallback((): Promise<void> => {
    const generation = installGenerationRef.current
    const seq = ++fetchSeqRef.current
    const promise = getInterceptorStatus()
      .then((s) => {
        if (generation !== installGenerationRef.current) return
        if (seq !== fetchSeqRef.current) return // superseded by a newer GET
        setStatus(s)
        setStatusFailed(false)
      })
      .catch(() => {
        if (generation !== installGenerationRef.current) return
        if (seq !== fetchSeqRef.current) return // superseded by a newer GET
        /* status unavailable (backend down): say so instead of showing a
           wrong state; the Install button stays available to retry */
        setStatusFailed(true)
      })
    return promise
  }, [])

  // The three-state chip vocabulary, from the manager's contract. An
  // unrecognised combination reads as "not installed" (fail open toward
  // the one state where pressing Install is always correct). Derived
  // BEFORE the poll effect: the panel's active condition speaks this
  // vocabulary (stop when the install disappears, pause when ready).
  const installed = status?.installed === 'installed'
  const ready = installed && status?.extension === 'ready'

  useEffect(() => {
    refresh()
  }, [refresh])

  // The guided panel's live poll: runs ONLY while the panel is visible
  // AND the section still speaks the installed vocabulary -- if
  // Interceptor is uninstalled externally while the panel is open, the
  // render hides the panel (and the poll must stop with it, or an
  // invisible interval would keep hitting the status endpoint every
  // 3s). One poll fires the moment the panel opens (an extension may
  // have been loaded while an install ran), then every 3s -- and the
  // interval is dropped for good once a poll lands ready (actual
  // extension detection -- the bare throw on a failed GET -- is the only
  // thing that can turn the panel green; a timeout or an assumption
  // cannot). A failed GET (backend restarting) retries on the next tick,
  // so the poll self-heals instead of dying silently.
  useEffect(() => {
    if (!panelOpen || !installed || ready) return
    panelWasOpenRef.current = true
    refresh().catch(() => {}) // failed GET retries on the next tick
    const timer = window.setInterval(() => {
      refresh().catch(() => {})
    }, 3000)
    return () => window.clearInterval(timer)
  }, [panelOpen, installed, ready, refresh])

  const chip = ready
    ? { label: 'ready', cls: 'text-emerald-400', dot: 'bg-emerald-500' }
    : installed
      ? { label: 'installed — extension missing', cls: 'text-amber-400', dot: 'bg-amber-500' }
      : { label: 'not installed', cls: 'text-zinc-500', dot: 'bg-zinc-600' }

  const install = async () => {
    // Bump the generation BEFORE the request: a status GET still in
    // flight from the mount (or its error) must not land over the
    // install outcome once it resolves mid-install.
    installGenerationRef.current += 1
    setInstallState('busy')
    setInstallError(null)
    setInstallNote(null)
    setStatusFailed(false)
    try {
      const result: InterceptorInstallResult = await installInterceptor()
      // The route answers with the post-install status: refresh the chip
      // from it directly (no second round-trip). The nested status has
      // no `pinned` (only the GET attaches the manifest) -- keep the
      // manifest already shown.
      setStatus({ ...result.status, pinned: status?.pinned ?? null })
      if (!result.did_install && result.note) setInstallNote(result.note)
      // Right after a successful install the one remaining step is the
      // user's (loading the unpacked extension): open the guided panel
      // for them. The stale mount GET is already generation-fenced at
      // this point, so nothing older can reopen it. An install whose
      // post-install state already reads ready (extension loaded while
      // YAAH was closed) leaves the panel alone.
      if (result.status.extension !== 'ready') setPanelOpen(true)
    } catch (e) {
      // Failure keeps the actionable message and re-arms the button.
      setInstallError(interceptorInstallErrorMessage(e))
      // The mount GET was fenced at click time, so without a refill the
      // chip would stay empty (reading as "not installed") for the whole
      // mount -- including on an already-installed machine. Fetch fresh
      // status for THIS generation; a newer install click bumps the
      // generation again, so a late answer here can never bury a newer
      // outcome.
      refresh()
    }
    setInstallState('idle')
  }

  return (
    <SettingsCard title="Browser control" className="w-full mb-3.5">
      <div className="space-y-1.5">
        <div className="flex items-center gap-2">
          <span
            className={`inline-flex items-center gap-1.5 font-mono text-[10px] ${chip.cls}`}
            role="status"
            aria-label={`Browser control status: ${chip.label}`}
          >
            <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${chip.dot}`} />
            {chip.label}
          </span>
          {status?.version && (
            <span className="font-mono text-[10px] text-zinc-600">Interceptor {status.version}</span>
          )}
          {installed && (
            <span className="font-mono text-[10px] text-zinc-500">
              skills linked {status?.skill_links_summary}
            </span>
          )}
        </div>
        <div className="flex items-center gap-1.5">
          <button
            className="rounded   bg-zinc-800 px-2 py-1 font-mono text-xs text-zinc-300 hover:bg-zinc-700 disabled:opacity-50"
            disabled={installState === 'busy'}
            onClick={install}
          >
            {installState === 'busy' ? 'Installing…' : 'Install'}
          </button>
          <span className="font-mono text-[10px] text-zinc-600">
            {statusFailed
              ? 'status unavailable — the backend may be restarting'
              : status?.pinned
                ? `pins Interceptor ${status.pinned.version} — downloaded at install time, SHA-256 verified before it runs`
                : 'downloads the pinned Interceptor browser-only build and links its skills'}
          </span>
        </div>
        {installNote && (
          <p className="font-mono text-[10px] text-zinc-500" role="note">
            {installNote}
          </p>
        )}
        {installed && (!ready || panelWasOpenRef.current) && (
          <div className="pt-1">
            {ready ? (
              /* Detected: the chip above flipped green and the panel's
                 remaining job is a plain confirmation -- the steps and
                 the poll are over. A mount that was ready from the start
                 never shows any of this (panelWasOpenRef stays false). */
              <p className="font-mono text-[10px] text-emerald-400" role="status">
                done: browser control is ready
              </p>
            ) : (
              <>
                <button
                  className="rounded px-1.5 py-0.5 font-mono text-[10px] text-amber-400 hover:bg-zinc-800"
                  aria-expanded={panelOpen}
                  onClick={() => setPanelOpen((v) => !v)}
                >
                  {panelOpen ? 'hide setup steps ▴' : 'show setup steps ▾'}
                </button>
                {panelOpen && (
                  <div className="mt-1.5 space-y-1.5 rounded border border-zinc-700 p-2" data-testid="guided-panel">
                    <p className="font-mono text-[10px] text-zinc-400">
                      Load the unpacked extension in Chrome:
                    </p>
                    <ol className="list-inside list-decimal space-y-0.5 font-mono text-[10px] text-zinc-400">
                      <li>
                        open <span className="text-zinc-300">chrome://extensions</span>, enable{' '}
                        <span className="text-zinc-300">Developer mode</span>
                      </li>
                      <li>
                        click <span className="text-zinc-300">Load unpacked</span>
                      </li>
                      <li>pick the folder below</li>
                    </ol>
                    {status?.extension_path ? (
                      <div className="flex items-center gap-1.5">
                        <code
                          className="min-w-0 flex-1 truncate font-mono text-[10px] text-zinc-500"
                          title={status.extension_path}
                        >
                          {status.extension_path}
                        </code>
                        <button
                          className="shrink-0 rounded px-1.5 py-0.5 font-mono text-[10px] text-zinc-400 hover:bg-zinc-700 hover:text-zinc-200"
                          onClick={() => {
                            navigator.clipboard
                              ?.writeText(status.extension_path!)
                              .then(() => {
                                setPathCopied(true)
                                window.setTimeout(() => setPathCopied(false), 1200)
                              })
                              .catch(() => {})
                          }}
                        >
                          {pathCopied ? 'copied!' : 'copy path'}
                        </button>
                      </div>
                    ) : (
                      <p className="font-mono text-[10px] text-zinc-600">
                        extension folder not found — Interceptor may not be installed
                      </p>
                    )}
                    <p className="font-mono text-[10px] text-zinc-500" role="note">
                      {statusFailed
                        ? 'live check unavailable — the backend may be restarting'
                        : 'watching for the extension — this flips green the moment Chrome loads it'}
                    </p>
                  </div>
                )}
              </>
            )}
          </div>
        )}
        {installError && (
          <p className="font-mono text-[10px] text-red-400" role="alert">
            {installError}
          </p>
        )}
      </div>
    </SettingsCard>
  )
}

  'rounded   bg-zinc-800 px-2 py-1 font-mono text-xs text-zinc-100 focus:border-zinc-500 focus:outline-none'

/** #295: narrator personas for the spoken briefings. Shared between the
 *  Voice-tab picker and its component tests; mirrors the backend enum in
 *  loop.SAY_PERSONAS (unknown/unset values read neutral server-side, so
 *  the picker falls back the same way). */
export const SAY_PERSONA_OPTIONS = [
  { value: 'neutral', label: 'Neutral (default)' },
  { value: 'jester', label: 'Jester — playful puns and asides' },
  { value: 'elitest', label: 'Elitest — smug about the bug, not you' },
] as const

/** #231: the remote narration voice picker, isolated for component tests
 *  (the SaySettingsCard precedent). With a server list: a select mirroring
 *  local mode, keeping the saved voice selectable even when the server
 *  doesn't offer it. Without one: the original free-text input — OpenAI
 *  has no voices endpoint, so an empty list is normal, not an error. */
export function RemoteVoiceField({
  voiceDraft,
  voices,
  probing,
  onChange,
}: {
  voiceDraft: string
  voices: string[]
  probing: boolean
  onChange: (v: string) => void
}) {
  if (voices.length === 0) {
    return (
      <input
        className={`${settingsInputCls} w-full`}
        value={voiceDraft}
        onChange={(e) => onChange(e.target.value)}
        placeholder={probing ? 'probing voices…' : 'voice (server-validated, e.g. af_heart)'}
        aria-label="Read-aloud voice"
      />
    )
  }
  return (
    <select
      className={`${settingsInputCls} w-full`}
      value={
        voices.includes(voiceDraft)
          ? voiceDraft
          : voiceDraft.trim() === ''
            ? voices[0]
            : voiceDraft
      }
      onChange={(e) => onChange(e.target.value)}
      aria-label="Read-aloud voice"
      title="Voices from the server's /voices endpoint"
    >
      {!voices.includes(voiceDraft) && voiceDraft.trim() !== '' && (
        <option value={voiceDraft}>{voiceDraft} (saved)</option>
      )}
      {voices.map((v) => (
        <option key={v} value={v}>
          {v}
        </option>
      ))}
    </select>
  )
}

/** The model value remote requests should actually send (#449 review):
 *  a blank draft DISPLAYS the first discovered model (RemoteModelField's
 *  dropdown fallback) but would save/send '' - and the backend would
 *  then substitute its own default ("kokoro"), which the server can
 *  reject. Derive the effective choice instead; the draft itself is
 *  never auto-overwritten. */
export function effectiveRemoteModel(modelDraft: string, models: string[]): string {
  if (modelDraft.trim() !== '') return modelDraft
  return models.length > 0 ? models[0] : modelDraft
}

/** #448: the remote narration model field — a dropdown when the server
 *  lists models at the standard /v1/models, free-text otherwise. Mirrors
 *  RemoteVoiceField exactly: the saved draft stays selectable ("(saved)")
 *  even when the list dropped it, and an empty draft falls to the first
 *  server entry. The draft is never auto-overwritten. */
export function RemoteModelField({
  modelDraft,
  models,
  probing,
  onChange,
}: {
  modelDraft: string
  models: string[]
  probing: boolean
  onChange: (v: string) => void
}) {
  if (models.length === 0) {
    return (
      <input
        className={`${settingsInputCls} w-28 shrink-0`}
        value={modelDraft}
        onChange={(e) => onChange(e.target.value)}
        placeholder={probing ? 'probing models…' : 'model'}
        aria-label="Remote narration model"
      />
    )
  }
  return (
    <select
      className={`${settingsInputCls} min-w-0 flex-1`}
      value={
        models.includes(modelDraft)
          ? modelDraft
          : modelDraft.trim() === ''
            ? models[0]
            : modelDraft
      }
      onChange={(e) => onChange(e.target.value)}
      aria-label="Remote narration model"
      title="Models from the server's /v1/models endpoint"
    >
      {!models.includes(modelDraft) && modelDraft.trim() !== '' && (
        <option value={modelDraft}>{modelDraft} (saved)</option>
      )}
      {models.map((m) => (
        <option key={m} value={m}>
          {m}
        </option>
      ))}
    </select>
  )
}

/** #207: the spoken-briefing toggles as an isolated card (the Settings
 *  modal's Voice tab embeds it; the card is exported for component tests,
 *  same precedent as SandboxSettingsCard). */
export function SaySettingsCard({
  sayEmissions,
  sayInChat,
  sayPersona,
  onSayEmissions,
  onSayInChat,
  onSayPersona,
}: {
  sayEmissions: boolean
  sayInChat: boolean
  /** #295: narrator persona for the spoken briefings; the picker greys
   *  out with the rest of the card when emissions are off. */
  sayPersona: string
  onSayEmissions: (on: boolean) => void
  onSayInChat: (on: boolean) => void
  onSayPersona: (persona: string) => void
}) {
  const personaValue = SAY_PERSONA_OPTIONS.some((p) => p.value === sayPersona)
    ? sayPersona
    : 'neutral'
  return (
    <SettingsCard title="Spoken briefings" className="w-full mb-3.5">
      <div className="space-y-1.5">
        <label className="flex items-center gap-2 text-xs text-zinc-300">
          <input
            type="checkbox"
            className="accent-blue-600"
            checked={!sayEmissions}
            onChange={(e) => {
              const off = e.target.checked
              onSayEmissions(!off)
              if (off) onSayInChat(false)
            }}
          />
          Disable &lt;say&gt; emissions
        </label>
        <label
          className={`flex items-center gap-2 text-xs text-zinc-300 ${sayEmissions ? '' : 'opacity-50'}`}
        >
          <input
            type="checkbox"
            className="accent-blue-600"
            checked={sayInChat}
            disabled={!sayEmissions}
            onChange={(e) => onSayInChat(e.target.checked)}
          />
          Show &lt;say&gt; emissions in chat
        </label>
        <label
          className={`flex items-center gap-2 text-xs text-zinc-300 ${sayEmissions ? '' : 'opacity-50'}`}
        >
          Narrator persona
          <select
            className={`${settingsInputCls} min-w-0 flex-1`}
            value={personaValue}
            disabled={!sayEmissions}
            onChange={(e) => onSayPersona(e.target.value)}
            aria-label="Narrator persona"
          >
            {SAY_PERSONA_OPTIONS.map((p) => (
              <option key={p.value} value={p.value}>
                {p.label}
              </option>
            ))}
          </select>
        </label>
      </div>
      <p className="mt-1.5 text-[10px] leading-relaxed text-zinc-600">
        Disabling emissions drops the spoken-briefing instruction from the system
        prompt (saves output tokens on every turn) and stops narration briefings —
        playback mute is separate, under Read aloud. The in-chat option renders the
        spoken line under its message as a reading aid; briefings are not stored,
        so only live-streamed ones show. The persona colors only what the voice
        says — chat text is never written in character.
      </p>
    </SettingsCard>
  )
}

/** #171 — Interface-scale card: a live 100–200% slider replaces the old
 *  preset buttons. Every change reports immediately (preview-while-dragging
 *  via the ui-scale-changed event); persistence stays on Save/Cancel as
 *  before. Values are quantized through quantizeUiScale (issue #133) so the
 *  zoom never carries subpixel noise into device-pixel rounding. Exported
 *  for isolation (SaySettingsCard precedent). */
export function InterfaceScaleCard({
  scale,
  onChange,
  disabled = false,
}: {
  scale: number
  onChange: (scale: number) => void
  /** Until getConfig() resolves, `scale` is the 1.0 default — keep the slider
   *  inert so a pre-load drag can't strand the wrong "saved" value (#171). */
  disabled?: boolean
}) {
  // Quantize (#133), then clamp to the shipped slider range — the quantizer's
  // own [0.5, 3] envelope is wider than the UI offers end-to-end (#171).
  const value = Math.min(2, Math.max(1, quantizeUiScale(scale)))
  // #274 — drag-length flicker: each onChange previews the zoom, the zoom
  // moves the slider's own hit geometry mid-drag, and the native input
  // re-derives its value from the moved geometry — a self-sustaining loop.
  // Snapshot the pointer→value mapping (track rect) at pointerdown and
  // drive the value from pointer moves against the FROZEN rect while the
  // pointer is down; the browser's re-derived change events are ignored
  // until release. Live preview is kept: every pointermove still reports.
  const dragRectRef = useRef<DOMRect | null>(null)
  // CodeRabbit return trip: the frozen rect is only meaningful while the
  // pointer that started the drag is still down. Track WHICH pointer so a
  // window-level cleanup can ignore unrelated pointers, and so teardown
  // can't be tripped by the wrong event.
  const dragPointerIdRef = useRef<number | null>(null)
  const endDrag = () => {
    dragRectRef.current = null
    dragPointerIdRef.current = null
  }
  useEffect(() => {
    // If the slider goes disabled mid-drag (config load resolving, save in
    // flight), a stale frozen rect must not survive the re-enable.
    if (disabled) endDrag()
    // Window-level teardown: with pointer capture the input may never see
    // pointerup itself (release lands off-element after zoom re-layout),
    // so end the drag from the window, gated on the active pointer id.
    const onRelease = (e: PointerEvent) => {
      if (dragPointerIdRef.current === e.pointerId) endDrag()
    }
    window.addEventListener('pointerup', onRelease)
    window.addEventListener('pointercancel', onRelease)
    return () => {
      window.removeEventListener('pointerup', onRelease)
      window.removeEventListener('pointercancel', onRelease)
      endDrag()
    }
  }, [disabled])
  const scaleAtClientX = (rect: DOMRect, clientX: number) => {
    const ratio = rect.width > 0 ? (clientX - rect.left) / rect.width : 0
    const clamped = Math.min(1, Math.max(0, ratio))
    return Math.min(2, Math.max(1, quantizeUiScale(1 + clamped)))
  }
  return (
    <div className="flex flex-wrap items-center justify-between gap-3">
      <p className="min-w-0 text-[10px] text-zinc-600">
        Zoom for the whole app — scales live while you drag; Save keeps it
      </p>
      <div className="flex shrink-0 items-center gap-2">
        <input
          type="range"
          min={1}
          max={2}
          step={0.01}
          value={value}
          aria-label="Interface scale"
          disabled={disabled}
          className="w-40 accent-blue-600"
          onPointerDown={(e) => {
            // CodeRabbit return trip #2: a second pointer landing mid-drag
            // (stray tap, palm touch) must not re-snapshot the geometry or
            // hijack the active pointer id — return early while a drag is
            // already live.
            if (dragPointerIdRef.current !== null) return
            // Freeze the hit geometry for the whole drag: the rect captured
            // here stays authoritative even after zoom re-lays the track.
            dragRectRef.current = e.currentTarget.getBoundingClientRect()
            dragPointerIdRef.current = e.pointerId
            try { e.currentTarget.setPointerCapture(e.pointerId) } catch { /* jsdom */ }
          }}
          onPointerMove={(e) => {
            const rect = dragRectRef.current
            if (rect && dragPointerIdRef.current === e.pointerId) onChange(scaleAtClientX(rect, e.clientX))
          }}
          onPointerUp={(e) => {
            if (dragPointerIdRef.current === e.pointerId) endDrag()
          }}
          onPointerCancel={(e) => {
            if (dragPointerIdRef.current === e.pointerId) endDrag()
          }}
          onChange={(e) => {
            // Mid-drag the native input re-derives its value from the moved
            // geometry — that re-derivation IS the flicker (#274). Our
            // pointermove handler already reported the correct value.
            if (dragRectRef.current) return
            onChange(quantizeUiScale(Number(e.target.value)))
          }}
        />
        <span className="w-10 font-mono text-xs text-zinc-300">{Math.round(value * 100)}%</span>
      </div>
    </div>
  )
}

export function SettingsView({ onClose }: { onClose: () => void }) {
  // Local working copy of the providers map: blank key field = keep saved key
  const overlayPressed = useRef(false)
  useEffect(() => {
    const onWindowMouseup = () => { overlayPressed.current = false; };
    window.addEventListener('mouseup', onWindowMouseup);
    return () => window.removeEventListener('mouseup', onWindowMouseup);
  }, []);
  const [providers, setProviders] = useState<Record<string, { api_base: string; model: string; apiKeyInput: string; savedKey: boolean; staticSystemPrompt: boolean; allowSelfSigned: boolean; apiBaseSaved?: string }>>({})
  // No longer in Settings — the chat model bar is the sole writer of active_provider.
  const [newName, setNewName] = useState('')
  // Sub-agent routing draft (#383): '' = sub-agent: auto (the parent's
  // model); a value is a complete "provider::model" scope.
  const [subagentProvider, setSubagentProvider] = useState('')
  // #383: model discovery for the sub-agent scope — the same grouped list
  // the primary selectors render from.
  const { byProvider: subagentByProvider } = useModelList()
  // Command-palette filter: narrows the flat list below by section label.
  // Empty shows everything. Bound to the filter field via filterRef.
  const [filter, setFilter] = useState('')
  const filterRef = useRef<HTMLInputElement>(null)
  useEffect(() => {
    const onKey = (e: globalThis.KeyboardEvent) => {
      // Only while the Settings modal is mounted (it unmounts on Close).
      const active = document.activeElement
      if (!active) return
      const tag = (active as HTMLElement).tagName
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return
      if (e.key === '/') {
        e.preventDefault()
        filterRef.current?.focus()
      } else if (e.key === 'Escape') {
        if (filter) { e.preventDefault(); setFilter('') }
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [filter])
  // Per-model agent settings (#111, rebuilt after the draft-overlay
  // regression): ONE authoritative map — model id -> { steps? } —
  // loaded from config and shipped as-is on Save. Absence IS deletion:
  // the payload mirrors this map exactly, so a removed entry stays removed
  // and an edit sticks. steps absent = the 200 default applies. (The old
  // design kept separate overlay drafts and unioned them with the SAVED
  // copy at save time, which resurrected removed entries, dropped edits
  // for models without a saved entry, and stranded phantom rows.)
  const [compMap, setCompMap] = useState<
    Record<string, { steps?: number }>
  >({})
  // Interface scale draft (100–200% slider, #171) — applied live on drag,
  // persisted on save.
  const [uiScale, setUiScale] = useState(1.0)
  // Global agent step budget (Settings -> Advanced -> Max steps). '' =
  // untouched (the shipped default applies); a value overrides the global
  // for every model without its own per-model entry (issue #838). 0 =
  // unlimited at any level.
  const [maxStepsDraft, setMaxStepsDraft] = useState<number | ''>('')
  const [presets, setPresets] = useState<Record<string, ProviderPreset>>({})
  // Image generation (sd-server): endpoint + default size drafts; the
  // tool's availability is derived from api_base alone.
  const [imageGen, setImageGen] = useState<{ provider: string; api_base: string }>({
    provider: 'sdcpp',
    api_base: '',
  })
  const [saving, setSaving] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  // The one provider whose fields are open; collapsed rows show a summary.
  const [expanded, setExpanded] = useState<string | null>(null)
  // Provider awaiting removal confirmation (its saved key dies with it).
  const [removeTarget, setRemoveTarget] = useState<string | null>(null)
  // Voice dictation draft: engine choice + cloud (BYOK) credentials + PTT hotkey.
  // Grouped into one object so save/load handle all voice settings atomically.
  const [voiceDraft, setVoiceDraft] = useState<{
    engine: 'local' | 'cloud'
    cloud_endpoint: string
    cloud_key: string
    cloud_key_saved: boolean
    cloud_model: string
    ptt_hotkey: string
  }>({
    engine: 'local',
    cloud_endpoint: '',
    cloud_key: '',
    cloud_key_saved: false,
    cloud_model: '',
    ptt_hotkey: '',
  })
  const [voiceLocalReady, setVoiceLocalReady] = useState(false)
  const [voiceLocalModel, setVoiceLocalModel] = useState<string | null>(null)
  const [capturingHotkey, setCapturingHotkey] = useState(false)
  // Read-aloud (TTS) draft: voice, speed, narration engine, remote endpoint/key,
  // spoken-briefing settings, and notification sounds. Grouped so save/load
  // handle all read-aloud settings atomically.
  // #1010 draft-commit rule: EVERY handler that writes one of the draft
  // hooks (ttsDraft / voiceDraft / remoteDraft) MUST use a functional
  // update — setX((d) => ({ ...d, field: v })). A spread of the captured
  // draft (`setX({ ...x, ... })`) closes over the render's snapshot and
  // silently drops any edit that lands between the click and the commit:
  // that is how the say toggles became untoggleable (#1010). The whole
  // load path is exempt — it owns a full replacement by definition.
  const [ttsDraft, setTtsDraft] = useState<{
    voice: string
    speed: number
    say_emissions: boolean
    say_in_chat: boolean
    say_persona: string
    engine: 'local' | 'remote'
    endpoint: string
    key: string
    key_saved: boolean
    model: string
    remote_api: 'openai' | 'moss'
    moss_lang: string
    moss_ref: string
    sounds_enabled: boolean
  }>({
    voice: 'af_heart',
    speed: 1.0,
    say_emissions: true,
    say_in_chat: false,
    say_persona: 'neutral',
    engine: 'local',
    endpoint: '',
    key: '',
    key_saved: false,
    model: 'kokoro',
    remote_api: 'openai',
    moss_lang: 'en',
    moss_ref: '',
    sounds_enabled: true,
  })
  const [ttsTestState, setTtsTestState] = useState<'idle' | 'busy'>('idle')
  const [ttsTestResult, setTtsTestResult] = useState<string | null>(null)
  const [ttsTestOk, setTtsTestOk] = useState(false)
  // Voice discovery (#231): the names the remote server offers, probed on
  // endpoint/key changes. Empty list = free-text fallback (OpenAI has no
  // voices endpoint; absence of a list is normal, never an error).
  const [remoteVoiceList, setRemoteVoiceList] = useState<string[]>([])
  const [remoteModelList, setRemoteModelList] = useState<string[]>([])
  // What remote requests send for the model: the draft, or the first
  // discovered model while the draft is blank (#449 review - Test and
  // Save must send what the dropdown displays).
  const effectiveModel = effectiveRemoteModel(ttsDraft.model, remoteModelList)
  const [remoteProbing, setRemoteProbing] = useState(false)
  // Notification chimes (#29): mute toggle, default ON.
  const [, setSoundsUi] = useState(true)
  const [ttsModelReady, setTtsModelReady] = useState(false)
  const [ttsDownloading, setTtsDownloading] = useState(false)
  const [ttsDlPct, setTtsDlPct] = useState<number | null>(null)
  const [ttsDlErr, setTtsDlErr] = useState<string | null>(null)
  const previewVoice = useTts((s) => s.previewVoice)
  // Playback failures (preview or chat) surface here too — the toggle
  // tooltip is invisible when the user is inside Settings.
  const ttsUiError = useTts((s) => s.error)
  // LAN hosting draft: hosting enabled, passphrase, display name.
  const [remoteDraft, setRemoteDraft] = useState<{
    hosting_enabled: boolean
    passphrase: string
    display_name: string
  }>({
    hosting_enabled: true,
    passphrase: '',
    display_name: '',
  })
  // Config load state: Save stays disabled until a load SUCCEEDED — saving
  // the empty initial copy would wipe every stored provider (the merge
  // treats an absent provider as deleted).
  const [loaded, setLoaded] = useState(false)

  // Esc closes, matching PreviewModal and the dialog shells — but the
  // removal confirm consumes Esc first, so it never dismisses two layers.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        if (removeTarget) setRemoveTarget(null)
        else onClose()
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose, removeTarget])

  // #171: the slider previews live, so closing without Save (Cancel, Esc,
  // backdrop) must restore the persisted zoom. The persisted value is stored
  // at load time and updated when Save succeeds, so unmount can re-emit it
  // synchronously — no async re-fetch on the way out: a rejected fetch can't
  // strand the preview zoom, and a late response from a closed modal can't
  // overwrite a newer modal's preview. A StrictMode dev double-mount fires
  // this once extra, which is harmless: it re-applies the persisted value
  // that was already on screen.
  const scaleSavedRef = useRef(1.0)
  const scaleDirtyRef = useRef(false)
  useEffect(() => {
    return () => {
      if (scaleDirtyRef.current) {
        window.dispatchEvent(
          new CustomEvent('ui-scale-changed', { detail: { scale: scaleSavedRef.current } }),
        )
      }
    }
  }, [])

  useEffect(() => {
    // Retry the config load: the backend can be momentarily busy (or still
    // starting), and a failed load that looks like "no providers" is a
    // wipe-in-waiting.
    const loadConfig = async () => {
      for (let attempt = 0; attempt < 4; attempt++) {
        try {
          const c = await getConfig()
          const next: typeof providers = {}
          for (const [name, p] of Object.entries(c.providers)) {
            next[name] = {
              api_base: p.api_base,
              model: p.model,
              apiKeyInput: '',
              savedKey: p.api_key === 'set',
              staticSystemPrompt: true, // unconditional (issue #390)
              allowSelfSigned: p.allow_self_signed === true, // #1247
              // #1256: the endpoint the saved waiver covers - drives the
              // "saved waiver covers a different URL" hint while editing.
              // The BASELINE is the approved binding, not the effective
              // URL: load_config clears only the ACTIVE provider's stale
              // grant, so an inactive one can load with api_base=B while
              // its approval covers A - baselining on p.api_base would
              // hide exactly that warning, and the save would then
              // re-approve B silently. A grant with no binding record was
              // never approved for ANY endpoint: baseline it as unapproved
              // so the hint shows (and the save re-binds).
              apiBaseSaved:
                p.allow_self_signed === true
                  ? (p.self_signed_api_base ?? '__unapproved__')
                  : p.api_base,
            }
          }
          setProviders(next)
          setSubagentProvider(c.subagent_provider ?? '')
          setImageGen(c.image_generation ?? { provider: 'sdcpp', api_base: '' })
          // One authoritative map (#588 fault A follow-up): saved per-model
          // steps land in the one structure the editor edits and Save ships.
          setCompMap(
            Object.fromEntries(
              Object.keys(c.model_steps ?? {}).map(
                (m) =>
                  [
                    m,
                    {
                      steps: typeof (c as unknown as { model_steps?: Record<string, number> }).model_steps?.[m] === 'number'
                        ? (c as unknown as { model_steps?: Record<string, number> }).model_steps![m]
                        : undefined,
                    },
                  ] as const,
              ),
            ),
          )
          setUiScale(quantizeUiScale(Number(c.ui_scale) || 1.0))
          scaleSavedRef.current = quantizeUiScale(Number(c.ui_scale) || 1.0)
          // Global step budget: '' when unset (default applies).
          setMaxStepsDraft(
            typeof c.max_steps === 'number' ? c.max_steps : '',
          )
          const v = c.voice
          setVoiceDraft({
            engine: v?.engine === 'cloud' ? 'cloud' : 'local',
            cloud_endpoint: v?.cloud_endpoint ?? '',
            cloud_key: '',
            cloud_key_saved: v?.cloud_api_key === 'set',
            cloud_model: v?.cloud_model || '',
            ptt_hotkey: v?.ptt_hotkey ?? '',
          })
          setTtsDraft({
            voice: v?.tts_voice || 'af_heart',
            speed: v?.tts_speed ?? 1.0,
            say_emissions: v?.say_emissions !== false,
            say_in_chat: v?.say_in_chat === true,
            say_persona: v?.say_persona ?? 'neutral',
            engine: v?.tts_engine === 'remote' ? 'remote' : 'local',
            endpoint: v?.tts_endpoint ?? '',
            key: '',
            key_saved: v?.tts_api_key === 'set',
            model: v?.tts_model || 'kokoro',
            remote_api: v?.tts_remote_api === 'moss' ? 'moss' : 'openai',
            moss_lang: v?.tts_moss_lang || 'en',
            moss_ref: v?.tts_moss_ref || '',
            sounds_enabled: v?.sounds_enabled !== false,
          })
          // The MOSS "voice" is the ref clip; keep the saved voice aligned
          // so the narration path cannot send a stale/unknown ref name.
          if (v?.tts_remote_api === 'moss') setTtsDraft((d) => ({ ...d, voice: v?.tts_moss_ref || '' }))
          setSoundsUi(v?.sounds_enabled !== false)
          // Passphrase is stored plaintext by design (like provider keys),
          // so Settings can show and edit it directly.
          setRemoteDraft({
            hosting_enabled: c.remote?.hosting_enabled ?? true,
            passphrase: c.remote?.passphrase ?? '',
            display_name: c.remote?.display_name ?? '',
          })
          setLoaded(true)
          setErr(null)
          return
        } catch (e) {
          if (attempt === 3) {
            setErr(
              `Could not load settings: ${(e as Error).message}. Save is disabled so your saved providers cannot be wiped by accident.`,
            )
          } else {
            await new Promise((r) => setTimeout(r, 800 * (attempt + 1)))
          }
        }
      }
    }
    void loadConfig()
    getProviders().then(setPresets).catch(() => {})
    transcribeStatus()
      .then((s) => {
        setVoiceLocalReady(s.local_available)
        setVoiceLocalModel(s.local_model)
      })
      .catch(() => {})
    ttsStatus()
      .then((s) => {
        // The download block tracks the LOCAL model; whether the ACTIVE
        // (possibly remote) engine can speak is the status endpoint's job.
        setTtsModelReady(s.model_available)
        setTtsDownloading(s.downloading)
        setKokoroShaping(s.kokoro !== false)
        if (s.tts_voice) setTtsDraft((d) => ({ ...d, voice: s.tts_voice }))
      })
      .catch(() => {})
  }, [])

  // Voice discovery (#231): re-probe (debounced) when the remote drafts
  // change while the remote engine is selected — including first paint,
  // where the drafts are the saved settings. The key draft participates so
  // a first-time setup can discover before its first Save. Per-endpoint
  // cache keeps re-renders from re-probing; failures leave the cache
  // untouched (a stale list beats no list).
  useEffect(() => {
    if (ttsDraft.engine !== 'remote') return
    const endpoint = ttsDraft.endpoint.trim()
    if (!endpoint) {
      setRemoteVoiceList([])
      setRemoteModelList([])
      return
    }
    let cancelled = false
    setRemoteProbing(true)
    const t = setTimeout(() => {
      ttsVoices(endpoint, ttsDraft.key, ttsDraft.remote_api)
        .then(({ voices, models }) => {
          if (!cancelled) {
            setRemoteVoiceList(voices)
            setRemoteModelList(models)
          }
        })
        .catch(() => {})
        .finally(() => {
          if (!cancelled) setRemoteProbing(false)
        })
    }, 400)
    return () => {
      cancelled = true
      clearTimeout(t)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ttsDraft.engine, ttsDraft.endpoint, ttsDraft.key, ttsDraft.remote_api])

  const patchProvider = (name: string, patch: Partial<{ api_base: string; model: string; apiKeyInput: string; staticSystemPrompt: boolean; allowSelfSigned: boolean }>) =>
    setProviders((ps) => ({ ...ps, [name]: { ...ps[name], ...patch } }))

  // Per-provider editor hydration: when a provider is expanded, derive its
  // entry list (saved compMap entries belonging to this provider + its
  // default model + session additions) and resolve detected context
  // windows. The compMap IS the draft — no seeding of overlay copies — so
  // untouched rows ship nothing and edits land in exactly one place.

  // Live hotkey capture: the next non-modifier keydown becomes the
  // accelerator. Capture-phase listener so Esc cancels the capture instead
  // of closing Settings.
  useEffect(() => {
    if (!capturingHotkey) return
    const onKey = (e: KeyboardEvent) => {
      e.preventDefault()
      e.stopPropagation()
      const key = e.key
      if (key === 'Escape') {
        setCapturingHotkey(false)
        return
      }
      if (['Control', 'Shift', 'Alt', 'Meta'].includes(key)) return // modifier alone
      const parts: string[] = []
      if (e.ctrlKey) parts.push('Ctrl')
      if (e.altKey) parts.push('Alt')
      if (e.shiftKey) parts.push('Shift')
      if (e.metaKey) parts.push('Super')
      let main: string | null = null
      if (/^[a-z0-9]$/i.test(key)) main = key.toUpperCase()
      else if (/^F\d{1,2}$/.test(key)) main = key
      else if (key === ' ') main = 'Space'
      else if (['ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight'].includes(key)) main = key
      else if (/^[`\-=[\];'",./\\]$/.test(key)) main = key.toUpperCase()
      if (!main) return // unrepresentable key — wait for another
      parts.push(main)
      setVoiceDraft((d) => ({ ...d, ptt_hotkey: parts.join('+') }))
      setCapturingHotkey(false)
    }
    window.addEventListener('keydown', onKey, true)
    return () => window.removeEventListener('keydown', onKey, true)
  }, [capturingHotkey])

  const applyPreset = (target: string, presetName: string) => {
    const p = presets[presetName]
    if (!p) return
    patchProvider(target, { api_base: p.api_base })
  }

  const addProvider = (name: string, fromPreset?: string) => {
    const key = name.trim()
    if (!key || providers[key]) return
    const p = fromPreset ? presets[fromPreset] : undefined
    setProviders((ps) => ({
      ...ps,
      [key]: {
        api_base: p?.api_base ?? '',
        model: p?.model ?? '',
        apiKeyInput: '',
        savedKey: false,
        staticSystemPrompt: true, // unconditional (issue #390)
        allowSelfSigned: false, // #1247
      },
    }))
    setNewName('')
  }

  const removeProvider = (name: string) => {
    setProviders((ps) => {
      const next = { ...ps }
      delete next[name]
      return next
    })
    if (expanded === name) setExpanded(null)
  }

  // Alphabetical order — no more active-provider concept in Settings.
  const providerOrder = (Object.keys(providers) as string[]).sort((a, b) =>
    a.localeCompare(b),
  )

  const save = async () => {
    setSaving(true)
    setErr(null)
    try {
      // Send only providers that still exist; blank key fields keep saved keys
      const out: Record<string, { api_base: string; model: string; api_key?: string; max_steps?: number; static_system_prompt?: boolean; allow_self_signed?: boolean }> = {}
      for (const [name, p] of Object.entries(providers)) {
        out[name] = {
          api_base: p.api_base,
          model: p.model,
          static_system_prompt: p.staticSystemPrompt === true,
          // #1247: always ship the flag - the merge keeps a blank/absent
          // key, so an explicit false is what turns the opt-in back off.
          allow_self_signed: p.allowSelfSigned === true,
          ...(p.apiKeyInput ? { api_key: p.apiKeyInput } : {}),
        }
      }
      // Per-model agent settings (issue #111): one authoritative map —
      // steps ship under model_steps. The map ships AS-IS: a removed row
      // ships absent, an edited value ships edited — no overlay resurrection.
      const outSteps: Record<string, number> = {}
      for (const [model, v] of Object.entries(compMap)) {
        if (typeof v.steps === 'number') outSteps[model] = v.steps
      }
      await updateConfig({
        providers: out,
        subagent_provider: subagentProvider,
        model_steps: outSteps,
        max_steps: maxStepsDraft === '' ? undefined : maxStepsDraft,
        ui_scale: uiScale,
        voice: {
          engine: voiceDraft.engine,
          cloud_endpoint: voiceDraft.cloud_endpoint,
          // Typed key replaces; empty/kept field is dropped server-side so
          // the saved key survives.
          ...(voiceDraft.cloud_key ? { cloud_api_key: voiceDraft.cloud_key } : {}),
          cloud_model: voiceDraft.cloud_model,
          ptt_hotkey: voiceDraft.ptt_hotkey,
          tts_voice: ttsDraft.voice,
          tts_speed: ttsDraft.speed,
          say_emissions: ttsDraft.say_emissions,
          say_in_chat: ttsDraft.say_in_chat,
          say_persona: ttsDraft.say_persona,
          tts_engine: ttsDraft.engine,
          tts_endpoint: ttsDraft.endpoint,
          // Typed key replaces; empty/kept field is dropped server-side so
          // the saved key survives (same masking dance as the dictation key).
          ...(ttsDraft.key ? { tts_api_key: ttsDraft.key } : {}),
          tts_model: effectiveModel,
          tts_remote_api: ttsDraft.remote_api,
          tts_moss_lang: ttsDraft.moss_lang,
          tts_moss_ref: ttsDraft.moss_ref,
          sounds_enabled: ttsDraft.sounds_enabled,
        },
        remote: {
          hosting_enabled: remoteDraft.hosting_enabled,
          passphrase: remoteDraft.passphrase,
          display_name: remoteDraft.display_name,
        },
        image_generation: {
          provider: 'sdcpp',
          api_base: imageGen.api_base.trim(),
        },
      })
      // #451 (review): a saved voice change must reach the frontend speech
      // mirror immediately - the Settings and ChatPanel status probes run
      // only at mount, so without this the next narrations keep the old
      // shaping until an app restart.
      try {
        setKokoroShaping((await ttsStatus()).kokoro !== false)
      } catch {
        /* status probe failed: keep the current gate */
      }
      // Hot-swap the live registration in the Composer; it reports failure
      // (combo taken by another app) through the same reject toast system.
      window.dispatchEvent(new CustomEvent('ptt-hotkey-changed', { detail: voiceDraft.ptt_hotkey }))
      // Quantized (issue #133): the applied zoom must never carry subpixel
      // noise — App.tsx quantizes again on its side, this keeps the value
      // the settings UI round-trips clean at the source.
      window.dispatchEvent(new CustomEvent('ui-scale-changed', { detail: { scale: quantizeUiScale(uiScale) } }))
      // Save landed: the live zoom IS the persisted zoom now — a following
      // close must not "restore" the stale saved value (#171 return trip).
      scaleSavedRef.current = quantizeUiScale(uiScale)
      scaleDirtyRef.current = false
      // Provider/model changes can affect the defaults inherited by new chats;
      // refresh the rail's controls.
      useAgent.getState().refreshGlobals()
      // Issue #109: credentials may have changed — every useModelList()
      // consumer re-probes /api/models/available (and re-stamps the shared
      // probe clock, so a following hover won't double-probe), and latched
      // per-chat connection-error state (stale displays of turns that failed
      // on the OLD key) is revalidated: the banner drops, the sidebar red
      // pill clears. The backend re-reads config on every call, so nothing
      // else is stale.
      window.dispatchEvent(new CustomEvent('providers-changed'))
      // Revalidate latched per-chat connection errors (issue #109): they are
      // stale displays of turns that failed on the OLD credentials. Drop the
      // error text and the sidebar's red 'error' finish pill (which keys off
      // the latch, not a live probe); a genuinely still-broken provider
      // re-latches on the next turn with the fresh error.
      useAgent.setState((s) => ({
        errorByConv: Object.fromEntries(
          Object.keys(s.errorByConv).map((k) => [k, null]),
        ),
        finishedByConv: Object.fromEntries(
          Object.entries(s.finishedByConv).filter(([, v]) => v !== 'error'),
        ),
      }))
      setTimeout(onClose, 600)
    } catch (e) {
      setErr(String(e))
    } finally {
      setSaving(false)
    }
  }

  // Command-palette layout (issue #889 follow-up): no floating overlay, no
  // tabs, no left rail. A title row with a filter field sits above the flat
  // list of groups; the footer (Save/Cancel) stays pinned to the bottom.
  // Every option keeps its existing SettingsCard; only the frame changes.
  // flex-col: the title row sits on top and the content fills the page below
  // it (centered by the mx-auto below), not side by side with empty space.
  return (
    <div className="flex flex-col h-full w-full bg-[#1e1e1e] text-[#d4d4d4]">
      {/* Title row: filter field + keyboard hints. '/' focuses the field;
          Esc clears the filter. The hint is cosmetic — the real binding is
          the useEffect below. */}
      <div className="shrink-0 border-b border-zinc-700 bg-zinc-900/60 px-4 py-3">
        <div className="flex items-center gap-3">
          <h1 className="text-sm font-semibold text-zinc-100">Settings</h1>
          <div className="relative flex-1">
            <span className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-[11px] text-zinc-600">▸</span>
            <input
              ref={filterRef}
              value={filter}
              onChange={(e) => setFilter(e.target.value)}
              placeholder="filter settings…"
              aria-label="Filter settings"
              className="w-full rounded border border-[#444444] bg-[#252525] py-1.5 pl-8 pr-2 font-mono text-[11px] text-zinc-200 outline-none focus:border-blue-600"
            />
          </div>
          <span className="shrink-0 font-mono text-[10px] text-zinc-600">↑↓ navigate · ⏎ edit</span>
        </div>
      </div>

      {/* Content column: the flat list of groups, each scrolling into view.
          The footer (Save/Cancel) is pinned to the bottom so it never scrolls
          away — same as the modal's footer. */}
      <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        {/* The scroll container is capped on height so it always clips and
            shows a scrollbar when the list is taller than the panel.

            The standard pattern for a scrollable region with a pinned footer
            is: the scroll child is `flex-1` (fill the definite space left
            after the footer) with `overflow-y-auto` and `min-h-0`. That gives
            it a definite height from the definite parent and lets it clip +
            scroll when content overflows.

            The old code put BOTH `flex-1` and `max-h-[85%]` on this div, which
            is contradictory: `flex-1` grows the item to fill while the cap
            tries to shrink it. Worse, the footer below carried no definite
            height, so the flex column had no fixed total for the percentage to
            resolve against — the cap never bit, the container grew to fit its
            content, and the list flowed unclipped with no scrollbar. That is
            the "cuts off items, can't scroll" bug. Drop the max-h cap and let
            flex-1 size the container against the definite parent. */}
        {/* One filterable scroll, cards flowing in two balanced CSS columns
            (V1 masonry). Cautious: CSS multicol fills column 1 fully before
            column 2, so tall openings (the Providers card) pull content down
            on the left first — avoid break-inside by keeping each card
            atomic (break-inside-avoid) and letting groups break between
            cards. Order flows DOWN col 1 then col 2. */}

        <div className="min-h-0 flex-1 overflow-y-auto">
          <div className="mx-auto max-w-5xl px-8 py-6">
            {/* Flat list: every section stacked in one scroll, no section
                switching. Each group carries a match string so the filter
                bar can hide whole groups at once. */}
            <SettingsGroup title="Connections" match="connections providers sub-agent routing custom" filter={filter}>
            {/* providers: collapsed rows; fields behind one open row */}
            <div id="settings-section-connections" className="columns-2 gap-3.5 [&>*]:break-inside-avoid">
              {/* #1014: provider + sub-agent controls are desktop-only. */}
              {!IS_LAN_PAGE && (<>
              <SettingsCard title="Providers" className="w-full mb-3.5">
              {providerOrder.length === 0 && (
                <p className="text-[11px] text-zinc-600">
                  No providers yet — add one below to start using the agent.
                </p>
              )}
              <div className="space-y-1.5">
                {providerOrder.map((name) => {
                  const p = providers[name]
                  const isOpen = expanded === name
                  const summary = p.savedKey
                    ? 'key saved'
                    : p.apiKeyInput
                      ? 'key entered'
                      : 'no key'
                  return (
                    <div
                      key={name}
                      className={`rounded ${isOpen ? 'bg-white/5 border border-white/10' : ''}`}
                    >
                      <div className="flex items-center gap-2.5 px-2.5 py-2">
                        <button
                          type="button"
                          className="flex min-w-0 flex-1 items-center gap-2 text-left"
                          onClick={() => setExpanded(isOpen ? null : name)}
                          aria-expanded={isOpen}
                          aria-label={`Toggle ${name} settings`}
                        >
                          <span className="truncate font-mono text-xs text-zinc-200">
                            {name}
                          </span>
                          {!isOpen && (
                            <span className="truncate font-mono text-[10px] text-zinc-600">{summary}</span>
                          )}
                          <span className="ml-auto shrink-0 text-[10px] text-zinc-500">
                            {isOpen ? '▾' : '▸'}
                          </span>
                        </button>
                      </div>
                      {isOpen && (
                        <div className="p-2.5">
                          <div className="mb-1.5 flex gap-1.5">
                            <input
                              className={`${settingsInputCls} min-w-0 flex-1`}
                              value={p.api_base}
                              onChange={(e) => patchProvider(name, { api_base: e.target.value })}
                              placeholder="https://api.openai.com/v1"
                              aria-label={`${name} API base URL`}
                            />
                            <select
                              className={`${settingsInputCls} w-36 shrink-0 px-1 text-[10px] text-zinc-300`}
                              value=""
                              onChange={(e) => applyPreset(name, e.target.value)}
                              aria-label={`Apply a preset to ${name}`}
                            >
                              <option value="">use preset…</option>
                              {Object.keys(presets).map((preset) => (
                                <option key={preset} value={preset}>
                                  {preset}
                                </option>
                              ))}
                            </select>
                          </div>
                          <input
                            type="password"
                            className={`${settingsInputCls} w-full`}
                            placeholder={p.savedKey ? 'key saved' : 'sk-... (optional for local)'}
                            value={p.apiKeyInput}
                            onChange={(e) => patchProvider(name, { apiKeyInput: e.target.value })}
                            aria-label={`${name} API key`}
                          />
                          {/* #1247: per-provider TLS opt-in for self-signed
                              certs (LAN llama.cpp behind a TLS proxy). */}
                          <label className="mt-2 flex items-start gap-2 text-[11px] text-zinc-400">
                            <input
                              type="checkbox"
                              className="mt-0.5 accent-blue-600"
                              checked={p.allowSelfSigned}
                              onChange={(e) => patchProvider(name, { allowSelfSigned: e.target.checked })}
                              aria-label={`Allow self-signed certificate for ${name}`}
                            />
                            <span>
                              allow self-signed certificate
                              <span className="block text-[10px] leading-relaxed text-zinc-600">
                                Skip TLS verification for this provider only — for
                                https endpoints fronted with a self-signed cert.
                                Leave off unless you know the endpoint is trusted.
                              </span>
                              {/* #1256: the waiver is bound to the endpoint it was
                                  approved for - a changed API base URL drops it until
                                  re-approval (a save re-binds). Say so while the draft
                                  endpoint differs from the saved, approved one. */}
                              {p.allowSelfSigned &&
                                p.apiBaseSaved !== undefined &&
                                p.apiBaseSaved !== p.api_base && (
                                  <span className="block text-[10px] leading-relaxed text-amber-400">
                                    The saved waiver covers a different API base URL —
                                    saving re-approves the trust waiver for this URL.
                                  </span>
                                )}
                            </span>
                          </label>
                          {/* Static system prompt is now unconditional for all providers (issue #390). */}
                          <div className="mt-2 flex justify-end">
                            <button
                              type="button"
                              className="text-[10px] text-red-400 hover:text-red-300"
                              onClick={() => setRemoveTarget(name)}
                            >
                              remove provider
                            </button>
                          </div>
                        </div>
                      )}
                    </div>
                  )
                })}
              </div>

              {/* add a provider: preset templates or a custom OpenAI-compatible URL */}
              <div className="mt-2.5 flex gap-1.5">
                <input
                  className={`${settingsInputCls} min-w-0 flex-1`}
                  placeholder="new provider name (or 'custom')"
                  value={newName}
                  onChange={(e) => setNewName(e.target.value)}
                  aria-label="New provider name"
                />
                <button
                  type="button"
                  className="shrink-0 rounded   px-2 text-[11px] text-zinc-300 hover:bg-zinc-800"
                  onClick={() => addProvider(newName)}
                >
                  + custom
                </button>
              </div>
              <div className="mt-1.5 flex flex-wrap gap-1">
                {Object.keys(presets).map((preset) => (
                  <button
                    key={preset}
                    type="button"
                    className="rounded   px-2 py-1 font-mono text-[10px] text-zinc-400 hover:bg-zinc-800 hover:text-zinc-200"
                    onClick={() => addProvider(providers[preset] ? `${preset}-2` : preset, preset)}
                  >
                    + {preset}
                  </button>
                ))}
              </div>
            </SettingsCard>

            {/* Sub-agent routing (#383): where spawn_agent children chat.
                '' = sub-agent: auto (inherit the parent's model); a picked
                value is a complete "provider::model" scope. Discovery comes
                from the same grouped /models probe the chat pickers use. */}
            <SettingsCard title="Sub-agent routing" className="w-full mb-3.5">
              <div className="flex items-center gap-2">
                <select
                  className={`${settingsInputCls} w-64 shrink-0 truncate px-1 font-mono text-[11px] text-zinc-300`}
                  value={subagentProvider}
                  onChange={(e) => setSubagentProvider(e.target.value)}
                  aria-label="Sub-agent model"
                  title={subagentProvider || 'Sub-agents inherit the parent chat model'}
                >
                  <option value="">{SUBAGENT_AUTO_LABEL}</option>
                  <ModelOptions byProvider={subagentByProvider} value={subagentProvider} />
                </select>
              </div>
              <p className="mt-1.5 text-[10px] leading-relaxed text-zinc-600">
                Model for sub-agents (spawn_agent) across all chats. Auto runs them
                on the parent conversation's own model. A per-chat override in the
                chat's model bar beats this; a scope naming a provider that is down
                or removed fails that spawn with an error.
              </p>
            </SettingsCard>
              </>)}
            {/* #988: browser thin-client hosting over the LAN (two-port
                topology - the desktop's own API binding never moves). */}
            <LanHostingSettingsCard />
              </div>
            </SettingsGroup>

            {/* #1014: voice/speech controls are desktop-only. */}
            {!IS_LAN_PAGE && (<>
            <SettingsGroup title="Speech" match="speech voice dictation whisper transcription push-to-talk hotkey cloud notification sounds read aloud narration kokoro briefings persona" filter={filter}>
              <div id="settings-section-speech" className="columns-2 gap-3.5 [&>*]:break-inside-avoid">
                <SettingsCard title="Voice dictation" className="w-full mb-3.5">
              <div className="mb-2.5 flex gap-1.5" role="radiogroup" aria-label="Transcription engine">
                {(['local', 'cloud'] as const).map((engine) => (
                  <button
                    key={engine}
                    type="button"
                    role="radio"
                    aria-checked={voiceDraft.engine === engine}
                    className={`flex-1 rounded   px-2 py-1.5 font-mono text-xs ${
                      voiceDraft.engine === engine
                        ? 'border-blue-600 bg-blue-600/15 text-zinc-100'
                        : ' text-zinc-400 hover:bg-zinc-800'
                    }`}
                    onClick={() => setVoiceDraft((d) => ({ ...d, engine }))}
                  >
                    {engine === 'local' ? 'local whisper' : 'cloud (BYOK)'}
                  </button>
                ))}
              </div>
              {voiceDraft.engine === 'local' ? (
                <p className="text-[10px] leading-relaxed text-zinc-600">
                  {voiceLocalReady ? (
                    <>
                      On-device engine ready — model{' '}
                      <span className="font-mono text-zinc-500">{voiceLocalModel}</span>. Audio never
                      leaves this machine.
                    </>
                  ) : (
                    <>
                      No local whisper engine found (packaged installs bundle one; this looks like a
                      dev run). Use cloud, or place a whisper.cpp CLI + ggml model under backend/.
                    </>
                  )}
                </p>
              ) : (
                <div className="space-y-1.5">
                  <input
                    className={`${settingsInputCls} w-full`}
                    value={voiceDraft.cloud_endpoint}
                    onChange={(e) => setVoiceDraft((d) => ({ ...d, cloud_endpoint: e.target.value }))}
                    placeholder="https://api.openai.com/v1  or  http://192.168.1.10:8080/inference"
                    aria-label="Cloud transcription endpoint"
                  />
                  <div className="flex gap-1.5">
                    <input
                      type="password"
                      className={`${settingsInputCls} min-w-0 flex-1`}
                      value={voiceDraft.cloud_key}
                      onChange={(e) => setVoiceDraft((d) => ({ ...d, cloud_key: e.target.value }))}
                      placeholder={voiceDraft.cloud_key_saved ? 'key saved (optional)' : 'API key (optional)'}
                      aria-label="Cloud transcription API key"
                    />
                    <input
                      className={`${settingsInputCls} w-28 shrink-0`}
                      value={voiceDraft.cloud_model}
                      onChange={(e) => setVoiceDraft((d) => ({ ...d, cloud_model: e.target.value }))}
                      placeholder="model (optional)"
                      aria-label="Cloud transcription model"
                    />
                  </div>
                  <p className="text-[10px] leading-relaxed text-zinc-600">
                    OpenAI-compatible /audio/transcriptions endpoint (base URL is fine) or a
                    whisper.cpp server /inference URL. Key and model are optional. Recordings are
                    sent to that server.
                  </p>
                </div>
              )}

              {/* #988 degradation: system-wide hotkeys are a Tauri
                  capability; on a LAN page the capture row is a dead
                  control, so it does not render there at all. */}
              {!IS_LAN_PAGE && (
              <div className="mt-2.5   pt-2.5">
                <div className="mb-1.5 flex items-center gap-1.5">
                  <span className="text-[10px] text-zinc-500">Push-to-talk</span>
                  <button
                    type="button"
                    className={`shrink-0 rounded   px-2 py-1 font-mono text-xs ${
                      capturingHotkey
                        ? 'border-blue-600 bg-blue-950/40 text-blue-200'
                        : ' text-zinc-400 hover:bg-zinc-800'
                    }`}
                    onClick={() => setCapturingHotkey(true)}
                    aria-label="Record push-to-talk hotkey"
                  >
                    {capturingHotkey ? 'press keys…' : voiceDraft.ptt_hotkey || 'set hotkey'}
                  </button>
                  <button
                    type="button"
                    className="rounded   px-2 py-1 text-xs text-zinc-500 hover:bg-zinc-800"
                    onClick={() => setVoiceDraft((d) => ({ ...d, ptt_hotkey: '' }))}
                    aria-label="Disable push-to-talk hotkey"
                  >
                    off
                  </button>
                </div>
                <p className="text-[10px] leading-relaxed text-zinc-600">
                  Hold the key to record, release to transcribe and send — works system-wide, even
                  when YAAH is in the background. Pressing it stops a running turn first; with a
                  question card up, the transcript answers it. Esc cancels capture; "off" disables.
                </p>
              </div>
              )}
            </SettingsCard>

            <SettingsCard title="Notification sounds" className="w-full mb-3.5">
              <label className="flex items-center gap-2 text-xs text-zinc-300">
                <input
                  type="checkbox"
                  className="accent-blue-600"
                  checked={ttsDraft.sounds_enabled}
                  onChange={(e) => {
                    setSoundsEnabled(e.target.checked)
                    setTtsDraft((d) => ({ ...d, sounds_enabled: e.target.checked }))
                  }}
                />
                Chime when a run finishes and when a question needs an answer
              </label>
              <p className="mt-1.5 text-[10px] leading-relaxed text-zinc-600">
                Run-finished chimes for every chat, background ones included. The
                question chime only plays while the window is unfocused — when
                focused, the card itself is the signal.
              </p>
            </SettingsCard>
              </div>
            </SettingsGroup>

            {/* #295 briefings + the narration card share one Speech group (V1
                regroup); the fragment keeps them as two sibling columns items. */}
            <>
            <SaySettingsCard
              sayEmissions={ttsDraft.say_emissions}
              sayInChat={ttsDraft.say_in_chat}
              sayPersona={ttsDraft.say_persona}
              onSayEmissions={(v) => setTtsDraft((d) => ({ ...d, say_emissions: v }))}
              onSayInChat={(v) => setTtsDraft((d) => ({ ...d, say_in_chat: v }))}
              onSayPersona={(v) => setTtsDraft((d) => ({ ...d, say_persona: v }))}
            />

            <SettingsCard title="Read aloud" className="w-full mb-3.5">
              <div className="mb-2.5 flex gap-1.5" role="radiogroup" aria-label="Narration engine">
                {(['local', 'remote'] as const).map((engine) => (
                  <button
                    key={engine}
                    type="button"
                    role="radio"
                    aria-checked={ttsDraft.engine === engine}
                    className={`flex-1 rounded   px-2 py-1.5 font-mono text-xs ${
                      ttsDraft.engine === engine
                        ? 'border-blue-600 bg-blue-600/15 text-zinc-100'
                        : ' text-zinc-400 hover:bg-zinc-800'
                    }`}
                    onClick={() => setTtsDraft((d) => ({ ...d, engine }))}
                  >
                    {engine === 'local' ? 'local (on-device)' : 'remote (OpenAI-compatible)'}
                  </button>
                ))}
              </div>
              {ttsDraft.engine === 'remote' && (
                <div className="mb-2.5 space-y-1.5">
                  <div className="flex gap-1.5" role="radiogroup" aria-label="Remote narration dialect">
                    {(['openai', 'moss'] as const).map((api) => (
                      <button
                        key={api}
                        type="button"
                        role="radio"
                        aria-checked={ttsDraft.remote_api === api}
                        className={`flex-1 rounded px-2 py-1 font-mono text-xs ${
                          ttsDraft.remote_api === api
                            ? 'border-blue-600 bg-blue-600/15 text-zinc-100'
                            : 'text-zinc-400 hover:bg-zinc-800'
                        }`}
                        onClick={() => setTtsDraft((d) => ({ ...d, remote_api: api }))}
                      >
                        {api === 'openai' ? 'OpenAI-compatible' : 'MOSS'}
                      </button>
                    ))}
                  </div>
                  <input
                    className={`${settingsInputCls} w-full`}
                    value={ttsDraft.endpoint}
                    onChange={(e) => setTtsDraft((d) => ({ ...d, endpoint: e.target.value }))}
                    placeholder={ttsDraft.remote_api === 'moss' ? 'http://herp.local' : 'http://herp.local:8081  or  https://api.openai.com'}
                    aria-label="Remote narration endpoint"
                  />
                  {ttsDraft.remote_api === 'openai' && (
                    <div className="flex gap-1.5">
                      <input
                        type="password"
                        className={`${settingsInputCls} min-w-0 flex-1`}
                        value={ttsDraft.key}
                        onChange={(e) => setTtsDraft((d) => ({ ...d, key: e.target.value }))}
                        placeholder={ttsDraft.key_saved ? 'key saved (optional)' : 'API key (optional)'}
                        aria-label="Remote narration API key"
                      />
                      <RemoteModelField
                        modelDraft={ttsDraft.model}
                        models={remoteModelList}
                        probing={remoteProbing}
                        onChange={(v) => setTtsDraft((d) => ({ ...d, model: v }))}
                      />
                    </div>
                  )}
                  {ttsDraft.remote_api === 'moss' && (
                    <div className="flex gap-1.5">
                      <select
                        className={`${settingsInputCls} w-full`}
                        value={ttsDraft.moss_lang}
                        onChange={(e) => setTtsDraft((d) => ({ ...d, moss_lang: e.target.value }))}
                        aria-label="MOSS language"
                      >
                        {[
                          ['en', 'English'],
                          ['zh', 'Chinese'],
                          ['nl', 'Dutch'],
                          ['fr', 'French'],
                          ['de', 'German'],
                          ['it', 'Italian'],
                          ['es', 'Spanish'],
                          ['pt', 'Portuguese'],
                          ['sv', 'Swedish'],
                          ['da', 'Danish'],
                        ].map(([code, label]) => (
                          <option key={code} value={code}>{label}</option>
                        ))}
                      </select>
                      <RemoteVoiceField
                        voiceDraft={ttsDraft.moss_ref}
                        voices={remoteVoiceList}
                        probing={remoteProbing}
                        onChange={(v) => {
                          setTtsDraft((d) => ({ ...d, moss_ref: v }))
                          setTtsDraft((d) => ({ ...d, voice: v }))
                        }}
                      />
                    </div>
                  )}
                  <p className="text-[10px] leading-relaxed text-zinc-600">
                    {ttsDraft.remote_api === 'moss'
                      ? 'MOSS job API — the base URL is used as-is, with /api/moss paths appended. The voice picker lists reference clips from the server; an empty value is reference-less.'
                      : 'Standard OpenAI-compatible /v1/audio/speech endpoint — a base URL is fine (the path is appended). Sentence chunks are sent to that server; the key goes there and nowhere else. Voices (/voices) and models (/v1/models) are probed from the drafts above; CPU-served models can take minutes per chunk, so the first test may be slow.'}
                  </p>

                </div>
              )}
              {!ttsModelReady && ttsDraft.engine === 'local' ? (
                <div>
                  <p className="mb-1.5 text-[10px] leading-relaxed text-zinc-600">
                    The agent can read its responses aloud with an on-device voice (Kokoro —
                    nothing leaves this machine). One-time download:
                  </p>
                  {ttsDownloading ? (
                    <div className="rounded   bg-zinc-800/40 px-2 py-1.5">
                      <div className="mb-1 flex justify-between font-mono text-[10px] text-zinc-400">
                        <span>downloading voice model…</span>
                        <span>{ttsDlPct !== null ? `${ttsDlPct}%` : ''}</span>
                      </div>
                      <div className="h-1 overflow-hidden rounded bg-zinc-700">
                        <div
                          className="h-full bg-blue-500 transition-all"
                          style={{ width: `${ttsDlPct ?? 0}%` }}
                        />
                      </div>
                    </div>
                  ) : (
                    <button
                      type="button"
                      className="rounded   px-2 py-1 text-xs text-zinc-300 hover:bg-zinc-800"
                      onClick={() => {
                        setTtsDownloading(true)
                        setTtsDlErr(null)
                        ttsDownload((p) => {
                          if (p.stage === 'download' && p.total) {
                            setTtsDlPct(Math.round(((p.received ?? 0) / p.total) * 100))
                          } else if (p.stage === 'extract') {
                            setTtsDlPct(null)
                          } else if (p.stage === 'done') {
                            setTtsModelReady(true)
                            setTtsDownloading(false)
                            useTts.getState().setReady(true) // un-hide the header toggle
                          } else if (p.stage === 'error') {
                            setTtsDownloading(false)
                            setTtsDlErr(p.detail || 'download failed')
                          }
                        })
                          .then(() => setTtsDownloading(false))
                          .catch((e) => {
                            setTtsDownloading(false)
                            setTtsDlErr(errorMessage(e))
                          })
                      }}
                    >
                      Download voice model (~126 MB)
                    </button>
                  )}
                  {ttsDlErr && <p className="mt-1 text-[10px] text-red-400">{ttsDlErr}</p>}
                </div>
              ) : (
                <div className="space-y-1.5">
                  <div className="flex gap-1.5">
                    {ttsDraft.engine === 'local' ? (
                    <select
                      className={`${settingsInputCls} w-full`}
                      value={ttsDraft.voice}
                      onChange={(e) => setTtsDraft((d) => ({ ...d, voice: e.target.value }))}
                      aria-label="Read-aloud voice"
                    >
                      <optgroup label="American English — female">
                        {['af_alloy', 'af_aoede', 'af_bella', 'af_heart', 'af_jessica', 'af_kore', 'af_nicole', 'af_nova', 'af_river', 'af_sarah', 'af_sky'].map((v) => (
                          <option key={v} value={v}>{v}</option>
                        ))}
                      </optgroup>
                      <optgroup label="American English — male">
                        {['am_adam', 'am_echo', 'am_eric', 'am_fenrir', 'am_liam', 'am_michael', 'am_onyx', 'am_puck', 'am_santa'].map((v) => (
                          <option key={v} value={v}>{v}</option>
                        ))}
                      </optgroup>
                      <optgroup label="British English — female">
                        {['bf_alice', 'bf_emma', 'bf_isabella', 'bf_lily'].map((v) => (
                          <option key={v} value={v}>{v}</option>
                        ))}
                      </optgroup>
                      <optgroup label="British English — male">
                        {['bm_daniel', 'bm_fable', 'bm_george', 'bm_lewis'].map((v) => (
                          <option key={v} value={v}>{v}</option>
                        ))}
                      </optgroup>
                    </select>
                    ) : null}
                    {ttsDraft.engine === 'remote' && ttsDraft.remote_api === 'openai' && (
                      <RemoteVoiceField
                        voiceDraft={ttsDraft.voice}
                        voices={remoteVoiceList}
                        probing={remoteProbing}
                        onChange={(v) => setTtsDraft((d) => ({ ...d, voice: v }))}
                      />
                    )}
                    <button
                      type="button"
                      className="shrink-0 rounded   px-2 py-1 text-xs text-zinc-300 hover:bg-zinc-800"
                      title="Preview this voice"
                      aria-label="Preview voice"
                      onClick={() => previewVoice(ttsDraft.voice, ttsDraft.speed)}
                    >
                      ▶
                    </button>
                  </div>
                  <div className="flex items-center gap-2">
                    <span className="shrink-0 text-[10px] text-zinc-500">speed</span>
                    <input
                      type="range"
                      min="0.5"
                      max="2"
                      step="0.05"
                      value={ttsDraft.speed}
                      onChange={(e) => setTtsDraft((d) => ({ ...d, speed: Number(e.target.value) }))}
                      className="flex-1 accent-blue-500"
                      aria-label="Speaking rate"
                    />
                    <span className="w-10 shrink-0 text-right font-mono text-[10px] text-zinc-400">
                      {ttsDraft.speed.toFixed(2)}×
                    </span>
                  </div>
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      className="shrink-0 rounded   px-2 py-1 text-xs text-zinc-300 hover:bg-zinc-800 disabled:opacity-50"
                      disabled={ttsTestState === 'busy'}
                      onClick={async () => {
                        setTtsTestState('busy')
                        setTtsTestResult(null)
                        setTtsTestOk(false)
                        try {
                          await ttsTest(
                            ttsDraft.voice,
                            ttsDraft.speed,
                            ttsDraft.engine,
                            effectiveModel,
                          )
                          setTtsTestResult('ok — synthesis worked')
                          setTtsTestOk(true)
                        } catch (e) {
                          const err = e as Error & { status?: number }
                          setTtsTestResult(err.message ?? String(err))
                          setTtsTestOk(err.status === undefined)
                        } finally {
                          setTtsTestState('idle')
                        }
                      }}
                      aria-label="Test narration"
                    >
                      {ttsTestState === 'busy' ? 'testing…' : 'Test'}
                    </button>
                    {ttsTestResult && (
                      <span
                        className={`min-w-0 flex-1 break-words font-mono text-[10px] ${
                          ttsTestOk ? 'text-emerald-400' : 'text-red-400'
                        }`}
                      >
                        {ttsTestResult}
                      </span>
                    )}
                  </div>
                  <p className="text-[10px] leading-relaxed text-zinc-600">
                    Reads each finished response aloud (prose only — code is skipped). Toggle
                    anytime with the speaker button under the chat.{' '}
                    {ttsDraft.engine === 'local'
                      ? 'The voice model stays on this machine.'
                      : 'A failed chunk is skipped — the text stays visible.'}
                  </p>
                </div>
              )}
              {ttsUiError && (
                <p className="mt-2 text-[10px] text-red-400">Read-aloud error: {ttsUiError}</p>
              )}
            </SettingsCard>
            </>
            </>)}

            <SettingsGroup title="System" match="system sandbox memory remote hosting interface step budget windows-mcp mcp image generation" filter={filter}>
              <div id="settings-section-system" className="columns-2 gap-3.5 [&>*]:break-inside-avoid">
                {!isWindowsPlatform() || IS_LAN_PAGE ? null : (<>
                    <SettingsCard title="Windows Sandbox" className="w-full mb-3.5">
                      <SandboxSettingsCard />
                    </SettingsCard>
                    <SettingsCard title="Windows-MCP" className="w-full mb-3.5">
                      <McpSettingsCard />
                    </SettingsCard>
                  </>)}

                {!IS_LAN_PAGE && (<SettingsCard title="Memory" className="w-full mb-3.5">
                  <MemoryToggle />
                </SettingsCard>)}

                <SettingsCard title="Remote hosting" className="w-full mb-3.5">
              <div className="space-y-1.5">
                <label className="flex items-center gap-2 text-xs text-zinc-300">
                  <input
                    type="checkbox"
                    className="accent-blue-600"
                    checked={remoteDraft.hosting_enabled}
                    onChange={(e) => setRemoteDraft((d) => ({ ...d, hosting_enabled: e.target.checked }))}
                  />
                  Let other YAAH instances on this network use this machine
                </label>
                <div className="flex gap-1.5">
                  <input
                    className={`${settingsInputCls} min-w-0 flex-1`}
                    type="password"
                    value={remoteDraft.passphrase}
                    onChange={(e) => setRemoteDraft((d) => ({ ...d, passphrase: e.target.value }))}
                    placeholder="passphrase (required to accept remote tools)"
                    aria-label="Hosting passphrase"
                  />
                  <input
                    className={`${settingsInputCls} w-32 shrink-0`}
                    value={remoteDraft.display_name}
                    onChange={(e) => setRemoteDraft((d) => ({ ...d, display_name: e.target.value }))}
                    placeholder="display name (optional)"
                    aria-label="Host display name"
                  />
                </div>
                <p className="text-[10px] leading-relaxed text-zinc-600">
                  Workspace tools (shell, files, git) of a connected client run on this machine's
                  home directory — set a passphrase before accepting the firewall prompt. Other
                  devices appear next to the chatbox automatically.
                </p>
              </div>
            </SettingsCard>

            <ImageGenSettingsCard imageGen={imageGen} onChange={setImageGen} />

            <SettingsCard title="Interface" className="w-full mb-3.5">
              {/* #171: live slider — each move previews immediately via the
                  ui-scale-changed event; Save persists (see save()). */}
              <InterfaceScaleCard
                scale={uiScale}
                // `saving` too (return trip #2): save() captures the scale at
                // click time — a mid-save drag would preview a value the
                // save-completion then overwrites, silently losing it.
                disabled={!loaded || saving}
                onChange={(s) => {
                  setUiScale(s)
                  // #1014 review round: a new drag clears a stale save error
                  setErr(null)
                // preview dirties the live zoom; unmount restores the
                // last-saved value unless a Save lands first (#171)
                scaleDirtyRef.current = true
                  // Preview-while-dragging: App.tsx applies the quantized
                  // zoom on this event without waiting for Save.
                  window.dispatchEvent(new CustomEvent('ui-scale-changed', { detail: { scale: s } }))
                }}
              />
              {/* #1014: on a LAN page the full-form Save is hidden, so the
                  interface scale gets its own allowlisted save path. */}
              {IS_LAN_PAGE && (
                <button
                  type="button"
                  className="mt-2 rounded bg-blue-600 px-3 py-1 text-xs font-medium text-white hover:bg-blue-500 disabled:opacity-50"
                  disabled={!loaded || saving}
                  onClick={async () => {
                    setSaving(true)
                    // CodeRabbit round-2: clear a stale save error on
                    // retry, not only on a new drag (the slider's onChange).
                    setErr(null)
                    try {
                      await updateConfig({ ui_scale: uiScale })
                      scaleSavedRef.current = uiScale
                      scaleDirtyRef.current = false
                    } catch (e) {
                      setErr(`Could not save the interface scale: ${e instanceof Error ? e.message : String(e)}`)
                    } finally {
                      setSaving(false)
                    }
                  }}
                >
                  Save scale
                </button>
              )}
            </SettingsCard>

            {/* Global agent step budget (issue #838): the cap applied to
                every model without its own per-model entry. Per-model rows
                in the Providers editor override this; 0 = unlimited. */}
            <StepBudgetSettingsCard
              draft={maxStepsDraft}
              onChange={setMaxStepsDraft}
            />
              {/* #1014 review round: on a LAN page the full-form Save is
                  hidden and "Save scale" ships only ui_scale, so the
                  displayed Max steps draft needs its own allowlisted
                  save path (max_steps is on the LAN config allowlist).
                  Desktop keeps the single full-form Save. */}
              {IS_LAN_PAGE && (
                <button
                  type="button"
                  className="mt-2 rounded bg-blue-600 px-3 py-1 text-xs font-medium text-white hover:bg-blue-500 disabled:opacity-50"
                  disabled={!loaded || saving || maxStepsDraft === ''}
                  onClick={async () => {
                    setSaving(true)
                    try {
                      await updateConfig({
                        max_steps: maxStepsDraft === '' ? undefined : maxStepsDraft,
                      })
                      setErr(null)
                    } catch (e) {
                      setErr(`Could not save the step budget: ${e instanceof Error ? e.message : String(e)}`)
                    } finally {
                      setSaving(false)
                    }
                  }}
                >
                  Save step budget
                </button>
              )}
              </div>
            </SettingsGroup>

            <SettingsGroup title="Agents" match="agents scheduled browser control" filter={filter}>
              <div id="settings-section-agents" className="space-y-6">
            <SettingsCard title="Scheduled agents" className="w-full">
              <AgentsSettingsSection />
            </SettingsCard>
              {/* Windows-only (#635): the Linux build omits the section. */}
            <BrowserControlSettingsCard />
              </div>
            </SettingsGroup>
          </div>
        </div>

        {/* Pinned footer: errors and the save state never scroll away.
            A definite height is required: the flex column must have a fixed
            total so the scroll container (flex-1) is sized against it and
            clips when content overflows. A fixed footer height is what makes
            the column have a definite total in the first place. */}
        <div className="flex h-14 shrink-0 items-center justify-between gap-3   px-4 py-3">
          <div className="min-w-0 flex-1">
            {err && <p className="text-xs leading-relaxed text-red-400">{err}</p>}
          </div>
          <div className="flex shrink-0 gap-2">
            <button
              type="button"
              className="rounded   px-3 py-1.5 text-xs text-zinc-300 hover:bg-zinc-800"
              onClick={onClose}
            >
              Cancel
            </button>
            {/* #1014: the full-form Save sends provider keys, voice, and
                more in one request — a paired browser may not reach those
                routes. On a LAN page the Save button is hidden; the
                allowlisted settings (ui_scale, reasoning_effort) save
                through their own updateConfig calls. */}
            {!IS_LAN_PAGE && (
            <button
              type="button"
              className="rounded bg-blue-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-blue-500 disabled:opacity-50"
              disabled={saving || !loaded}
              title={loaded ? undefined : 'Settings are still loading'}
              onClick={save}
            >
              {saving ? 'Saving…' : 'Save'}
            </button>
            )}
          </div>
        </div>
      </div>
      {removeTarget && (
        <ConfirmDialog
          title="Remove provider?"
          body={`"${removeTarget}" will be removed when you Save, and its saved API key will be deleted from config.json. You would need to re-enter the key to use it again.`}
          confirmLabel="Remove"
          onCancel={() => setRemoveTarget(null)}
          onConfirm={() => {
            removeProvider(removeTarget)
            setRemoveTarget(null)
          }}
        />
      )}
    </div>
  )
}
