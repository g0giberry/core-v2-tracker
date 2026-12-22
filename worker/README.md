# core-v2-tracker-watcher

A zero-dependency Cloudflare Worker that replaces GitHub Actions' unreliable
native `schedule` cron with a 1-minute Cron Trigger and trailing debounce.

## How it works

1. Every minute (`* * * * *`), `scheduled()` reads:
   - `refs/heads/core-v2` tip SHA on `davdxpx/peanuts-native`
   - open PR list (up to 30, hashed identically to `publish-tracker.yml`)
   - highest `core-*` tag (using `sort -V` natural version order)
2. Compares the combined state string against the last dispatched state stored
   in Workers KV (`STATE_KV` / key `watcher_state`):
   - **No change:** 0 KV writes.
   - **Change detected:** starts a **5-minute trailing debounce** (`DEBOUNCE_SECONDS=300`),
     with a **15-minute max-wait cap** (`MAX_WAIT_SECONDS=900`) so continuous commits
     still publish within 15 minutes.
   - **Window elapsed:** checks `.last-rev` on `g0giberry/core-v2-tracker` to avoid
     duplicate builds, then sends `workflow_dispatch` with `{"ref": "main"}`.
   - **Dispatch failure:** KV is not overwritten, so the next minute retries.

## Free-tier usage

- **Worker invocations:** 1,440/day (free tier: 100,000/day)
- **KV reads:** ~1,440/day (free tier: 100,000/day)
- **KV writes:** 0 when idle; ~2 per publish batch (free tier: 1,000/day)

## Secret setup

The Worker requires a single secret: **`GITHUB_TOKEN`**.

1. Create a Fine-Grained Personal Access Token on GitHub scoped **only** to
   `g0giberry/core-v2-tracker` with:
   - **Actions:** Read and write
   - **Metadata:** Read-only (auto-selected)
2. Add it as a Secret named `GITHUB_TOKEN` on `core-v2-tracker-watcher` in the
   Cloudflare Dashboard (Settings → Variables and Secrets → Add → Secret).

## Tests

```sh
node --test worker/test/index.test.mjs
```
