# ADR 0027: Host-side Windows-MCP control — the agent may drive this PC, opt-in, hook-free

Date: 2026-12-01
Status: Accepted (supersedes ADR 0013)
Driven by: #958 / #959 (user decision: full host control is the goal), #299 (the constraint that shaped 0013)

## Context

ADR 0013 (2026-10-05) removed YAAH's host-side computer-use stack
entirely — "YAAH gets out of the business of touching the host desktop
at all." The reason was specific: the old stack ran RESIDENT
`WH_MOUSE_LL` / `WH_KEYBOARD_LL` hooks plus a pynput listener in the
backend process, and when a pytest run saturated the cores the
hook-hosting thread was starved and the cursor hitched system-wide
(#299). A `test_issue_339_no_input_hooks.py` tripwire was committed to
keep the surface out.

The user has now explicitly decided the end goal is "YAAH can control
the Windows PC it runs on" (#958), and chose "full host control" as the
trust level (#959). At the same time windows-mcp 0.9.0 (vendored in
#960) ships its OWN host-control surface with its own guardrail
machinery (control coordinator, takeover overlay, consent policy), so
the capability can be re-introduced without re-introducing the exact
machinery that caused #299.

## Decision

**The agent may drive the host desktop through the vendored
windows-mcp server, running on the host as a backend-managed child
process. It is opt-in and hook-free at rest.**

Concretely:

1. **A separate process, not backend code.** The host server is
   `python -m windows_mcp serve` on the TOOLKIT's Python (the frozen
   `backend.exe` does not carry fastmcp). It is started by
   `backend/agent/host_mcp.py` (child of the backend, taskkill'd with
   the backend). The backend's import graph therefore never pulls
   comtypes/fastmcp — the #339 tripwire (no hook machinery in backend
   source, no host desktop tools in the registry) keeps passing: the
   host surface is an MCP endpoint the loop points the model at,
   exactly like the sandbox's `mcp.json` is pointed at.
2. **Loopback + bearer only.** Bound to `127.0.0.1` on a random free
   port with a random bearer key (per start). Connection info is
   surfaced to the model through the prompt section only while the
   server is running, the same way the sandbox surfaces `mcp.json`.
   No LAN/remote exposure: control is local to the machine.
3. **Off by default, behind two switches.** `mcp.enabled` (#961
   master, default ON) AND `mcp.host.enabled` (this capability,
   default **OFF**). The first enable is an explicit user act in
   Settings. The sandbox GUI layer rides only on the master switch —
   0013's surviving surface is unaffected by this sub-flag.
4. **No LL input hooks at rest.** The host server starts with
   `control.enabled = false` in its config, so 0.9.0's control
   coordinator never installs `WH_MOUSE_LL` / `WH_KEYBOARD_LL` at
   boot — the exact machinery behind #299 is not present. The
   takeover overlay and consent flow are OUT OF SCOPE for this ADR.
   Because the coordinator is disabled, there is NO automatic
   physical-input takeover: moving the mouse or typing does NOT end
   an agent session by itself. The safety nets while host control
   runs are: the agent's own instruction to stop and wait when the
   user works on the desktop (prompt section), the chat stop button
   (ends the TURN; it does not stop the server), and Settings
   (uncheck host control, or Stop from the MCP host status — that
   kills the server and revokes its key).
5. **Lifecycle:** per-backend-process, not per-turn. Started lazily
   on the first turn after enabling (background, non-blocking), lives
   until the backend exits or the user stops it. Config switches are
   NOT cached: `load_config()` rereads the saved file on every call,
   and both host startup and prompt construction recheck them — so a
   flip takes effect at the NEXT EVALUATION, not the next backend
   start. Enabling starts the server on a later turn; disabling
   stops a running host server when the next prompt is built. The
   sandbox VM is different: its bootstrap (and therefore whether the
   sandbox-side windows-mcp server runs at all) is written at spawn
   time, so the sandbox master switch is a per-boot power switch.

## Threat model (explicit, per #959's request)

- **Who can drive the desktop:** only the agent loop of this machine's
  YAAH backend, over loopback with a per-start key. Other local
  processes would need the key AND the port; the key is in
  `~/.yaah/mcp-host.json` (user-writable, user-readable — same trust
  as the backend's own config).
- **What the agent can do:** screenshot, enumerate windows, move/click
  the mouse, type, launch apps, run shell commands via the server's
  PowerShell tool. That is, the agent can do anything a logged-in
  user's hands can do on this desktop. This is BY DESIGN — the user
  chose full host control.
- **Failure modes:** a confused agent can click the wrong thing, close
  a window, or type into the wrong app. Mitigations: (a) the prompt
  section steers disposable/exploratory work to the sandbox VM first;
  (b) the user's physical input takes priority in practice — the agent
  is instructed to stop when the user works on the desktop, but no
  hook-driven takeover ends the session (the control coordinator is
  disabled); (c) the chat stop button ends the TURN (not the server;
  the harness or Settings stops the server); (d) everything
  the agent does is visible in the chat transcript (tool calls +
  results), so a wrong action is auditable after the fact.
- **Residual risk accepted:** the agent is NOT confined to a single
  window or app, and there is no per-action confirmation gate. The
  user accepted this trade in the #959 triage; it can be revisited
  (e.g. a per-action consent flow) without changing the transport.

## Consequences

- #299's primary suspect (resident LL hooks in the backend) remains
  structurally eliminated: the backend never hosts hooks, and the
  host server runs hooks only if `control.enabled` were turned on —
  which YAAH never does in its generated config. If #299-class
  hitches reappear, the host server process is the only new suspect
  and it is killable independently.
- The #339 tripwire is untouched by design: it guards the BACKEND
  import graph and registry, and this ADR keeps both hook-free.
- New files: `backend/agent/host_mcp.py` (lifecycle), one prompt
  section, two API routes (`/api/mcp-host/status`, `/api/mcp-host/stop`),
  one Settings checkbox, and the `mcp.host.enabled` config key.
- The prompt-manifest matrix is unchanged: the host section renders
  only while the server is running (it is absent from every manifest
  render, whose config is a throwaway dir with the flag at its OFF
  default).
