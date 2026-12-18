#!/usr/bin/env python3
"""Generate the core-v2 migration tracker page.

Everything on the page is computed from guard-enforced repo state (never hand-typed):
  scripts/c_subsystem_baseline.json        the C line budget; entries with an "exception" are the in-flight migrations
  scripts/check_crate_layers.py           LAYERS: the named crate plan (the coverage denominator)
  crates/**/*.rs                          the Rust lines actually ported
  peanuts-docs/development/core/functions/  the function ledger: moved / gone / open rows
  git log                                 recent commits on the checked-out rev

The only manual content is tracks.toml next to this script (done definition, track A-F lines,
open work, highlights). The page stamps the rev and time it was generated at, so staleness is
always visible. Reads the checkout only; writes only the --out file.

  python3 generate_tracker.py --repo <core-v2 checkout> --out site/index.html
"""

from __future__ import annotations

import argparse
import ast
import html
import json
import subprocess
import sys
import tomllib
from datetime import datetime
from pathlib import Path

BRANCH = "davdxpx/core-v2"
ZERO_POINT = "pre-c-removal-2026-12-17"
STATUS_WIDTH = {"not started": 0, "in progress": 50, "mostly landed": 75, "landed": 100, "done": 100}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", check=True).stdout


def c_budget(repo: Path) -> tuple[int, int, list[tuple[str, int, str]]]:
    """(total line budget, file count, in-flight migrations as (path, ceiling, exception))"""
    data = json.loads((repo / "scripts" / "c_subsystem_baseline.json").read_text(encoding="utf-8"))
    total = count = 0
    in_flight: list[tuple[str, int, str]] = []
    for path, value in data["files"].items():
        if isinstance(value, dict):
            ceiling = int(value["ceiling"])
            total += ceiling
            count += 1
            in_flight.append((path, ceiling, str(value.get("exception", "")).strip()))
        else:
            total += int(value)
            count += 1
    return total, count, in_flight


def rust_lines(repo: Path) -> int:
    total = 0
    for f in sorted((repo / "crates").rglob("*.rs")):
        if "target" in f.parts:
            continue
        total += sum(1 for _ in f.open(encoding="utf-8", errors="replace"))
    return total


def crate_coverage(repo: Path) -> tuple[int, int, list[str]]:
    """(named, present, missing) from the LAYERS table in scripts/check_crate_layers.py, parsed without running it"""
    tree = ast.parse((repo / "scripts" / "check_crate_layers.py").read_text(encoding="utf-8"))
    layers: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "LAYERS" for t in node.targets):
            layers = ast.literal_eval(node.value)
            break
    present = {p.parent.name for p in (repo / "crates").glob("*/Cargo.toml")}
    missing = sorted(set(layers) - present)
    return len(layers), len(set(layers) & present), missing


def ledger(repo: Path) -> tuple[int, int, int]:
    """(moved, gone, open) rows across peanuts-docs/development/core/functions/*.tsv"""
    moved = gone = open_ = 0
    for tsv in sorted((repo / "peanuts-docs" / "development" / "core" / "functions").glob("*.tsv")):
        for line in tsv.read_text(encoding="utf-8", errors="replace").splitlines():
            fields = line.split("\t")
            if len(fields) < 5 or fields[4] not in ("moved", "gone", "open"):
                continue
            if fields[4] == "moved":
                moved += 1
            elif fields[4] == "gone":
                gone += 1
            else:
                open_ += 1
    return moved, gone, open_


def commits(repo: Path, n: int = 12) -> list[tuple[str, str, str]]:
    out = git(repo, "log", f"-n{n}", "--date=short", "--format=%h\t%ad\t%s")
    return [tuple(line.split("\t", 2)) for line in out.splitlines() if line.strip()]


def bar(pct: int) -> str:
    pct = max(0, min(100, pct))
    return f'<div class="bar"><span style="width:{pct}%"></span></div>'


