# core-v2 migration tracker

A generated progress page for the Peanuts Native core-v2 migration (`davdxpx/peanuts-native`,
branch `core-v2`). It exists because the branch moves too fast (tens of commits a day in
waves) for anything hand-maintained to stay true.

## What is computed vs manual

Everything except one file is **computed from guard-enforced repo state** on every run:

| Section | Source | Why it cannot drift |
|---|---|---|
| Core C runtime burn-down, hotspots, exceptions, platform guards | `scripts/c_subsystem_baseline.json` | the density ratchet guards it; splits `engine/gfx` + `engine/host` from tests/SPV/C++ companion |
| Crate scaffolding (`LAYERS`) | `LAYERS` in `scripts/check_crate_layers.py` | a new crate cannot land without declaring its layer |
| Rust lines | `crates/**/*.rs` | measured directly and split into runtime/base, build, and tool/test groups |
| Knowledge ledger | `peanuts-docs/development/core/ledger/**/*.tsv` | tracks C driver fixes and notes (`test`, `corpus`, `quirk`, `obsolete` vs `open`) |
| Function ledger | `peanuts-docs/development/core/functions/**/*.tsv` | every C function or driver/switch branch removal must record where it went (`moved` / `gone`; CI requires 0 `open`) |
| Guard debt & allowlists | `driver_branch_baseline.json`, `hotpath_env_allowlist.tsv`, `tests/known_failures.tsv`, `FMT_PENDING` | CI-enforced shrink-only allowlists and known failing tool tests |
| Certified devices | `tests/testlab/certified.tsv` | physical & simulated testlab baseline devices |
| Commit feed | `git log` of the checked-out rev | the branch is the changelog (PR state is not: davdxpx cherry-picks) |
| Open PRs | GitHub `pulls?state=open` + `/files` API (`--prs`) | live open PRs with author, draft/base badges, `+add/-del`, grouped affected files, and Progress Map overlay (`In PRs (N)` / `Show on map`) |
| Since latest release | Highest `core-*` tag on `davdxpx/peanuts-native` | diffs `core-v2` tip against the latest `core-*` release tag to highlight changes not yet in a released APK build |

`tracks.toml` and `progress.toml` are the tracker's config files:

- **`progress.toml`**: defines the 9-group Feature map (soft amber = `built, not default`,
  blue = `done`, dark/gray = `open`). Every code-verifiable cell carries a declarative
  `check` table (`rg_rule`, `rust_default`, `c_retired`, `env_switch`, `symbol_wired`, or
  `path_exists`) that `generate_tracker.py` evaluates against the checked-out `core-v2`
  tree on every run. Only external or empirical items (`Open bugs`, `branch-prot`, and
  active game-specific bugs) remain manual. Automatically switches to reading
  `peanuts-docs/development/core/progress.{toml,json}` from `davdxpx/core-v2` if checked in.
  The second tab (**C → Rust files**) is 100% machine-computed from `LAYERS`,
  `c_subsystem_baseline.json`, and the function/knowledge ledgers.
- **`tracks.toml`**: the done definition (automatically read from `peanuts-docs/development/core/`
  once checked in), track A–F `domain` (`open` vs `closed`), `gaps`, `unknowns`, `verified`,
  `deferred`, open work, and highlights — collapsed by default below Recent commits alongside
  Engineering & CI guard details. Percentage progress bars are reserved strictly for
  closed-domain machine metrics (`Knowledge ledger`, `Crate scaffolding`).

## Run locally (read-only against a checkout)

```sh
python3 generate_tracker.py --repo /path/to/PeanutsNative-core-v2 --out site/index.html
```

The generator never writes to the checkout — it reads the baseline, the layer table, the
ledgers, the crate tree, and `git log`, and writes only the `--out` file.

## CI & auto-publishing

`.github/workflows/publish-tracker.yml` runs on the `main` branch:

- **Cloudflare Worker watcher (`worker/`)**: polls `refs/heads/core-v2`, open PRs, and the latest
  `core-*` tag every minute (`* * * * *`), applies a **5-minute trailing debounce** with a
  **15-minute max-wait cap**, and triggers `workflow_dispatch` only when something changed (0 KV
  writes when idle). See [`worker/README.md`](worker/README.md) for architecture and secret setup.
- **Daily overnight fallback (`cron: "17 8 * * *"`, 08:17 UTC / 3:17 AM EST / 4:17 AM EDT)**:
  checks `refs/heads/core-v2` and open PRs against `.last-rev`; skips in ~15s when already up to
  date. On a publish, it shallow-fetches `core-v2` (`--shallow-since="14 days ago"` so the
  **Total / 7d / 24h / 6h** Progress Map time-window selector can diff historical snapshots), runs
  unit tests, regenerates `site/index.html` + `site/meta.json`, deploys to GitHub Pages, and
  commits `.last-rev`.
- **Live browser refresh**: `site/index.html` polls `meta.json` every 60 seconds while the tab is
  visible (toggleable via `live: on/off` in the header) and reloads automatically when a new
  publish lands.
- **Since last visit (`localStorage`)**: remembers the last snapshot you marked read (across
  closed tabs and unattended auto-reloads) and shows a compact one-line summary bar + thin
  left accent on new commits and updated PRs until you click `Mark read`.
- **On push to `main`** (when `generate_tracker.py`, `tracks.toml`, `test_generate_tracker.py`,
  or the workflow itself changes) or **`workflow_dispatch`**: always rebuilds and deploys
  even if `core-v2` has not moved.

Nothing here touches `davdxpx` or `igawa6`: the workflow fetches read-only over HTTPS.

## Live page

Published at <https://g0giberry.github.io/core-v2-tracker/>.

## Open items before sharing

- Confirm whether a GitHub Projects board is also wanted (different tool: tasks, not migration state).
- Post nothing in Discord without the owner's explicit go-ahead.
