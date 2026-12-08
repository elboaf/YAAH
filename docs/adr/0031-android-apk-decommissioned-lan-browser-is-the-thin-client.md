# Android APK decommissioned; the LAN-hosted browser client is the thin client

**Status:** Accepted (2026-12-08, owner decision)

## Context

The Android thin client (#842) shipped as a Kotlin/Compose app in `android/`,
built only by the `apk:` job in `.github/workflows/release.yml` at tag time.
Owner priorities moved: the phone client is now the browser UI served by the
desktop over the LAN listener (#988 LAN hosting) — one conversation store,
true remote control, no sideload friction. The APK app itself was already
unusable for the owner (Android's developer-verification squeeze rejects
unverified sideloads on their phone), and it built only at the release edge:
PR CI has no Android job, so a Kotlin compile error surfaced 15–40 minutes
into a release cut instead of at the PR. The `apk:` job also failed
intermittently on the Linux runners (SDK env quirks across rc.39–rc.40 and
later RCs), and every RC release carried five assets when the owner uses
four.

## Decision

1. **The APK build is removed from CI.** The `apk:` job is deleted from
   `release.yml`. Releases ship four assets again (desktop × Windows/Linux,
   server × Windows/Linux). RC tags will no longer carry `yaah-android.apk`.
2. **The Android app is deleted from the repo** (`android/`, 26 tracked
   files). It built only via the removed job; nothing in the repo references
   the tree at runtime.
3. **The backend thin-client host surface stays.** The #842 host routes in
   `backend/main.py` are kept: this PR's scope is the APK build and app,
   not the backend surface. They are pinned by
   `backend/tests/test_issue_842_thin_client_host_routes.py`; no frontend
   caller uses them. The LAN browser client (spec #988) sends local turns
   same-origin through `/api/agent/{id}`. For remote-owned conversations,
   `api_remote_device_turn` adds `remote:<host>:<path>` namespacing to bare
   workspace paths; `api_remote_host_turn` uses its conversation's workspace.
   Whether the unused host routes stay long-term is a separate backend decision.
4. **Old releases keep their APK assets.** Historical tags are not rewritten;
   a pinned old RC still installs the APK it shipped with.

## Consequences

- The release matrix is `os × {desktop, server}`; no Android toolchain
  (JDK 17, Gradle 8.5, cmdline-tools) is provisioned anywhere in CI.
- Historical RC notes that list the APK as an asset describe assets that no
  future release ships.
- Historical decisions referencing the APK client (e.g. the #842 naming of
  the host surface, ADR-0028's "APK thin client" wording, the GLOSSARY's
  "superseded" note) remain as written: they describe the state that was.
- The gitignore drops the `android/.gradle/` entry with the tree.