def render(repo: Path, tracks: dict, out: Path) -> None:
    e = html.escape
    c_total, c_files, in_flight = c_budget(repo)
    r_loc = rust_lines(repo)
    named, present, missing = crate_coverage(repo)
    moved, gone, open_ = ledger(repo)
    feed = commits(repo)
    rev = git(repo, "rev-parse", "--short=10", "HEAD").strip()
    rev_date = git(repo, "log", "-1", "--date=short", "--format=%ad").strip()
    generated = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %z")

    share = round(100 * r_loc / (r_loc + c_total)) if (r_loc + c_total) else 0
    covered = round(100 * present / named) if named else 0
    ledger_total = moved + gone + open_
    ledger_pct = round(100 * (moved + gone) / ledger_total) if ledger_total else 0
    track_list = tracks.get("track", [])
    done_tracks = sum(1 for t in track_list if t.get("status") in ("landed", "done"))
    done_text = str(tracks.get("done", {}).get("text", "")).strip()
    placeholder = done_text.upper().startswith("PLACEHOLDER")

    tiles = [
        (f"{c_total:,}", f"C line budget · {c_files} files"),
        (f"{r_loc:,}", f"Rust lines · {len(list((repo / 'crates').glob('*/Cargo.toml')))} crates"),
        (f"{share}%", "Rust share of runtime lines"),
        (f"{len(in_flight)}", "C migrations in flight"),
        (f"{moved + gone}", f"ledger rows filled · {open_} open"),
        (f"{done_tracks} / {len(track_list)}", "tracks landed (declared)"),
    ]
    tile_html = "\n".join(f'<div class="tile"><div class="big">{v}</div><div class="muted">{e(l)}</div></div>'
                          for v, l in tiles)

    def track_row(t: dict) -> str:
        status = str(t.get("status", "in progress"))
        width = STATUS_WIDTH.get(status, 50)
        return (f'<div class="track"><div class="trackhead"><strong>{e(str(t.get("id", "?")))} · '
                f'{e(str(t.get("title", "")))}</strong><span class="chip">{e(status)}</span>'
                f'<span class="muted">updated {e(str(t.get("updated", "?")))}</span></div>'
                f'{bar(width)}<p class="muted">{e(str(t.get("note", "")))}</p></div>')

    flight_html = "\n".join(
        f"<li><code>{e(p)}</code> — {c:,} lines. {e(x)}</li>" for p, c, x in in_flight) or "<li>none recorded</li>"
    commit_html = "\n".join(
        f"<li><code>{e(h)}</code> ({e(d)}) {e(s)}</li>" for h, d, s in feed) or "<li>no commits found</li>"
    highlight_html = "\n".join(f"<li>{e(str(h.get('text', '')))}</li>" for h in tracks.get("highlight", []))
    open_html = "\n".join(f"<li>{e(str(o.get('text', '')))}</li>" for o in tracks.get("open_work", []))

    done_block = (
        f'<section class="done {"warn" if placeholder else ""}"><strong>Done — definition</strong>'
        f'<p>{e(done_text)}</p>'
        + ('<p class="muted">Placeholder: the maintainer has not set the wording yet.</p>' if placeholder else "")
        + "</section>")

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>core-v2 migration tracker</title>
<style>
:root {{ color-scheme: light dark; --fg: #1a1d21; --muted: #5c636e; --bg: #ffffff; --surface: #f5f6f8;
        --border: #d8dce2; --accent: #3b6fd4; --warn: #a35a00; }}
@media (prefers-color-scheme: dark) {{ :root {{ --fg: #e6e8ea; --muted: #9aa1ab; --bg: #14161a;
        --surface: #1d2025; --border: #33383f; --accent: #6f9bee; --warn: #e0a458; }} }}
* {{ box-sizing: border-box; }}
body {{ margin: 0 auto; padding: 20px 16px 40px; max-width: 900px; background: var(--bg); color: var(--fg);
       font: 15px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }}
h1 {{ font-size: 22px; margin: 0 0 4px; }}
h2 {{ font-size: 16px; margin: 22px 0 6px; }}
code {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 13px; }}
.muted {{ color: var(--muted); }}
.stamp {{ margin: 0 0 14px; color: var(--muted); font-size: 13px; }}
section {{ margin: 14px 0; }}
.done {{ border: 1px solid var(--border); border-left: 4px solid var(--accent); border-radius: 6px;
        padding: 10px 12px; background: var(--surface); }}
.done.warn {{ border-left-color: var(--warn); }}
.done p {{ margin: 4px 0 0; }}
.tiles {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 10px; }}
.tile {{ border: 1px solid var(--border); border-radius: 6px; padding: 10px 12px; background: var(--surface); }}
.big {{ font-size: 22px; font-weight: 650; font-variant-numeric: tabular-nums; }}
.track {{ margin: 12px 0; }}
.trackhead {{ display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin-bottom: 4px; }}
.chip {{ border: 1px solid var(--border); border-radius: 999px; padding: 1px 9px; font-size: 12px; white-space: nowrap; }}
.bar {{ height: 10px; background: var(--border); border-radius: 6px; overflow: hidden; }}
.bar > span {{ display: block; height: 100%; background: var(--accent); }}
.track p, .trackhead .muted {{ font-size: 13px; }}
ul {{ margin: 6px 0; padding-left: 20px; }}
li {{ margin: 4px 0; }}
details {{ margin: 6px 0; }}
summary {{ cursor: pointer; }}
footer {{ margin-top: 26px; padding-top: 10px; border-top: 1px solid var(--border); font-size: 13px; color: var(--muted); }}
</style>
</head>
<body>
<header>
<h1>core-v2 migration tracker</h1>
<p class="stamp">{e(BRANCH)} @ <code>{e(rev)}</code> ({e(rev_date)}) · generated {e(generated)} ·
republished when the branch tip moves · zero point: <code>{e(ZERO_POINT)}</code></p>
</header>
{done_block}
<section class="tiles">
{tile_html}
</section>
<section>
<h2>Computed from repo guards <span class="chip">machine</span></h2>
<div class="track"><div class="trackhead"><strong>Crate coverage</strong><span class="muted">{present} / {named} · {covered}%</span></div>
{bar(covered)}<p class="muted">Layers from scripts/check_crate_layers.py. Missing: {", ".join(e(m) for m in missing) or "none"}.</p></div>
<div class="track"><div class="trackhead"><strong>Rust share of runtime lines</strong><span class="muted">{share}%</span></div>
{bar(share)}<p class="muted">{r_loc:,} Rust vs a {c_total:,}-line C budget (includes tests + headers). The ratchet keeps C from growing.</p></div>
<div class="track"><div class="trackhead"><strong>C retirement (function ledger)</strong><span class="muted">{moved + gone} filled · {open_} open · {ledger_pct}%</span></div>
{bar(ledger_pct)}<p class="muted">Rows appear in peanuts-docs/development/core/functions/ when a C function or branch is removed (moved / gone); every removal needs one.</p>
<details><summary>{len(in_flight)} named in-flight migrations in the baseline</summary><ul>{flight_html}</ul></details></div>
</section>
<section>
<h2>Tracks <span class="chip">maintainer-declared</span></h2>
{chr(10).join(track_row(t) for t in track_list) or "<p class='muted'>No tracks in tracks.toml.</p>"}
</section>
<section>
<h2>New since last publish</h2>
<p class="muted">Last {len(feed)} commits on {e(BRANCH)}:</p>
<ul>{commit_html}</ul>
{f"<ul>{highlight_html}</ul>" if highlight_html else ""}
</section>
{f"<section><h2>Open work</h2><ul>{open_html}</ul></section>" if open_html else ""}
<footer>Every computed number comes from guard-enforced repo files: scripts/c_subsystem_baseline.json (C budget),
scripts/check_crate_layers.py (crate plan), crates/ (Rust lines), peanuts-docs/development/core/functions/ (ledger),
git log (feed). Track lines and the done definition are manual, in tracks.toml, and carry their own update date.
Regenerate: <code>python3 generate_tracker.py --repo &lt;core-v2 checkout&gt; --out site/index.html</code></footer>
</body>
</html>
""", encoding="utf-8")
    print(f"wrote {out} ({rev} @ {rev_date}): C {c_total:,}/{c_files}, Rust {r_loc:,}, crates {present}/{named}, "
          f"ledger {moved}+{gone} filled / {open_} open, in-flight {len(in_flight)}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", required=True, help="path to a core-v2 checkout (read-only)")
    ap.add_argument("--out", default="site/index.html", help="HTML page to write")
    ap.add_argument("--tracks", default=str(Path(__file__).resolve().parent / "tracks.toml"),
                    help="manual content file (default: tracks.toml next to this script)")
    args = ap.parse_args()
    repo = Path(args.repo).resolve()
    if not (repo / "scripts" / "c_subsystem_baseline.json").is_file():
        print(f"error: {repo} does not look like a core-v2 checkout", file=sys.stderr)
        return 1
    tracks = tomllib.loads(Path(args.tracks).read_text(encoding="utf-8"))
    render(repo, tracks, Path(args.out))
    return 0


if __name__ == "__main__":
    sys.exit(main())