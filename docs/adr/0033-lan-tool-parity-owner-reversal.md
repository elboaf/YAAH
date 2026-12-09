# LAN tool parity: a paired browser runs tools like the desktop it pairs to

**Status:** Accepted (2026-12-09, owner decision; supersedes ADR-0032's
tool ban and config carve-out)

## Context

ADR-0032 narrowed the paired LAN browser to a control surface: it may
NOT run tools directly, and `access_mode` was deliberately kept off the
LAN config allowlist so a phone could not switch its own run approvals
off. #1101 was filed against the routes ADR-0032's rule left unlisted
(the branch-checkout routes), reading the general tool ban over an
incomplete refusal list.

The owner reviewed that stance and rejected its premise: the LAN
hosted client is meant to have FULL PARITY with the desktop client it
pairs to. The narrowing's tool ban and its access-mode carve-out were
protecting a boundary the owner does not want. What the owner kept
desktop-only is SERVER ADMINISTRATION — pairing, hosting, credentials,
secrets — not workspace use.

## Decision

- **Tool-running routes are open on the LAN listener.** `POST
  /api/remote/exec` and `DELETE /api/files` leave the refusal set; a
  paired browser runs workspace tools like the desktop UI does. The
  branch-checkout routes (#1101) are working as intended under this
  stance — the issue closes wontfix.
- **The interceptor namespace stays refused** (409,
  `lan_control_surface_only`). Browser control of the host's Chrome is
  a desktop-side surface, not a workspace tool; ADR-0032's refusal of
  it stands.
- **`access_mode` joins the `PUT /api/config` LAN allowlist.** A paired
  browser manages its own run approvals, at the owner's explicit
  direction. The allowlist is now: `ui_scale`, `reasoning_effort`,
  `active_provider`, `max_steps`, `access_mode`.
- **Server administration stays desktop-only:** pairing/passphrase,
  LAN hosting, provider keys/secrets, memory, sub-agent routing,
  scheduled-agent writes, and the interceptor install flow.

## Consequences

- ADR-0032's decision text ("may NOT ... run tools directly" and the
  access-mode line) no longer reflects the trust model; its other
  refusals (interceptor, agents-admin writes, hosting/passphrase) are
  unaffected and still current.
- A paired phone can move the desktop's checked-out branch and delete
  workspace files with no approval step. The trust anchor is pairing
  itself: a paired device is trusted with the workspace.
- The phone UI's access-mode control was already ungated (`IS_LAN_PAGE`
  does not hide it); it now persists from a LAN page instead of
  403-ing.
