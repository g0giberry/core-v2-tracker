#!/usr/bin/env python3
"""Generate the core-v2 migration tracker page.

Everything on the page is computed from guard-enforced repo state (never hand-typed):
  scripts/c_subsystem_baseline.json            the C/C++ line budget, ceiling exceptions, and platform guards
  scripts/check_crate_layers.py                LAYERS: the named crate plan (the coverage denominator)
  crates/**/*.rs                               the Rust lines actually ported
  peanuts-docs/development/core/functions/     the function ledger: moved / gone / open rows (recursive)
  peanuts-docs/development/core/ledger/        the knowledge ledger: driver fixes & notes triaged vs open
  git log                                      recent commits on the checked-out rev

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
from datetime import datetime, timezone
from pathlib import Path

REPO_SLUG = "davdxpx/peanuts-native"
BRANCH_NAME = "core-v2"
BRANCH = "davdxpx/core-v2"
ZERO_POINT = "pre-c-removal-2026-12-17"
TRACKER_URL = "https://github.com/g0giberry/core-v2-tracker"
STATUS_WIDTH = {"not started": 0, "in progress": 50, "mostly landed": 75, "landed": 100, "done": 100}

RUNTIME_LAYERS = {"base", "runtime", "backend", "link"}
BUILD_LAYERS = {"build"}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout


def c_budget(
    repo: Path,
) -> tuple[
    int,
    int,
    int,
    list[tuple[str, int, str, int, str]],
    list[tuple[str, int, int, str]],
]:
    """Return (total_ceiling, file_count, platform_total, ceiling_exceptions, platform_only)."""
    data = json.loads((repo / "scripts" / "c_subsystem_baseline.json").read_text(encoding="utf-8"))
    total = count = platform_total = 0
    ceiling_exceptions: list[tuple[str, int, str, int, str]] = []
    platform_only: list[tuple[str, int, int, str]] = []
    for path, value in data["files"].items():
        if isinstance(value, dict):
            ceiling = int(value["ceiling"])
            total += ceiling
            count += 1
            exc = str(value.get("exception", "")).strip()
            plat_lines = int(value.get("platform_lines", 0) or 0)
            plat_exc = str(value.get("platform_exception", "")).strip()
            platform_total += plat_lines
            if exc:
                ceiling_exceptions.append((path, ceiling, exc, plat_lines, plat_exc))
            elif plat_lines > 0 or plat_exc:
                platform_only.append((path, ceiling, plat_lines, plat_exc))
        else:
            total += int(value)
            count += 1
    return total, count, platform_total, ceiling_exceptions, platform_only


def zero_point_budget(repo: Path, ref: str = ZERO_POINT) -> tuple[int, int] | None:
    """Return (total_ceiling, file_count) at the zero-point tag, or None if unavailable."""
    r = subprocess.run(
        ["git", "-C", str(repo), "show", f"{ref}:scripts/c_subsystem_baseline.json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if r.returncode != 0:
        return None
    try:
        data = json.loads(r.stdout)
    except json.JSONDecodeError:
        return None
    files = data.get("files", {})
    total = sum(int(v["ceiling"]) if isinstance(v, dict) else int(v) for v in files.values())
    return total, len(files)


def crate_coverage(repo: Path) -> tuple[dict[str, str], set[str], list[str], list[str]]:
    """Return (layers, present, missing, extra) from LAYERS in scripts/check_crate_layers.py."""
    tree = ast.parse((repo / "scripts" / "check_crate_layers.py").read_text(encoding="utf-8"))
    layers: dict[str, str] | None = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "LAYERS" for t in node.targets):
            layers = ast.literal_eval(node.value)
            break
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", None) == "LAYERS" and node.value is not None:
            layers = ast.literal_eval(node.value)
            break
    if layers is None:
        raise RuntimeError("Could not parse LAYERS from scripts/check_crate_layers.py")
    present = {p.parent.name for p in (repo / "crates").glob("*/Cargo.toml")}
    missing = sorted(set(layers) - present)
    extra = sorted(present - set(layers))
    return layers, present, missing, extra


def rust_lines(repo: Path, layers: dict[str, str]) -> tuple[int, int, dict[str, int]]:
    """Return (total_loc, crate_count, by_group) across crates/**/*.rs."""
    crates_dir = repo / "crates"
    total = 0
    crate_count = 0
    by_group = {"runtime": 0, "build": 0, "tool": 0}
    for manifest in sorted(crates_dir.glob("*/Cargo.toml")):
        crate_dir = manifest.parent
        crate_name = crate_dir.name
        crate_count += 1
        loc = 0
        for f in sorted(crate_dir.rglob("*.rs")):
            if "target" in f.relative_to(crates_dir).parts:
                continue
            with f.open(encoding="utf-8", errors="replace") as fh:
                loc += sum(1 for _ in fh)
        total += loc
        layer = layers.get(crate_name, "tool")
        if layer in RUNTIME_LAYERS:
            by_group["runtime"] += loc
        elif layer in BUILD_LAYERS:
            by_group["build"] += loc
        else:
            by_group["tool"] += loc
    return total, crate_count, by_group


def function_ledger(repo: Path) -> tuple[int, int, int, int]:
    """Return (moved, gone, open_, tsv_count) across peanuts-docs/development/core/functions/**/*.tsv."""
    moved = gone = open_ = tsv_count = 0
    fn_dir = repo / "peanuts-docs" / "development" / "core" / "functions"
    if not fn_dir.is_dir():
        return 0, 0, 0, 0
    for tsv in sorted(fn_dir.rglob("*.tsv")):
        tsv_count += 1
        for line in tsv.read_text(encoding="utf-8", errors="replace").splitlines()[1:]:
            if not line.strip():
                continue
            fields = line.split("\t")
            fate = fields[4].strip() if len(fields) > 4 else ""
            if fate == "moved":
                moved += 1
            elif fate == "gone":
                gone += 1
            elif fate in ("", "open"):
                open_ += 1
    return moved, gone, open_, tsv_count


def knowledge_ledger(repo: Path) -> tuple[dict[str, int], int]:
    """Return (counts_by_disposition, tsv_count) across peanuts-docs/development/core/ledger/**/*.tsv."""
    counts = {"test": 0, "corpus": 0, "quirk": 0, "obsolete": 0, "open": 0}
    tsv_count = 0
    ld_dir = repo / "peanuts-docs" / "development" / "core" / "ledger"
    if not ld_dir.is_dir():
        return counts, 0
    for tsv in sorted(ld_dir.rglob("*.tsv")):
        tsv_count += 1
        for line in tsv.read_text(encoding="utf-8", errors="replace").splitlines()[1:]:
            if not line.strip():
                continue
            fields = line.split("\t")
            disp = fields[3].strip() if len(fields) > 3 else ""
            if disp in counts:
                counts[disp] += 1
    return counts, tsv_count


def commits(repo: Path, n: int = 12) -> list[tuple[str, str, str, str]]:
    """Return [(full_hash, short_hash, committer_date, subject), ...]."""
    out = git(repo, "log", f"-n{n}", "--date=short", "--format=%H\t%h\t%cd\t%s")
    rows: list[tuple[str, str, str, str]] = []
    for line in out.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 3)
        if len(parts) == 4:
            rows.append((parts[0], parts[1], parts[2], parts[3]))
    return rows


def bar(pct: int) -> str:
    pct = max(0, min(100, pct))
    return f'<div class="bar"><span style="width:{pct}%"></span></div>'


def render(repo: Path, tracks: dict, out: Path) -> None:
    e = html.escape
    c_total, c_files, plat_total, ceiling_exceptions, platform_only = c_budget(repo)
    zp = zero_point_budget(repo)
    layers, present, missing, extra = crate_coverage(repo)
    r_loc, r_crates, r_groups = rust_lines(repo, layers)
    moved, gone, open_, fn_files = function_ledger(repo)
    kl_counts, kl_files = knowledge_ledger(repo)
    feed = commits(repo)

    full_rev = git(repo, "rev-parse", "HEAD").strip()
    rev = full_rev[:10]
    rev_date = git(repo, "log", "-1", "--date=short", "--format=%cd").strip()
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    named = len(layers)
    present_named = len(set(layers) & present)
    covered = round(100 * present_named / named) if named else 0
    share = round(100 * r_loc / (r_loc + c_total)) if (r_loc + c_total) else 0

    fn_accounted = moved + gone
    fn_total = fn_accounted + open_
    fn_pct = round(100 * fn_accounted / fn_total) if fn_total else 0

    kl_resolved = kl_counts["test"] + kl_counts["corpus"] + kl_counts["quirk"] + kl_counts["obsolete"]
    kl_total = kl_resolved + kl_counts["open"]
    kl_pct = round(100 * kl_resolved / kl_total) if kl_total else 0

    track_list = tracks.get("track", [])
    done_tracks = sum(1 for t in track_list if str(t.get("status", "")).strip().lower() in ("landed", "done"))
    done_cfg = tracks.get("done", {})
    done_text = str(done_cfg.get("text", "")).strip()
    done_note = str(done_cfg.get("note", "")).strip()
    placeholder = done_text.upper().startswith("PLACEHOLDER")

    if zp is not None:
        zp_lines, zp_files = zp
        d_lines = c_total - zp_lines
        d_files = c_files - zp_files
        c_delta_note = f" · {d_lines:+,} lines, {d_files:+,} files vs zero point"
    else:
        c_delta_note = ""

    exc_sub = f"C baseline exceptions · {len(platform_only)} platform-guard only" if platform_only else "C baseline exceptions"
    tiles = [
        (f"{c_total:,}", f"C/C++ line budget · {c_files} files"),
        (f"{r_loc:,}", f"Rust lines · {r_crates} crates"),
        (f"{share}%", "Rust share (workspace vs C/C++)"),
        (f"{len(ceiling_exceptions)}", exc_sub),
        (f"{fn_accounted}", f"function ledger · {moved} moved, {gone} gone, {open_} open"),
        (f"{done_tracks} / {len(track_list)}", "tracks landed (declared)"),
    ]
    tile_html = "\n".join(
        f'<div class="tile"><div class="big">{e(v)}</div><div class="muted">{e(l)}</div></div>'
        for v, l in tiles
    )

    def track_row(t: dict) -> str:
        status = str(t.get("status", "in progress")).strip().lower()
        width = STATUS_WIDTH.get(status, 50)
        return (
            f'<div class="track"><div class="trackhead"><strong>{e(str(t.get("id", "?")))} · '
            f'{e(str(t.get("title", "")))}</strong><span class="chip">{e(status)}</span>'
            f'<span class="muted">updated {e(str(t.get("updated", "?")))}</span></div>'
            f'{bar(width)}<p class="muted">{e(str(t.get("note", "")))}</p></div>'
        )

    exc_items = []
    for p, c, x, pl, px in ceiling_exceptions:
        extra_plat = f" (+{pl} platform lines: {px})" if pl and px else (f" (+{pl} platform lines)" if pl else "")
        exc_items.append(f"<li><code>{e(p)}</code> — {c:,} lines. {e(x)}{e(extra_plat)}</li>")
    for p, c, pl, px in platform_only:
        reason = px or f"{pl} platform lines"
        exc_items.append(f"<li><code>{e(p)}</code> — {c:,} lines (+{pl} platform lines). {e(reason)}</li>")
    exc_html = "\n".join(exc_items) or "<li>none recorded</li>"

    commit_html = "\n".join(
        f'<li><a href="https://github.com/{REPO_SLUG}/commit/{e(fh)}"><code>{e(sh)}</code></a> '
        f"({e(d)}) {e(s)}</li>"
        for fh, sh, d, s in feed
    ) or "<li>no commits found</li>"

    highlight_items = []
    for h in tracks.get("highlight", []):
        upd = str(h.get("updated", "")).strip()
        prefix = f'<span class="muted">({e(upd)})</span> ' if upd else ""
        highlight_items.append(f"<li>{prefix}{e(str(h.get('text', '')))}</li>")
    highlight_html = "\n".join(highlight_items)

    open_html = "\n".join(f"<li>{e(str(o.get('text', '')))}</li>" for o in tracks.get("open_work", []))

    note_html = ""
    if done_note:
        note_html = f'<p class="muted">{e(done_note)}</p>'
    elif placeholder:
        note_html = '<p class="muted">Placeholder: the maintainer has not set the wording yet.</p>'

    done_cls = "done warn" if placeholder else "done"
    done_block = f'<section class="{done_cls}"><strong>Done — definition</strong><p>{e(done_text)}</p>{note_html}</section>'

    missing_txt = ", ".join(e(m) for m in missing) or "none"
    extra_txt = f" Unlisted in LAYERS: {', '.join(e(x) for x in extra)}." if extra else ""

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        f"""<!doctype html>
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
a {{ color: var(--accent); text-decoration: none; }}
a:hover {{ text-decoration: underline; }}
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
<p class="stamp"><a href="https://github.com/{REPO_SLUG}/tree/{BRANCH_NAME}">{e(BRANCH)}</a> @
<a href="https://github.com/{REPO_SLUG}/commit/{e(full_rev)}"><code>{e(rev)}</code></a> ({e(rev_date)}) ·
generated {e(generated)} · republished hourly when the tip moves · zero point:
<a href="https://github.com/{REPO_SLUG}/releases/tag/{e(ZERO_POINT)}"><code>{e(ZERO_POINT)}</code></a></p>
</header>
{done_block}
<section class="tiles">
{tile_html}
</section>
<section>
<h2>Computed from repo guards <span class="chip">machine</span></h2>
<div class="track"><div class="trackhead"><strong>Crate coverage</strong><span class="muted">{present_named} / {named} · {covered}%</span></div>
{bar(covered)}<p class="muted">Layers from <code>scripts/check_crate_layers.py</code>. Missing: {missing_txt}.{extra_txt}</p></div>
<div class="track"><div class="trackhead"><strong>Rust share (workspace vs C/C++)</strong><span class="muted">{share}%</span></div>
{bar(share)}<p class="muted">{r_loc:,} Rust ({r_groups['runtime']:,} runtime/base · {r_groups['build']:,} build · {r_groups['tool']:,} tool/test) vs {c_total:,}-line C/C++ budget (+{plat_total} platform lines, includes tests + headers{e(c_delta_note)}). The ratchet keeps C/C++ from growing.</p></div>
<div class="track"><div class="trackhead"><strong>Knowledge ledger (C driver fixes &amp; notes)</strong><span class="muted">{kl_resolved:,} / {kl_total:,} · {kl_pct}%</span></div>
{bar(kl_pct)}<p class="muted">{kl_counts['test']} test · {kl_counts['corpus']} corpus · {kl_counts['quirk']} quirk · {kl_counts['obsolete']} obsolete · {kl_counts['open']:,} open across {kl_files} files in <code>peanuts-docs/development/core/ledger/</code>.</p></div>
<div class="track"><div class="trackhead"><strong>Function ledger (removed C)</strong><span class="muted">{fn_accounted} accounted ({moved} moved · {gone} gone) · {open_} open · {fn_files} files</span></div>
{bar(fn_pct)}<p class="muted">Rows in <code>peanuts-docs/development/core/functions/</code> record where removed C functions and driver/switch branches went; CI requires 0 open.</p>
<details><summary>{len(ceiling_exceptions)} baseline ceiling exceptions + {len(platform_only)} platform-guard-only entries</summary><ul>{exc_html}</ul></details></div>
</section>
<section>
<h2>Tracks <span class="chip">manual</span></h2>
{chr(10).join(track_row(t) for t in track_list) or "<p class='muted'>No tracks in tracks.toml.</p>"}
</section>
{f'<section><h2>Highlights <span class="chip">manual</span></h2><ul>{highlight_html}</ul></section>' if highlight_html else ""}
{f'<section><h2>Open work <span class="chip">manual</span></h2><ul>{open_html}</ul></section>' if open_html else ""}
<section>
<h2>Recent commits <span class="chip">machine</span></h2>
<p class="muted">Last {len(feed)} commits on {e(BRANCH)}:</p>
<ul>{commit_html}</ul>
</section>
<footer>Every computed number comes from guard-enforced repo files in <a href="https://github.com/{REPO_SLUG}/tree/{BRANCH_NAME}">{e(REPO_SLUG)}</a>:
<code>scripts/c_subsystem_baseline.json</code> (C/C++ budget), <code>scripts/check_crate_layers.py</code> (crate plan),
<code>crates/</code> (Rust lines), <code>peanuts-docs/development/core/ledger/</code> (knowledge ledger),
<code>peanuts-docs/development/core/functions/</code> (function ledger), and <code>git log</code> (feed).
Track lines, highlights, open work, and the done definition are manual in
<a href="{TRACKER_URL}/blob/main/tracks.toml"><code>tracks.toml</code></a> and carry their own update dates.
Regenerate: <code>python3 generate_tracker.py --repo &lt;core-v2 checkout&gt; --out site/index.html</code></footer>
</body>
</html>
""",
        encoding="utf-8",
    )
    print(
        f"wrote {out} ({rev} @ {rev_date}): C {c_total:,}/{c_files}, Rust {r_loc:,}, "
        f"crates {present_named}/{named}, knowledge {kl_resolved}/{kl_total}, "
        f"functions {moved}+{gone} filled / {open_} open, exceptions {len(ceiling_exceptions)}+{len(platform_only)}"
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", required=True, help="path to a core-v2 checkout (read-only)")
    ap.add_argument("--out", default="site/index.html", help="HTML page to write")
    ap.add_argument(
        "--tracks",
        default=str(Path(__file__).resolve().parent / "tracks.toml"),
        help="manual content file (default: tracks.toml next to this script)",
    )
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
