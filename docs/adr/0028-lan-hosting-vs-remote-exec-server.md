# ADR 0028: The two hosts - LAN hosting vs the remote-exec server

Date: 2026-12-05
Status: Accepted
Driven by: #988 (LAN hosting), #1001 (the follow-up that exposed the name collision), PRs #991/#1003

## Context

Two shipped features both say "host", and issues keep conflating them.
**LAN hosting** (#988) is the desktop app's thin-client listener (default
port 8766). The **remote-exec server** (SERVER-SETUP.md) is the packaged
`yaah-server-setup` service (port 8765). Their ports are neighbors, both
read the same `config.json`, and #1001's body attributed
`scripts/backend_entry.py` (the desktop sidecar) to the server package.
During the #1001 grill the same collision almost fired in the other
direction: the headless server was nearly handed code changes it does
not need.

Facts verified at HEAD after #1003 (these are shared-code behavior, not
promises): the LAN listener starts in the shared lifespan from the
stored `lan_hosting` block, so EVERY process serving `backend.main:app`
- desktop sidecar and server alike - honors it on boot. Pairing and
device management are plain app routes, so they work on a server box
the day an operator hand-enables hosting. The "desktop-only" settings
guard is enforced per request by the peer header or the LAN listener's
scope marker (`PUT /api/config` -> 403 `lan_hosting_desktop_only` /
`remote_passphrase_desktop_only`): any loopback caller on the API port
holds full settings authority. There is no desktop identity in the
check.

## Decision

**Two names, one boundary.**

1. **LAN hosting** - the desktop's thin-client feature: a second
   listener (default port 8766) serving the built `dist/` and the same
   API app, per-device pairing tokens (`~/.yaah/lan_sessions.json`),
   optional dedicated pairing passphrase, with the Connect passphrase
   as the fallback pairing secret. Off by default; `YAAH_NO_HOSTING=1`
   forces it off for that run.
2. **Remote-exec server** - the packaged service built from
   `scripts/server_entry.py`: peer host for desktop instances, port
   8765, secret = the Connect passphrase. It ships no thin-client UI,
   and the LAN hosting feature changes nothing about it.

**The server stays exactly as shipped** (#1001 is resolved docs-only).
Enabling hosting on a server box is a configuration act - hand-edit
`~/.yaah/config.json` (or `PUT /api/config` over loopback, which
hot-applies), restart the service, add a one-time firewall rule for
the LAN port. A browser on that listener gets the API and pairing, and
the plain-text "no frontend build" page: the package deliberately
ships no `dist/` (single-artifact contract).

**Settings authority rides the API listener's scope, not a device
class.** The guard is per request; design future surfaces against that
rule, not against the word "desktop".

## Consequences

- SERVER-SETUP.md documents the server's hosting block; nothing in
  `scripts/`, `backend/`, or the packages changes for #1001.
- Future issues, triage notes, and ADRs use the two names; GLOSSARY.md
  pins them. Ports are the disambiguator in prose: 8765 = remote-exec
  API, 8766 = LAN thin client.
- If the server package ever ships `dist/` or gains setup-wizard
  hosting fields, that is a deliberate reversal of this ADR - a new
  decision, not a fix.
