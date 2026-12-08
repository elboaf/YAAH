# Phone-size renders: verification convention for phone-screen passes (#1078)

Source-level pins (vitest reading `src/index.css`, `tsc`) cannot catch
layout-level regressions. The #1009 responsive pass shipped with pins
only; the safe-area no-op on iOS (missing `viewport-fit=cover`) was such
a miss, caught only in review. This convention closes that gap: every
change that touches phone-sized layout gets real renders at phone sizes,
before and after, attached or linked in the PR.

It complements, never replaces, the source pins in
`src/lanResponsivePass.test.tsx`.

## When this applies

A change counts as a phone-screen pass when it touches any of:

- the `@media (max-width: 1023.5px)` sweep block in `src/index.css`
  (the block marked `#1009`), or the drawer-pass block under the same
  gate;
- safe-area insets (`env(safe-area-inset-*)`) or the viewport meta
  (`viewport-fit=cover`);
- layout of the shared UI at narrow widths: the composer, toasts, the
  goal card, pickers, the pair gate.

A change that only touches desktop layout, or only backend code, does
not need renders.

## The recipe

1. Build the frontend: `npm run build` (vite build -> `dist/`).
2. Serve it with the backend's dev entry, which pins a repo-local DB and
   config so a render run can never touch live data:
   `python -m backend.dev_server` (listens on port 8765).
3. The page counts as a LAN page on any hostname that is not
   loopback (`src/lanSession.ts` `isLanOrigin`), so `127.0.0.1` renders
   the desktop origin. Use the machine's LAN IP (e.g.
   `http://192.168.x.x:8765`) to exercise the thin-client path, then
   walk the pair gate once and store the token in the temp profile.
4. Render with headless Chrome, 2x DPR, a temp profile:
   - `--headless=new --screenshot=... --window-size=390,844`
     (device-pixel-ratio 2 for the standard phone frame);
   - a second width around 360px (`--window-size=360,800`) for the
     narrow end of the sweep.
5. Do it twice: once at the branch base (before) and once at the branch
   tip (after), same sizes, same profile flags. `git stash`/checkout
   between the two builds.
6. Attach or link the before/after PNGs in the PR description, one pair
   per screen state that the change touches (paired chat, pair gate,
   empty states - whatever the diff can reach).

## Reading the renders

- Compare the pair side by side; a source pin proves a rule exists, a
  render proves the rule fires at the width that matters.
- Check the classic misses: content under the notch/home-indicator area,
  horizontal overflow, tap targets below the 44px floor, toast/goal-card
  stacking at the bottom edge.
- A regression the pins missed but the render shows goes in as BOTH a
  render fix and a new source pin, so the next pass cannot miss it
  silently.