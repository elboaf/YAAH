# Remove the Android APK build; the LAN browser client is the thin client

Closes nothing — companion to #988 (LAN hosting, the replacement) and the
removal half of the pivot recorded in ADR-0031. Supersedes the APK-era
strategy of #842; the #842 host routes **stay** — pinned by their tests,
untouched, though no frontend caller uses them (CodeRabbit caught that
misattribution; correction below).

## What this removes

- **The `apk:` job in `release.yml`** (the only CI that ever built the APK,
  tag-time only). Releases ship four assets again: desktop × Windows/Linux,
  server × Windows/Linux. No more `yaah-android.apk` on RC tags, and no more
  Android toolchain provisioning (JDK 17, Gradle 8.5, cmdline-tools) in the
  release run.
- **The `android/` tree** — 26 tracked files (Kotlin app, gradle configs,
  resources). Nothing in the repo referenced it at runtime; it was built
  only by the removed job.
- The `android/.gradle/` gitignore entry, plus its now-dangling comment.

## What this deliberately does NOT touch

- **The #842 thin-client host surface in `backend/main.py`** and its test —
  untouched backend surface, pinned by their test. Note: the LAN browser
  client (#988) does NOT drive these routes; it sends chat same-origin to
  the plain `/api/agent/{id}` route. Only three stale comment/docstring
  lines in those files changed ("the Android app" → the browser thin
  client); zero behavior change.
- GLOSSARY (already says the APK thin client is superseded), ADR-0028 /
  ADR-0030 historical wording, the impeccable skill's platform reference
  docs, Tauri config (no android references).
- Old releases: historical tags keep their APK assets; nothing is rewritten.

## Verification

- `release.yml` parses as valid YAML; jobs are now exactly `tests`, `build`;
  zero android/apk/gradle references remain in any workflow.
- Repo-wide sweep: no remaining android/apk references outside historical
  ADR/GLOSSARY wording, the vendored impeccable skill docs, and Tauri's
  generated schema enums (framework enum, unrelated).
- `pytest backend/tests/test_issue_842_thin_client_host_routes.py
  backend/tests/test_issue_988_lan_thin_client.py` — 67 passed.
- Pre-PR hook: lint + typecheck green.

## Correction (CodeRabbit review, 2026-12-08)

The original text of this body and of ADR-0031 point 3 said the #842 host
routes are "exactly what the LAN browser client drives" and "load-bearing
for #988". Verified wrong at HEAD: the LAN browser sends chat same-origin
to `POST /api/agent/{id}`, no frontend code calls `/api/remote/host/*`,
and the `remote:<host>:<path>` namespacing lives in the paired-desktop
devices turn handler, not the host turn handler. ADR-0031 point 3 and the
`backend/main.py` section comment are corrected in the follow-up commit.

Decision record: `docs/adr/0031-android-apk-decommissioned-lan-browser-is-the-thin-client.md`
