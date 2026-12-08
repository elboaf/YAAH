# LAN control-surface narrowing: paired browser reach is control + safe settings, not administration

**Status:** Accepted (2026-12-08, owner decision from the #1014 grill
session). PARTIALLY SUPERSEDED by ADR-0033 (2026-12-09): the tool ban
and the access-mode carve-out below are reversed — a paired browser has
tool parity and manages its own run approvals. The interceptor refusal,
the agents-admin refusal, and the hosting/passphrase guards stand.

## Context

ADR-0028 and the #988 spec (decision D1) established that a paired LAN
browser is "local-equivalent for this instance" — it reaches the same
routes the desktop UI reaches. That was written when the APK client was
the primary thin-client consumer and the `/api/remote/host/*` surface was
still live.

The #1014 grill session narrowed that trust model. A paired browser may
chat, start/stop runs, answer questions, and change its own display and
model defaults. It may NOT change secrets, pairing, hosting, installed
software, scheduled-agent admin, or run tools directly.

Three facts drove the narrowing:

1. The APK client (the original consumer of the host surface) is being
   deleted by #1090 (its ADR-0031 lands with that PR). The phone browser
   starts turns through the normal
   desktop route `POST /api/agent/{id}`, not through `/api/remote/host/*`.
2. `POST /api/remote/exec` (workspace tools: bash, powershell,
   read/write/delete/spawn) was reachable by a paired browser through the
   same `remote_peer` clearing that opened the host surface — an
   unintended tool-running reach.
3. `PUT /api/config` from a paired browser could write provider API keys,
   voice credentials, and the access-mode gate — settings that are
   desktop-administration, not phone-control.

## Decision

D1 is narrowed: a paired browser is a **control surface**, not an
**administration surface**. The LAN listener (`request.scope["yaah.lan_listener"]`)
is the gate key. Specifically:

- **Deleted:** the four `/api/remote/host/*` routes and their test file
  (#1014). The paired browser's real turn path is `POST /api/agent/{id}`.
- **Refused on the LAN listener (409):** `/api/interceptor/*` (all
  methods, reads included) and `/api/remote/exec`. A remote PEER keeps
  `/api/remote/exec` — that is the peer's only tool-running path and it
  arrives on the primary listener, not the LAN listener.
  Recorded after the 2026-12-08 review round: `DELETE /api/files` is
  ALSO refused on the LAN listener - workspace file deletion is a
  tool-running reach (the tool ban above names delete), with no
  explicit exception. The file-tree context menu that uses the route
  is desktop-side.
- **Scheduled-agent administration refused on the LAN listener (409,
  `lan_agents_desktop_only`):** writes to the agent namespace -
  `POST /api/agents`, `PATCH`/`DELETE /api/agents/{id}`, standing
  instruction writes, and `PUT /api/agents/retry`. Reads (`GET`
  list/get/tape), `POST /api/agents/{id}/run`, and the per-agent
  `model-effort` patch stay permitted: a paired browser may run and
  steer agents, not reconfigure them.
- **Allowlisted on `PUT /api/config` from the LAN listener:** only
  `ui_scale`, `reasoning_effort`, `active_provider`, `max_steps`. Any
  other key in the same request refuses the whole request (403,
  `settings_desktop_only`). `access_mode` is NOT on the list — a phone
  must not switch its own run approvals off. The existing per-key codes
  for `lan_hosting` and `remote.passphrase` stay as a second layer on
  the primary listener (peer) path.
- **Frontend:** the full-form Save button, provider controls, sub-agent
  routing, and voice/speech controls are hidden on LAN pages. The
  interface-scale slider gets its own allowlisted save path (`Save
  scale` button) so it still works from a phone.

## Consequences

- The #988 D1 "same route reach the desktop UI has" is no longer
  accurate. A paired browser reaches a SUBSET of desktop routes.
- The `/api/remote/host/*` namespace is gone. Any future client that
  needs host-run control must use the normal `/api/agent/{id}` path.
- A future per-device preference (phone changes its own model without
  changing the desktop default) is a later feature, not part of this
  narrowing.
