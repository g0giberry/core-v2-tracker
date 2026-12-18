# core-v2 migration tracker

A generated progress page for the Peanuts Native core-v2 migration (davdxpx/peanuts-native,
branch `core-v2`). It exists because the branch moves too fast (tens of commits a day in
waves) for anything hand-maintained to stay true.

## What is computed vs manual

Everything except one file is **computed from guard-enforced repo state** on every run:

| Section | Source | Why it cannot drift |
|---|---|---|
| C line budget, in-flight migrations | `scripts/c_subsystem_baseline.json` | the density ratchet guards it; entries with an `exception` note are the named migrations |
| Crate coverage | `LAYERS` in `scripts/check_crate_layers.py` | a new crate cannot land without declaring its layer |
| Rust lines / share | `crates/**/*.rs` | measured, not declared |
| C retirement | `peanuts-docs/development/core/functions/*.tsv` | every C removal must write a ledger row; CI enforces it |
| Commit feed | `git log` of the checked-out rev | the branch is the changelog (PR state is not: davdxpx cherry-picks) |

`tracks.toml` is the **only manual file**: the done definition, track A–F lines, open work,
highlights. It carries update dates on the page. The done definition is a PLACEHOLDER until
the maintainer states what "finished" means.

## Run locally (read-only against a checkout)

```sh
python3 generate_tracker.py --repo /path/to/PeanutsNative-core-v2 --out site/index.html
```

The generator never writes to the checkout — it reads the baseline, the layer table, the
ledger, the crate tree and `git log`, and writes only the `--out` file.

## CI (draft)

`.github/workflows/publish-tracker.yml` runs hourly on the default branch: one
`git ls-remote` compares the `core-v2` tip with the last published rev (`.last-rev`); only
when the tip moved does it shallow-fetch the branch, regenerate, and deploy to GitHub Pages.
Effective freshness = the poll interval; the page always stamps the rev and time it was
generated at.

## Intended home

A small standalone repo (e.g. `g0giberry/core-v2-tracker`) with Pages enabled — scheduled
workflows only run on a repo's default branch, and keeping this out of the peanuts fork
keeps it away from davdxpx entirely. Nothing here touches davdxpx or igawa6: the workflow
fetches read-only over HTTPS.

## Before publishing

- Replace the PLACEHOLDER done definition with the maintainer's wording.
- Ask whether a GitHub Projects board is also wanted (different tool: tasks, not migration state).
- Post nothing anywhere without the owner's explicit go-ahead.