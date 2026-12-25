#!/usr/bin/env python3
"""Generate the core-v2 migration tracker page.

Everything on the page is computed from guard-enforced repo state (never hand-typed):
  scripts/c_subsystem_baseline.json            the C/C++ line budget, runtime breakdown, hotspots, exceptions, platform guards
  scripts/check_crate_layers.py                LAYERS: the named crate plan (scaffolding coverage)
  crates/**/*.rs                               the Rust lines actually ported
  peanuts-docs/development/core/functions/     the function ledger: moved / gone / open rows (recursive)
  peanuts-docs/development/core/ledger/        the knowledge ledger: driver fixes & notes triaged vs open
  scripts/driver_branch_baseline.json          driver branches outside HAL
  scripts/hotpath_env_allowlist.tsv            hot-path env allowlist
  tests/known_failures.tsv                     known failing tool tests
  scripts/rust_core_gate.py                    FMT_PENDING crates
  git log                                      recent commits on the checked-out rev
  --prs <json>                                 optional open PRs JSON from GitHub's pulls API

The only manual content is tracks.toml next to this script (done definition, track A-F checklists,
open work, highlights). The page stamps the rev and time it was generated at, emits meta.json
beside --out for live browser auto-refresh, and reads the checkout only.

  python3 generate_tracker.py --repo <core-v2 checkout> --out site/index.html
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import html
import json
import re
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from datetime import datetime, timezone
from pathlib import Path

REPO_SLUG = "davdxpx/peanuts-native"
BRANCH_NAME = "core-v2"
BRANCH = "davdxpx/core-v2"
TRACKER_URL = "https://github.com/g0giberry/core-v2-tracker"
STATUS_WIDTH = {"not started": 0, "in progress": 50, "mostly landed": 75, "landed": 100, "done": 100}

RUNTIME_LAYERS = {"base", "runtime", "backend", "link"}
BUILD_LAYERS = {"build"}
TIME_WINDOWS: list[tuple[str, str, int]] = [
    ("7d", "7d", 7 * 86400),
    ("24h", "24h", 24 * 3600),
    ("6h", "6h", 6 * 3600),
]
WINDOW_LABELS = {
    "7d": "last 7d",
    "24h": "last 24h",
    "6h": "last 6h",
}
ARCHIVE_PATHS = ("crates", "engine", "scripts", "peanuts-docs", "tests", "app", "packer", ".github")
STATE_RANK = {"open": 0, "built": 1, "done": 2}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout


def to_utc_iso(ts: str) -> tuple[str, str, str]:
    """Parse an ISO-8601 timestamp and return (iso_z, short_utc, full_utc)."""
    dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00")).astimezone(timezone.utc)
    return (
        dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        dt.strftime("%b %d, %H:%M UTC"),
        dt.strftime("%Y-%m-%d %H:%M UTC"),
    )


def classify_c_path(path: str) -> str:
    if "/tests/" in path or "/test/" in path or path.endswith(("_test.c", "_test.cpp")):
        return "tests"
    if (
        "fsr3/" in path
        or "gsr2/" in path
        or path.endswith("_spv.h")
        or "ndsr_" in path
        or "present_fsr" in path
        or "present_sgsr" in path
    ):
        return "spv"
    if path.startswith("engine/gfx/"):
        return "gfx"
    if path.startswith("engine/host/"):
        return "host"
    return "other"


def c_budget(
    repo: Path,
) -> tuple[
    int,
    int,
    int,
    list[tuple[str, int, str, int, str]],
    list[tuple[str, int, int, str]],
    dict[str, int],
    dict[str, int],
]:
    """Return (total_ceiling, file_count, platform_total, ceiling_exceptions, platform_only, breakdown, files_map)."""
    base_path = repo / "scripts" / "c_subsystem_baseline.json"
    if not base_path.is_file():
        return 0, 0, 0, [], [], {"gfx": 0, "host": 0, "other": 0, "tests": 0, "spv": 0}, {}
    data = json.loads(base_path.read_text(encoding="utf-8"))
    total = count = platform_total = 0
    ceiling_exceptions: list[tuple[str, int, str, int, str]] = []
    platform_only: list[tuple[str, int, int, str]] = []
    breakdown = {"gfx": 0, "host": 0, "other": 0, "tests": 0, "spv": 0}
    files_map: dict[str, int] = {}
    raw_files = data.get("files", {})
    if isinstance(raw_files, list):
        for path in raw_files:
            ps = str(path)
            count += 1
            files_map[ps] = 0
        return 0, count, 0, [], [], breakdown, files_map
    for path, value in raw_files.items():
        if isinstance(value, dict):
            ceiling = int(value["ceiling"])
            exc = str(value.get("exception", "")).strip()
            plat_lines = int(value.get("platform_lines", 0) or 0)
            plat_exc = str(value.get("platform_exception", "")).strip()
            platform_total += plat_lines
            if exc:
                ceiling_exceptions.append((path, ceiling, exc, plat_lines, plat_exc))
            elif plat_lines > 0 or plat_exc:
                platform_only.append((path, ceiling, plat_lines, plat_exc))
        else:
            ceiling = int(value)
        total += ceiling
        count += 1
        breakdown[classify_c_path(path)] += ceiling
        files_map[path] = ceiling
    return total, count, platform_total, ceiling_exceptions, platform_only, breakdown, files_map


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


def function_ledger(repo: Path) -> tuple[int, int, int, int, dict[str, tuple[int, int, int]]]:
    """Return (moved, gone, open_, tsv_count, per_src_file) across peanuts-docs/development/core/functions/**/*.tsv."""
    moved = gone = open_ = tsv_count = 0
    per_file: dict[str, tuple[int, int, int]] = {}
    fn_dir = repo / "peanuts-docs" / "development" / "core" / "functions"
    if not fn_dir.is_dir():
        return 0, 0, 0, 0, per_file
    for tsv in sorted(fn_dir.rglob("*.tsv")):
        tsv_count += 1
        fm = fg = fo = 0
        for line in tsv.read_text(encoding="utf-8", errors="replace").splitlines()[1:]:
            if not line.strip():
                continue
            fields = line.split("\t")
            fate = fields[4].strip() if len(fields) > 4 else ""
            if fate == "moved":
                moved += 1
                fm += 1
            elif fate == "gone":
                gone += 1
                fg += 1
            elif fate in ("", "open"):
                open_ += 1
                fo += 1
        rel = tsv.relative_to(fn_dir).as_posix()
        src = rel[:-4] if rel.endswith(".tsv") else rel
        per_file[src] = (fm, fg, fo)
    return moved, gone, open_, tsv_count, per_file


def knowledge_ledger(repo: Path) -> tuple[dict[str, int], int, dict[str, tuple[int, int]]]:
    """Return (counts_by_disposition, tsv_count, per_file_open_total) across ledger/**/*.tsv."""
    counts = {"test": 0, "corpus": 0, "quirk": 0, "obsolete": 0, "open": 0}
    per_file: dict[str, tuple[int, int]] = {}
    tsv_count = 0
    ld_dir = repo / "peanuts-docs" / "development" / "core" / "ledger"
    if not ld_dir.is_dir():
        return counts, 0, per_file
    for tsv in sorted(ld_dir.rglob("*.tsv")):
        tsv_count += 1
        f_open = f_total = 0
        for line in tsv.read_text(encoding="utf-8", errors="replace").splitlines()[1:]:
            if not line.strip():
                continue
            fields = line.split("\t")
            disp = fields[3].strip() if len(fields) > 3 else ""
            if disp in counts:
                counts[disp] += 1
                f_total += 1
                if disp == "open":
                    f_open += 1
        src_name = tsv.name[:-4] if tsv.name.endswith(".tsv") else tsv.name
        per_file[src_name] = (f_open, f_total)
    return counts, tsv_count, per_file


def c_hotspots(
    files_map: dict[str, int], per_file_kl: dict[str, tuple[int, int]], limit: int = 10
) -> list[tuple[str, int, int, int]]:
    """Return top `limit` largest core C runtime files (gfx/host) with (path, ceiling, kl_open, kl_total)."""
    rows: list[tuple[int, str, int, int]] = []
    for path, ceiling in files_map.items():
        if classify_c_path(path) not in ("gfx", "host"):
            continue
        kl_open, kl_total = per_file_kl.get(Path(path).name, (0, 0))
        rows.append((ceiling, path, kl_open, kl_total))
    rows.sort(reverse=True)
    return [(path, ceiling, kl_open, kl_total) for ceiling, path, kl_open, kl_total in rows[:limit]]


def guard_debt(repo: Path) -> dict:
    """Read guard-enforced allowlists and pending debt lists."""
    driver_branches = 0
    db_path = repo / "scripts" / "driver_branch_baseline.json"
    if db_path.is_file():
        db = json.loads(db_path.read_text(encoding="utf-8"))
        driver_branches = len(db.get("ceilings", {}))

    hotpath_env: list[tuple[str, str]] = []
    hp_path = repo / "scripts" / "hotpath_env_allowlist.tsv"
    if hp_path.is_file():
        for line in hp_path.read_text(encoding="utf-8", errors="replace").splitlines()[1:]:
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            parts = line.split("\t", 1)
            hotpath_env.append((parts[0].strip(), parts[1].strip() if len(parts) > 1 else ""))

    known_failures: list[tuple[str, str, str, str]] = []
    kf_path = repo / "tests" / "known_failures.tsv"
    if kf_path.is_file():
        for line in kf_path.read_text(encoding="utf-8", errors="replace").splitlines()[1:]:
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            parts = (line.split("\t") + ["", "", "", ""])[:4]
            known_failures.append((parts[0].strip(), parts[1].strip(), parts[2].strip(), parts[3].strip()))

    fmt_pending: list[str] = []
    gate_path = repo / "scripts" / "rust_core_gate.py"
    if gate_path.is_file():
        tree = ast.parse(gate_path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "FMT_PENDING" for t in node.targets):
                fmt_pending = list(ast.literal_eval(node.value))
                break
            if (
                isinstance(node, ast.AnnAssign)
                and getattr(node.target, "id", None) == "FMT_PENDING"
                and node.value is not None
            ):
                fmt_pending = list(ast.literal_eval(node.value))
                break

    return {
        "driver_branches": driver_branches,
        "hotpath_env": hotpath_env,
        "known_failures": known_failures,
        "fmt_pending": fmt_pending,
    }


def certified_devices(repo: Path) -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    """Return (physical_devices, all_profiles) from tests/testlab/certified.tsv."""
    cert_path = repo / "tests" / "testlab" / "certified.tsv"
    if not cert_path.is_file():
        return [], []
    all_rows: list[tuple[str, str, str]] = []
    for line in cert_path.read_text(encoding="utf-8", errors="replace").splitlines()[1:]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 3:
            all_rows.append((parts[0].strip(), parts[1].strip(), parts[2].strip()))
    phys = [r for r in all_rows if not r[0].endswith("-sim")]
    return phys, all_rows


def importer_lines(files_map: dict[str, int]) -> tuple[int, int]:
    """Return (lines, file_count) for engine/peanuts/import/ + pack_worker/."""
    lines = count = 0
    for path, n in files_map.items():
        if path.startswith(("engine/peanuts/import/", "engine/peanuts/pack_worker/")):
            lines += n
            count += 1
    return lines, count


def track_machine_summary(
    track_id: str,
    c_cats: dict[str, int],
    c_files_map: dict[str, int],
    kl_open: int,
    missing_crates: list[str],
    debt: dict,
    cert_phys: list[tuple[str, str, str]],
) -> str:
    """Return a concise machine-verified gap summary for a track, or empty string."""
    kf = debt["known_failures"]
    if track_id == "B":
        imp_loc, imp_files = importer_lines(c_files_map)
        imp_kf = sum(1 for _, area, _, _ in kf if area == "importer")
        return f"C import/pack_worker: {imp_loc:,} lines ({imp_files} files) · {imp_kf} importer known failing test(s)"
    if track_id == "C":
        rtc_kf = sum(1 for _, area, _, _ in kf if "rt-config" in area)
        return f"hotpath env allowlist: {len(debt['hotpath_env'])} · {rtc_kf} rt-config known failing test(s)"
    if track_id == "D":
        miss = ", ".join(missing_crates) or "none"
        return (
            f"engine/gfx: {c_cats['gfx']:,} lines · {kl_open:,} open ledger notes · "
            f"missing crates: {miss} · driver branches outside HAL: {debt['driver_branches']}"
        )
    if track_id == "E":
        app_kf = sum(1 for _, area, _, _ in kf if area in ("app", "rt-companion", "engine/peanuts"))
        return f"{app_kf} app/companion known failing test(s)"
    if track_id == "F":
        names = ", ".join(m for _, m, _ in cert_phys) or "none"
        return f"{len(cert_phys)} certified physical devices ({names}) · {len(kf)} known failing tool tests"
    return ""


def commits(repo: Path, n: int = 12) -> list[tuple[str, str, str, str]]:
    """Return [(full_hash, short_hash, committer_iso, subject), ...]."""
    out = git(repo, "log", f"-n{n}", "--format=%H\t%h\t%cI\t%s")
    rows: list[tuple[str, str, str, str]] = []
    for line in out.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 3)
        if len(parts) == 4:
            rows.append((parts[0], parts[1], parts[2], parts[3]))
    return rows


def _normalize_pr_files(raw_files: object) -> tuple[list[dict], int, int]:
    """Normalize REST or GraphQL PR file entries to [{path, status, additions, deletions}]."""
    if not isinstance(raw_files, list):
        return [], 0, 0
    files: list[dict] = []
    tot_add = 0
    tot_del = 0
    for entry in raw_files:
        if not isinstance(entry, dict):
            continue
        path = str(entry.get("filename") or entry.get("path") or "").strip()
        if not path:
            continue
        status = str(entry.get("status") or entry.get("changeType") or "modified").strip().lower()
        additions = int(entry.get("additions") or 0)
        deletions = int(entry.get("deletions") or 0)
        tot_add += additions
        tot_del += deletions
        files.append(
            {
                "path": path,
                "status": status,
                "additions": additions,
                "deletions": deletions,
            }
        )
    return files, tot_add, tot_del


def load_prs(prs_path: Path | None) -> tuple[list[dict] | None, str]:
    """Return (normalized_pr_list_or_None, prs_hash). None means --prs was not provided."""
    if prs_path is None or not prs_path.is_file():
        return None, ""
    raw = json.loads(prs_path.read_text(encoding="utf-8"))
    prs: list[dict] = []
    for item in raw:
        created_iso, created_short, created_full = to_utc_iso(str(item["created_at"]))
        updated_iso, updated_short, updated_full = to_utc_iso(str(item["updated_at"]))
        files, tot_add, tot_del = _normalize_pr_files(item.get("files"))
        head_obj = item.get("head")
        head_sha = str(head_obj.get("sha", "")).strip() if isinstance(head_obj, dict) else ""
        prs.append(
            {
                "number": int(item["number"]),
                "title": str(item.get("title", "")),
                "html_url": str(item.get("html_url", "")),
                "author": str((item.get("user") or {}).get("login", "")),
                "base": str((item.get("base") or {}).get("ref", "")),
                "draft": bool(item.get("draft", False)),
                "head_sha": head_sha,
                "created_iso": created_iso,
                "created_short": created_short,
                "created_full": created_full,
                "updated_iso": updated_iso,
                "updated_short": updated_short,
                "updated_full": updated_full,
                "files": files,
                "file_count": len(files),
                "files_truncated": bool(item.get("files_truncated", False)),
                "additions": tot_add,
                "deletions": tot_del,
            }
        )
    prs.sort(key=lambda p: p["updated_iso"], reverse=True)
    digest_items = []
    for p in prs:
        row = [p["number"], p["updated_iso"], p["title"], p["draft"]]
        if p["head_sha"]:
            row.append(p["head_sha"])
        digest_items.append(row)
    digest_src = json.dumps(
        sorted(digest_items, key=lambda x: x[0]),
        separators=(",", ":"),
    ).encode("utf-8")
    prs_hash = hashlib.sha256(digest_src).hexdigest()[:12]
    return prs, prs_hash


def _is_test_path(rel: str) -> bool:
    return (
        "/tests/" in rel
        or "/test/" in rel
        or rel.endswith(("_test.c", "_test.cpp", "_tests.rs", "JvmTest.java"))
    )


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Convert a Path.glob-style pattern (*, **) to a compiled regex."""
    out: list[str] = ["^"]
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                if i + 2 < n and pattern[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                else:
                    out.append(".*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def _glob_match(rel_path: str, pattern: str) -> bool:
    return bool(_glob_to_regex(pattern).match(rel_path))


def _cell_match_spec(cell: dict) -> tuple[set[str], list[str], list[str]]:
    """Return (exact_paths, globs, crate_prefixes) for a Feature Map cell's check table."""
    check = cell.get("check")
    if not isinstance(check, dict):
        return set(), [], []
    kind = str(check.get("kind", "")).strip()
    exact: set[str] = set()
    globs: list[str] = []
    prefixes: list[str] = []

    if kind == "rg_rule":
        exact.add("crates/rt-rendergraph/src/abi.rs")
    elif kind == "rust_default":
        rel = str(check.get("file", "")).strip()
        if rel:
            exact.add(rel)
    elif kind == "c_retired":
        for p in check.get("paths", []):
            exact.add(str(p).strip())
    elif kind == "path_exists":
        for key in ("paths", "absent_paths", "absent_c"):
            for p in check.get(key, []):
                ps = str(p).strip()
                if not ps:
                    continue
                exact.add(ps)
                parts = ps.split("/")
                if len(parts) == 3 and parts[0] == "crates" and parts[2] == "Cargo.toml":
                    prefixes.append(f"crates/{parts[1]}/")
    elif kind == "env_switch":
        ig = str(check.get("impl_glob", "")).strip()
        if ig:
            globs.append(ig)
    elif kind == "symbol_wired":
        ig = str(check.get("impl_glob", "")).strip()
        if ig:
            globs.append(ig)
        for key in ("absent_c", "absent_paths"):
            for p in check.get(key, []):
                ps = str(p).strip()
                if ps:
                    exact.add(ps)
    return exact, globs, prefixes


def _agg_pr_status(statuses: list[str]) -> str:
    if not statuses:
        return "modified"
    uniq = set(statuses)
    if len(uniq) == 1:
        return next(iter(uniq))
    if "removed" in uniq:
        return "removed"
    if "added" in uniq:
        return "added"
    return "modified"


def _group_pr_files(files: list[dict]) -> list[tuple[str, list[dict]]]:
    """Group PR files into Core C runtime, Rust crates, and Other."""
    core_c: list[dict] = []
    rust: list[dict] = []
    other: list[dict] = []
    for f in files:
        p = str(f.get("path", ""))
        if classify_c_path(p) in ("gfx", "host"):
            core_c.append(f)
        elif p.startswith("crates/"):
            rust.append(f)
        else:
            other.append(f)
    groups: list[tuple[str, list[dict]]] = []
    if core_c:
        groups.append(("Core C runtime", core_c))
    if rust:
        groups.append(("Rust crates", rust))
    if other:
        groups.append(("Other", other))
    return groups


def map_prs_to_cells(
    prs: list[dict] | None,
    feat_groups: list[dict],
    file_groups: list[dict],
) -> dict:
    """Map open PRs targeting core-v2 onto Feature Map and C -> Rust file cells."""
    result: dict = {"core_prs": [], "prs": {}, "feat": {}, "files": {}}
    if not prs:
        return result

    core_prs = [p for p in prs if p.get("base", "") in ("", BRANCH_NAME)]
    for p in core_prs:
        num = int(p["number"])
        result["core_prs"].append(num)
        result["prs"][str(num)] = {
            "number": num,
            "title": str(p.get("title", "")),
            "url": str(p.get("html_url", "")) or f"https://github.com/{REPO_SLUG}/pull/{num}",
            "author": str(p.get("author", "")),
            "draft": bool(p.get("draft", False)),
            "file_count": int(p.get("file_count", 0)),
            "files_truncated": bool(p.get("files_truncated", False)),
            "additions": int(p.get("additions", 0)),
            "deletions": int(p.get("deletions", 0)),
            "feat_cells": [],
            "file_cells": [],
        }

    # Feature map matches
    for g in feat_groups:
        gname = str(g.get("name", ""))
        for cell in g.get("cells", []):
            cid = str(cell.get("id", "?"))
            cell_key = f"{gname}/{cid}"
            exact, globs, prefixes = _cell_match_spec(cell)
            if not (exact or globs or prefixes):
                continue
            hits: list[dict] = []
            for p in core_prs:
                pfiles = p.get("files") or []
                matched_files: list[dict] = []
                for f in pfiles:
                    fp = f["path"]
                    if fp in exact:
                        matched_files.append(f)
                        continue
                    if any(fp.startswith(pref) for pref in prefixes):
                        matched_files.append(f)
                        continue
                    if globs and not _is_test_path(fp) and any(_glob_match(fp, pat) for pat in globs):
                        matched_files.append(f)
                if matched_files:
                    num = int(p["number"])
                    hits.append(
                        {
                            "pr": num,
                            "additions": sum(f["additions"] for f in matched_files),
                            "deletions": sum(f["deletions"] for f in matched_files),
                            "files": [f["path"] for f in matched_files],
                            "status": _agg_pr_status([f["status"] for f in matched_files]),
                        }
                    )
                    result["prs"][str(num)]["feat_cells"].append(cell_key)
            if hits:
                result["feat"][cell_key] = hits

    # File map matches
    for g in file_groups:
        gname = str(g.get("name", ""))
        for cell in g.get("cells", []):
            cid = str(cell.get("id", "?"))
            cell_key = f"{gname}/{cid}"
            crate_name = cell.get("crate")
            rel_path = cell.get("rel_path")
            hits = []
            for p in core_prs:
                pfiles = p.get("files") or []
                matched_files = []
                retires = False
                adds_crate = False
                if crate_name:
                    pref = f"crates/{crate_name}/"
                    cargo_path = f"{pref}Cargo.toml"
                    for f in pfiles:
                        if f["path"].startswith(pref):
                            matched_files.append(f)
                            if f["path"] == cargo_path and f["status"] == "added":
                                adds_crate = True
                elif rel_path:
                    for f in pfiles:
                        if f["path"] == rel_path:
                            matched_files.append(f)
                            if f["status"] == "removed":
                                retires = True
                if matched_files:
                    num = int(p["number"])
                    hits.append(
                        {
                            "pr": num,
                            "additions": sum(f["additions"] for f in matched_files),
                            "deletions": sum(f["deletions"] for f in matched_files),
                            "files": [f["path"] for f in matched_files],
                            "status": _agg_pr_status([f["status"] for f in matched_files]),
                            "retires": retires,
                            "adds_crate": adds_crate,
                        }
                    )
                    result["prs"][str(num)]["file_cells"].append(cell_key)
            if hits:
                result["files"][cell_key] = hits

    return result


_RG_CONST_RE = re.compile(r"pub\s+const\s+(PN_RG_RULE_[A-Z0-9_]+)\s*:\s*u32\s*=\s*([^;]+);")
_RG_DEFAULT_RE = re.compile(r"pub\s+const\s+PN_RG_RULES_DEFAULT\s*:\s*u32\s*=\s*([^;]+);")
_RG_REF_RE = re.compile(r"\b(PN_RG_RULE_[A-Z0-9_]+)\b")
_RUST_TEST_RE = re.compile(r"^[ \t]*#\[cfg\(test\)\]", re.MULTILINE)
_RUST_ASSERT_BLOCK_RE = re.compile(r"const\s+_:\s*\(\)\s*=\s*assert!\([^;]*\);", re.DOTALL)
_ATOMIC_NEW_RE = re.compile(r"Atomic[A-Za-z0-9]+::new\(\s*(.*?)\s*\)$")
VALID_CELL_STATES = ("done", "built", "open")
VALID_CHECK_KINDS = ("rg_rule", "rust_default", "c_retired", "env_switch", "symbol_wired", "path_exists")


def _eval_u32_expr(expr: str, env: dict[str, int]) -> int:
    """Evaluate a simple Rust u32 const expression (int literals, 1 << n, |)."""
    val = 0
    for raw_part in expr.split("|"):
        part = raw_part.strip().strip("()")
        if not part:
            continue
        if part in env:
            val |= env[part]
        elif "<<" in part:
            lhs, rhs = part.split("<<", 1)
            val |= int(lhs.strip().replace("_", ""), 0) << int(rhs.strip().replace("_", ""), 0)
        else:
            val |= int(part.replace("_", ""), 0)
    return val


def _strip_rust_tests(text: str) -> str:
    """Strip Rust `#[cfg(test)]` modules/functions from the tail of a source file."""
    m = _RUST_TEST_RE.search(text)
    return text[: m.start()] if m else text


def _extract_brace_block(text: str, start_idx: int) -> str:
    """Return the substring from the first '{' at/after start_idx through its matching '}'."""
    open_idx = text.find("{", start_idx)
    if open_idx == -1:
        return ""
    depth = 0
    for i in range(open_idx, len(text)):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_idx : i + 1]
    return text[open_idx:]


class ProbeContext:
    """Cached read-only repository probe context for machine-checked Feature Map cells."""

    def __init__(
        self,
        repo: Path,
        c_files_map: dict[str, int],
        fn_per_file: dict[str, tuple[int, int, int]],
    ) -> None:
        self.repo = repo
        self.c_files_map = c_files_map
        self.fn_per_file = fn_per_file
        self._text_cache: dict[str, str | None] = {}
        self._glob_cache: dict[tuple[str, str, bool], tuple[bool, str | None]] = {}
        self._rg_cache: tuple[dict[str, int], int, set[str]] | None = None
        self._env_cache: dict[str, tuple[str, str]] | None = None

    def read_text(self, rel_path: str) -> str | None:
        if rel_path not in self._text_cache:
            p = self.repo / rel_path
            if p.is_file():
                self._text_cache[rel_path] = p.read_text(encoding="utf-8", errors="replace")
            else:
                self._text_cache[rel_path] = None
        return self._text_cache[rel_path]

    def path_exists(self, rel_path: str) -> bool:
        return (self.repo / rel_path).exists()

    def parse_rg_rules(self) -> tuple[dict[str, int], int, set[str]]:
        """Return (rule_bits, default_mask, active_rules) from crates/rt-rendergraph."""
        if self._rg_cache is not None:
            return self._rg_cache
        defs: dict[str, int] = {}
        default_mask = 0
        active: set[str] = set()
        abi_rel = "crates/rt-rendergraph/src/abi.rs"
        abi_text = self.read_text(abi_rel)
        if abi_text:
            abi_code = _strip_rust_tests(abi_text)
            for m in _RG_CONST_RE.finditer(abi_code):
                name, expr = m.group(1), m.group(2)
                try:
                    defs[name] = _eval_u32_expr(expr, defs)
                except ValueError:
                    continue
            dm = _RG_DEFAULT_RE.search(abi_code)
            if dm:
                try:
                    default_mask = _eval_u32_expr(dm.group(1), defs)
                except ValueError:
                    default_mask = 0

        rg_dir = self.repo / "crates" / "rt-rendergraph" / "src"
        if rg_dir.is_dir():
            for p in sorted(rg_dir.glob("*.rs")):
                rel = p.relative_to(self.repo).as_posix()
                txt = self.read_text(rel) or ""
                code = _strip_rust_tests(txt)
                if rel == abi_rel:
                    code = _RG_CONST_RE.sub("", code)
                    code = _RG_DEFAULT_RE.sub("", code)
                    code = _RUST_ASSERT_BLOCK_RE.sub("", code)
                active.update(_RG_REF_RE.findall(code))

        eng_dir = self.repo / "engine"
        if eng_dir.is_dir():
            for ext in ("*.c", "*.h"):
                for p in sorted(eng_dir.rglob(ext)):
                    rel = p.relative_to(self.repo).as_posix()
                    if rel == "engine/include/pn_rendergraph.h" or "/tests/" in rel or "/test/" in rel:
                        continue
                    txt = self.read_text(rel) or ""
                    active.update(_RG_REF_RE.findall(txt))

        self._rg_cache = (defs, default_mask, active)
        return self._rg_cache

    def parse_env_switches(self) -> dict[str, tuple[str, str]]:
        """Return mapping name -> (class, meaning) from peanuts-docs/reference/env_switches.tsv."""
        if self._env_cache is not None:
            return self._env_cache
        switches: dict[str, tuple[str, str]] = {}
        txt = self.read_text("peanuts-docs/reference/env_switches.tsv")
        if txt:
            for line in txt.splitlines()[1:]:
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) >= 3:
                    switches[parts[0].strip()] = (parts[1].strip(), parts[2].strip())
        self._env_cache = switches
        return switches

    def glob_matches(self, glob_pat: str, regex_pat: str, exclude_tests: bool = True) -> tuple[bool, str | None]:
        """Return (matched, first_rel_path) searching files matching glob_pat with regex_pat."""
        key = (glob_pat, regex_pat, exclude_tests)
        if key in self._glob_cache:
            return self._glob_cache[key]
        cre = re.compile(regex_pat)
        hit: str | None = None
        for p in sorted(self.repo.glob(glob_pat)):
            if not p.is_file():
                continue
            rel = p.relative_to(self.repo).as_posix()
            parts = rel.split("/")
            if "target" in parts and parts[0] == "crates":
                continue
            if exclude_tests and (
                "/tests/" in rel or "/test/" in rel or rel.endswith(("_test.c", "_test.cpp", "_tests.rs", "JvmTest.java"))
            ):
                continue
            txt = self.read_text(rel)
            if txt is None:
                continue
            body = _strip_rust_tests(txt) if (exclude_tests and rel.endswith(".rs")) else txt
            if cre.search(body):
                hit = rel
                break
        res = (hit is not None, hit)
        self._glob_cache[key] = res
        return res

    def rust_default_value(self, rel_path: str, struct_name: str | None, field_name: str) -> str | None:
        """Extract the default initializer expression for `field_name` in a Rust source file."""
        txt = self.read_text(rel_path)
        if not txt:
            return None
        code = _strip_rust_tests(txt)
        scopes: list[str] = []
        if struct_name:
            for pat in (
                rf"\bimpl\s+Default\s+for\s+{re.escape(struct_name)}\b",
                rf"\bimpl\s+{re.escape(struct_name)}\b",
            ):
                for m in re.finditer(pat, code):
                    scopes.append(_extract_brace_block(code, m.start()))
            if not scopes:
                return None
        else:
            scopes.append(code)
        field_re = re.compile(rf"(?m)^\s*{re.escape(field_name)}\s*:\s*([^,\n}}]+)")
        for scope in scopes:
            fm = field_re.search(scope)
            if fm:
                raw = fm.group(1).strip()
                am = _ATOMIC_NEW_RE.match(raw)
                return am.group(1).strip() if am else raw
        return None


def _absent_blockers(ctx: ProbeContext, check: dict) -> list[str]:
    """Return human-readable list of still-present paths/C files/switches that block 'done'."""
    blockers: list[str] = []
    for p in check.get("absent_c", []):
        if p in ctx.c_files_map:
            blockers.append(f"{p} ({ctx.c_files_map[p]:,} lines)")
    for p in check.get("absent_paths", []):
        if ctx.path_exists(p):
            blockers.append(p)
    sw = check.get("absent_switch")
    if sw and sw in ctx.parse_env_switches():
        blockers.append(f"switch {sw} still active")
    return blockers


def evaluate_cell(cell: dict, ctx: ProbeContext | None) -> dict:
    """Evaluate a Feature Map cell using its declarative `check` probe when available."""
    out = dict(cell)
    check = cell.get("check")
    if not check:
        st = str(cell.get("state", "open")).strip().lower()
        out["state"] = st if st in VALID_CELL_STATES else "open"
        out["source"] = "manual"
        out["evidence"] = str(cell.get("note", "")).strip()
        return out

    kind = str(check.get("kind", "")).strip()
    if kind not in VALID_CHECK_KINDS:
        raise ValueError(f"Unknown check kind {kind!r} for cell {cell.get('id', '?')!r}")

    if ctx is None:
        st = str(cell.get("state", "open")).strip().lower()
        out["state"] = st if st in VALID_CELL_STATES else "open"
        out["source"] = "machine"
        out["evidence"] = ""
        return out

    if kind == "rg_rule":
        rule = str(check["rule"])
        defs, default_mask, active = ctx.parse_rg_rules()
        bit = defs.get(rule)
        if bit is None:
            state, ev = "open", f"{rule} not defined"
        elif default_mask & bit:
            state, ev = "done", f"{rule} in PN_RG_RULES_DEFAULT (0x{default_mask:x})"
        elif rule in active:
            state, ev = "built", f"{rule} wired in runtime, not in default mask"
        else:
            state, ev = "open", f"{rule} defined only, not wired"

    elif kind == "rust_default":
        rel = str(check["file"])
        struct_name = check.get("struct")
        field_name = str(check["field"])
        val = ctx.rust_default_value(rel, str(struct_name) if struct_name else None, field_name)
        done_vals = [str(v).strip() for v in check.get("done", [])]
        nonzero = bool(check.get("done_if_nonzero", False))
        if val is None:
            state, ev = "open", f"{rel}: {field_name} not found"
        elif val in done_vals:
            state, ev = "done", f"{rel} {field_name} = {val}"
        elif nonzero and val not in ("0", "0.0", "0.0f32.to_bits()", "0.0f64.to_bits()", "false", "None"):
            state, ev = "done", f"{rel} {field_name} = {val}"
        else:
            state, ev = "built", f"{rel} {field_name} = {val} (not default-on)"

    elif kind == "c_retired":
        paths = [str(p) for p in check.get("paths", [])]
        if ctx.c_files_map:
            present = [f"{p} ({ctx.c_files_map[p]:,} lines)" for p in paths if p in ctx.c_files_map]
        else:
            present = [p for p in paths if ctx.path_exists(p)]
        if not present:
            state, ev = "done", f"retired: {', '.join(paths)}"
        else:
            state, ev = "open", f"remaining: {', '.join(present)}"

    elif kind == "env_switch":
        name = str(check["name"])
        patterns = [str(p) for p in check.get("default_on_patterns", [])]
        retired_is_done = bool(check.get("retired_is_done", True))
        impl_glob = check.get("impl_glob")
        impl_pat = check.get("impl_pattern")
        switches = ctx.parse_env_switches()
        if name in switches:
            _, meaning = switches[name]
            is_on = any(re.search(pat, meaning, re.IGNORECASE) for pat in patterns)
            if is_on:
                state, ev = "done", f"{name} default-on in env_switches.tsv"
            else:
                state, ev = "built", f"{name} present in env_switches.tsv (opt-in)"
        else:
            impl_ok = True
            impl_hit: str | None = None
            if impl_glob and impl_pat:
                impl_ok, impl_hit = ctx.glob_matches(str(impl_glob), str(impl_pat))
            if retired_is_done and impl_ok:
                ev_hit = f" ({impl_hit})" if impl_hit else ""
                state, ev = "done", f"{name} retired; live path{ev_hit}"
            elif impl_ok and impl_glob:
                state, ev = "built", f"impl in {impl_hit}; no default switch"
            else:
                state, ev = "open", f"{name} absent and impl not found"

    elif kind == "symbol_wired":
        impl_ok, impl_hit = ctx.glob_matches(str(check["impl_glob"]), str(check["impl_pattern"]))
        if not impl_ok:
            state, ev = "open", f"pattern not found in {check['impl_glob']}"
        else:
            caller_glob = check.get("caller_glob")
            caller_pat = check.get("caller_pattern")
            caller_ok = True
            caller_hit: str | None = None
            if caller_glob and caller_pat:
                caller_ok, caller_hit = ctx.glob_matches(str(caller_glob), str(caller_pat))
            blockers = _absent_blockers(ctx, check)
            if caller_ok and not blockers:
                ev = f"{impl_hit}" + (f" -> {caller_hit}" if caller_hit else "")
                state = "done"
            else:
                reasons: list[str] = []
                if not caller_ok:
                    reasons.append(f"unwired in {caller_glob}")
                reasons.extend(blockers)
                state, ev = "built", f"{impl_hit}; " + ", ".join(reasons)

    elif kind == "path_exists":
        paths = [str(p) for p in check.get("paths", [])]
        require_all = bool(check.get("all", True))
        found = [p for p in paths if ctx.path_exists(p)]
        ok = (len(found) == len(paths)) if require_all else bool(found)
        if not ok:
            missing = [p for p in paths if p not in found]
            state, ev = "open", f"missing: {', '.join(missing)}"
        else:
            blockers = _absent_blockers(ctx, check)
            if not blockers:
                state, ev = "done", f"present: {', '.join(found)}"
            else:
                state, ev = "built", f"present: {', '.join(found)}; " + ", ".join(blockers)

    out["state"] = state
    out["source"] = "machine"
    out["evidence"] = ev
    return out


def score_cells(cells: list[dict]) -> tuple[float, int, int]:
    """Return (score, total, pct) where done=1.0, built=0.5, open=0.0."""
    total = len(cells)
    score = 0.0
    for c in cells:
        st = str(c.get("state", "open")).strip().lower()
        if st == "done":
            score += 1.0
        elif st == "built":
            score += 0.5
    pct = round(100 * score / total) if total else 0
    return score, total, pct


def load_progress(
    repo: Path,
    progress_path: Path | None,
    ctx: ProbeContext | None = None,
) -> tuple[list[dict], str | None, str, int, int]:
    """Return (groups, repo_rel_path_or_None, baseline_note, machine_count, manual_count)."""
    groups: list[dict] = []
    repo_rel: str | None = None
    note = ""

    for rel in (
        "peanuts-docs/development/core/progress.toml",
        "peanuts-docs/development/core/progress.json",
    ):
        p = repo / rel
        if p.is_file():
            data = (
                json.loads(p.read_text(encoding="utf-8"))
                if rel.endswith(".json")
                else tomllib.loads(p.read_text(encoding="utf-8"))
            )
            groups = data.get("group", data.get("groups", []))
            base = str(data.get("baseline", "")).strip()
            repo_rel = rel
            note = f"Line {base}." if base else f"From {rel}."
            break
    else:
        if progress_path is not None and progress_path.is_file():
            data = tomllib.loads(progress_path.read_text(encoding="utf-8"))
            groups = data.get("group", [])
            base = str(data.get("baseline", "")).strip()
            upd = str(data.get("updated", "")).strip()
            note = " · ".join(x for x in (f"Seed {base}" if base else "", f"updated {upd}" if upd else "") if x)

    evaluated_groups: list[dict] = []
    machine_count = 0
    manual_count = 0
    for g in groups:
        ev_cells = []
        for c in g.get("cells", []):
            ec = evaluate_cell(c, ctx)
            if ec["source"] == "machine":
                machine_count += 1
            else:
                manual_count += 1
            ev_cells.append(ec)
        evaluated_groups.append({"name": g.get("name", ""), "cells": ev_cells})
    return evaluated_groups, repo_rel, note, machine_count, manual_count


def build_file_map(
    layers: dict[str, str],
    present_crates: set[str],
    c_files_map: dict[str, int],
    ceiling_exceptions: list[tuple[str, int, str, int, str]],
    fn_per_file: dict[str, tuple[int, int, int]],
    kl_per_file: dict[str, tuple[int, int]],
) -> list[dict]:
    """Build machine-computed C->Rust file/crate progress groups."""
    exc_paths = {p for p, *_ in ceiling_exceptions}
    state_order = {"done": 0, "built": 1, "open": 2}

    crate_cells = []
    for name in sorted(layers):
        in_repo = name in present_crates
        crate_cells.append(
            {
                "id": name,
                "crate": name,
                "state": "done" if in_repo else "open",
                "desc": f"crates/{name} ({layers[name]} layer) — {'present in workspace' if in_repo else 'planned, not yet created'}",
            }
        )
    crate_cells.sort(key=lambda c: (state_order[c["state"]], c["id"]))

    def c_group(label: str, prefixes: tuple[str, ...]) -> dict:
        all_paths = set()
        for p in c_files_map:
            if p.startswith(prefixes) and classify_c_path(p) not in ("tests", "spv"):
                all_paths.add(p)
        for p in fn_per_file:
            if p.startswith(prefixes) and "/tests/" not in p and "/test/" not in p:
                all_paths.add(p)
        cells = []
        for p in sorted(all_paths):
            in_base = p in c_files_map
            fm, fg, fo = fn_per_file.get(p, (0, 0, 0))
            kl_o, kl_t = kl_per_file.get(Path(p).name, (0, 0))
            kl_done = kl_t - kl_o
            if not in_base:
                st = "done"
                detail = f"retired C file · {fm} moved, {fg} gone"
            elif (fm + fg > 0) or (p in exc_paths) or (kl_done > 0):
                st = "built"
                bits = [f"{c_files_map[p]:,} lines"]
                if fm + fg:
                    bits.append(f"{fm} moved/{fg} gone")
                if kl_t:
                    bits.append(f"ledger {kl_done}/{kl_t}")
                if p in exc_paths:
                    bits.append("baseline exception")
                detail = " · ".join(bits)
            else:
                st = "open"
                detail = f"{c_files_map[p]:,} lines" + (f" · ledger {kl_done}/{kl_t}" if kl_t else "")
            cells.append({"id": Path(p).name, "rel_path": p, "state": st, "desc": f"{p} — {detail}"})
        cells.sort(key=lambda c: (state_order[c["state"]], c["id"]))
        return {"name": label, "cells": cells}

    groups = [
        {"name": "Rust crates (LAYERS)", "cells": crate_cells},
        c_group("Vulkan replay (vk_android)", ("engine/gfx/vk_android/",)),
        c_group("NVN & textures (nvn / tex)", ("engine/gfx/nvn/", "engine/gfx/tex/")),
        c_group("Host & HLE (host)", ("engine/host/",)),
        c_group("Import & pack_worker", ("engine/peanuts/import/", "engine/peanuts/pack_worker/")),
    ]
    return [g for g in groups if g["cells"]]


def resolve_latest_release_tag(repo: Path) -> tuple[str, str, int | None] | None:
    """Return (tag_name, commit_sha, commits_since_or_None) for the highest core-* tag."""
    r = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "for-each-ref",
            "--sort=-v:refname",
            "--format=%(refname:short)",
            "refs/tags/core-*",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if r.returncode != 0:
        return None
    tags = [line.strip() for line in r.stdout.splitlines() if line.strip()]
    if not tags:
        return None
    tag_name = tags[0]
    rev_r = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", f"{tag_name}^{{commit}}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if rev_r.returncode != 0:
        return None
    commit = rev_r.stdout.strip()
    if not commit:
        return None

    anc_r = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", commit, "HEAD"],
        capture_output=True,
    )
    if anc_r.returncode != 0:
        return (tag_name, commit, None)

    cnt_r = subprocess.run(
        ["git", "-C", str(repo), "rev-list", "--first-parent", "--count", f"{commit}..HEAD"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    commits_n = int(cnt_r.stdout.strip()) if cnt_r.returncode == 0 and cnt_r.stdout.strip().isdigit() else 0
    if commits_n == 0:
        head_r = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        head_rev = head_r.stdout.strip() if head_r.returncode == 0 else ""
        if head_rev and head_rev != commit:
            all_cnt_r = subprocess.run(
                ["git", "-C", str(repo), "rev-list", "--count", f"{commit}..HEAD"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if all_cnt_r.returncode == 0 and all_cnt_r.stdout.strip().isdigit():
                commits_n = int(all_cnt_r.stdout.strip())
    return (tag_name, commit, commits_n)


def resolve_window_rev(repo: Path, seconds: int, now_ts: int) -> tuple[str | None, int]:
    """Return (baseline_full_hash_or_None, first_parent_commit_count) for a time window."""
    cutoff = now_ts - seconds
    r = subprocess.run(
        ["git", "-C", str(repo), "rev-list", "--first-parent", "-1", f"--before={cutoff}", "HEAD"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    rev = r.stdout.strip() if r.returncode == 0 else ""
    if not rev:
        return None, 0
    cnt = subprocess.run(
        ["git", "-C", str(repo), "rev-list", "--first-parent", "--count", f"{rev}..HEAD"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    commits_n = int(cnt.stdout.strip()) if cnt.returncode == 0 and cnt.stdout.strip().isdigit() else 0
    return rev, commits_n


def extract_snapshot(repo: Path, rev: str, dest: Path) -> bool:
    """Extract tracked ARCHIVE_PATHS from `rev` into `dest` using streaming `git archive`."""
    ls = subprocess.run(
        ["git", "-C", str(repo), "ls-tree", "--name-only", rev],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if ls.returncode != 0:
        return False
    existing = [p for p in ARCHIVE_PATHS if p in set(ls.stdout.splitlines())]
    if not existing:
        return False
    dest.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        ["git", "-C", str(repo), "archive", "--format=tar", rev, "--", *existing],
        stdout=subprocess.PIPE,
    )
    try:
        assert proc.stdout is not None
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
            try:
                tf.extractall(dest, filter="data")
            except TypeError:
                tf.extractall(dest)
        # tarfile stops at the end marker. Drain any trailing archive padding
        # so Git can finish writing even on a small Windows pipe.
        while proc.stdout.read(65536):
            pass
    finally:
        if proc.stdout is not None:
            proc.stdout.close()
        proc.wait()
    return proc.returncode == 0


def _flatten_groups(groups: list[dict], skip_manual: bool = False) -> tuple[dict[str, str], dict[str, float], float, int]:
    """Return (cell_states, group_scores, total_score, total_cells) for a list of groups."""
    cell_states: dict[str, str] = {}
    group_scores: dict[str, float] = {}
    tot_score = 0.0
    tot_cells = 0
    for g in groups:
        gname = str(g.get("name", ""))
        cells = g.get("cells", [])
        gs, gt, _ = score_cells(cells)
        group_scores[gname] = gs
        tot_score += gs
        tot_cells += gt
        for c in cells:
            if skip_manual and c.get("source") == "manual":
                continue
            cid = str(c.get("id", "?"))
            st = str(c.get("state", "open")).strip().lower()
            cell_states[f"{gname}/{cid}"] = st if st in VALID_CELL_STATES else "open"
    return cell_states, group_scores, tot_score, tot_cells


def eval_snapshot_state(snap_dir: Path, progress_path: Path | None) -> dict:
    """Evaluate Feature Map, File Map, and KPI counts on a snapshot directory."""
    c_total, _, _, ceiling_exceptions, _, c_cats, c_files_map = c_budget(snap_dir)
    moved, gone, _, _, fn_per_file = function_ledger(snap_dir)
    kl_counts, _, kl_per_file = knowledge_ledger(snap_dir)
    has_baseline = (snap_dir / "scripts" / "c_subsystem_baseline.json").is_file()
    has_ceilings = has_baseline and c_total > 0
    probe_ctx = ProbeContext(snap_dir, c_files_map, fn_per_file)
    feat_groups, _, _, _, _ = load_progress(snap_dir, progress_path, ctx=probe_ctx)

    has_layers = (snap_dir / "scripts" / "check_crate_layers.py").is_file()
    if has_layers:
        layers, present, _, _ = crate_coverage(snap_dir)
        file_groups = build_file_map(layers, present, c_files_map, ceiling_exceptions, fn_per_file, kl_per_file)
        file_cells, file_gscores, file_score, file_total = _flatten_groups(file_groups, skip_manual=False)
    else:
        file_cells, file_gscores, file_score, file_total = {}, {}, 0.0, 0

    feat_cells, feat_gscores, feat_score, feat_total = _flatten_groups(feat_groups, skip_manual=True)
    return {
        "feat_cells": feat_cells,
        "feat_gscores": feat_gscores,
        "feat_score": feat_score,
        "feat_total": feat_total,
        "file_cells": file_cells,
        "file_gscores": file_gscores,
        "file_score": file_score,
        "file_total": file_total,
        "has_layers": has_layers,
        "core_rt": (c_cats["gfx"] + c_cats["host"]) if has_ceilings else None,
        "kl_resolved": kl_counts["test"] + kl_counts["corpus"] + kl_counts["quirk"] + kl_counts["obsolete"],
        "fn_accounted": moved + gone,
    }


def _build_map_diff(
    cur_cells: dict[str, str],
    cur_gscores: dict[str, float],
    cur_score: float,
    cur_total: int,
    base_cells: dict[str, str],
    base_gscores: dict[str, float],
    base_score: float,
    base_total: int,
    available: bool = True,
) -> dict:
    """Compute a compact diff dict between baseline and current map states."""
    if not available:
        return {"available": False, "delta_score": 0.0, "delta_pct": 0, "changes": {}, "group_deltas": {}}
    changes: dict[str, dict[str, str]] = {}
    for key, cur_st in cur_cells.items():
        if key not in base_cells:
            continue
        old_st = base_cells[key]
        if old_st != cur_st:
            direction = "up" if STATE_RANK.get(cur_st, 0) > STATE_RANK.get(old_st, 0) else "down"
            changes[key] = {"from": old_st, "to": cur_st, "dir": direction}
    group_deltas: dict[str, float] = {}
    for gname, cur_gs in cur_gscores.items():
        if gname in base_gscores:
            d = round(cur_gs - base_gscores[gname], 1)
            if d != 0:
                group_deltas[gname] = d
    cur_pct = round(100 * cur_score / cur_total) if cur_total else 0
    base_pct = round(100 * base_score / base_total) if base_total else 0
    return {
        "available": True,
        "delta_score": round(cur_score - base_score, 1),
        "delta_pct": cur_pct - base_pct,
        "changes": changes,
        "group_deltas": group_deltas,
    }


def compute_time_windows(
    repo: Path,
    cur_rev: str,
    cur_state: dict,
    progress_path: Path | None,
    now_ts: int | None = None,
) -> dict[str, dict]:
    """Resolve and diff TIME_WINDOWS against HEAD, deduplicating shared baseline commits."""
    if now_ts is None:
        now_ts = int(git(repo, "log", "-1", "--format=%ct").strip())
    resolved: dict[str, tuple[str | None, int]] = {}
    unique_revs: set[str] = set()
    for key, _label, secs in TIME_WINDOWS:
        rev, cnt = resolve_window_rev(repo, secs, now_ts)
        resolved[key] = (rev, cnt)
        if rev and rev != cur_rev:
            unique_revs.add(rev)

    rel_info = resolve_latest_release_tag(repo)
    if rel_info is not None:
        _tag_name, tag_rev, _tag_cnt = rel_info
        if tag_rev and tag_rev != cur_rev:
            unique_revs.add(tag_rev)

    snap_states: dict[str, dict] = {cur_rev: cur_state}
    if unique_revs:
        with tempfile.TemporaryDirectory() as td:
            tmp_root = Path(td)
            for rev in sorted(unique_revs):
                dest = tmp_root / rev[:12]
                if extract_snapshot(repo, rev, dest):
                    snap_states[rev] = eval_snapshot_state(dest, progress_path)

    def _window_entry(label: str, rev: str, cnt: int | None, **extra: object) -> dict:
        base = snap_states[rev]
        feat_diff = _build_map_diff(
            cur_state["feat_cells"],
            cur_state["feat_gscores"],
            cur_state["feat_score"],
            cur_state["feat_total"],
            base["feat_cells"],
            base["feat_gscores"],
            base["feat_score"],
            base["feat_total"],
            available=True,
        )
        file_diff = _build_map_diff(
            cur_state["file_cells"],
            cur_state["file_gscores"],
            cur_state["file_score"],
            cur_state["file_total"],
            base["file_cells"],
            base["file_gscores"],
            base["file_score"],
            base["file_total"],
            available=bool(base["has_layers"]),
        )
        core_rt_delta = (
            cur_state["core_rt"] - base["core_rt"]
            if cur_state["core_rt"] is not None and base["core_rt"] is not None
            else None
        )
        entry: dict = {
            "label": label,
            "available": True,
            "base_rev": rev[:10],
            "commits": cnt,
            "feat": feat_diff,
            "files": file_diff,
            "kpis": {
                "core_rt": core_rt_delta,
                "kl_resolved": cur_state["kl_resolved"] - base["kl_resolved"],
                "fn_accounted": cur_state["fn_accounted"] - base["fn_accounted"],
            },
        }
        entry.update(extra)
        return entry

    windows: dict[str, dict] = {}
    if rel_info is not None:
        tag_name, tag_rev, tag_cnt = rel_info
        if tag_rev in snap_states:
            windows["release"] = _window_entry(
                f"since {tag_name}",
                tag_rev,
                tag_cnt,
                short_label=f"Since {tag_name}",
                tag=tag_name,
            )

    for key, _label, _secs in TIME_WINDOWS:
        rev, cnt = resolved[key]
        if not rev or rev not in snap_states:
            windows[key] = {
                "label": WINDOW_LABELS[key],
                "available": False,
                "base_rev": "",
                "commits": 0,
                "feat": {"available": False, "delta_score": 0.0, "delta_pct": 0, "changes": {}, "group_deltas": {}},
                "files": {"available": False, "delta_score": 0.0, "delta_pct": 0, "changes": {}, "group_deltas": {}},
                "kpis": {"core_rt": None, "kl_resolved": 0, "fn_accounted": 0},
            }
            continue
        windows[key] = _window_entry(WINDOW_LABELS[key], rev, cnt)
    return windows


def render_pmap_groups(
    groups: list[dict],
    e,
    pr_cell_map: dict[str, list[dict]] | None = None,
) -> tuple[str, float, int, int]:
    """Render progress map group HTML and return (html, total_score, total_cells, total_pct)."""
    parts = []
    tot_score = 0.0
    tot_cells = 0
    pr_map = pr_cell_map or {}
    for g in groups:
        gname = str(g.get("name", ""))
        cells = g.get("cells", [])
        gs, gt, gp = score_cells(cells)
        tot_score += gs
        tot_cells += gt
        cell_btns = []
        for c in cells:
            st = str(c.get("state", "open")).strip().lower()
            if st not in ("done", "built", "open"):
                st = "open"
            st_lbl = "done" if st == "done" else ("built, not default" if st == "built" else "open")
            cid = str(c.get("id", "?"))
            cell_key = f"{gname}/{cid}"
            desc = str(c.get("desc", cid))
            source = str(c.get("source", "")).strip()
            evidence = str(c.get("evidence", "")).strip()
            if source == "machine" and evidence:
                desc = f"{desc} · verified: {evidence}"
            elif source == "manual":
                desc = f"{desc} · manual"
            pr_hits = pr_map.get(cell_key, [])
            pr_nums = [str(h["pr"]) for h in pr_hits]
            pr_cls = " has-pr" if pr_nums else ""
            pr_attr = f' data-prs="{e(",".join(pr_nums))}"' if pr_nums else ""
            pr_tip = f" · in open PR #{', #'.join(pr_nums)}" if pr_nums else ""
            tip = f"{cid} [{st_lbl}] — {desc}{pr_tip}"
            cell_btns.append(
                f'<button type="button" class="pmap-cell cell-{st}{pr_cls}" '
                f'data-cell-key="{e(cell_key)}" data-group="{e(gname)}" '
                f'data-label="{e(cid)}" data-state="{e(st_lbl)}" data-desc="{e(desc)}"'
                f'{pr_attr} title="{e(tip)}">{e(cid)}</button>'
            )
        parts.append(
            f'<div class="pmap-group" data-group-name="{e(gname)}">'
            f'<div class="pmap-ghead"><strong>{e(gname)}</strong> '
            f'<span class="muted">{gp}% ({gs:.1f}/{gt})</span> '
            f'<span class="pmap-gdelta" hidden></span></div>'
            f'<div class="pmap-grid">{"".join(cell_btns)}</div></div>'
        )
    tot_pct = round(100 * tot_score / tot_cells) if tot_cells else 0
    return "\n".join(parts), tot_score, tot_cells, tot_pct


def load_done(repo: Path, tracks: dict) -> tuple[str, list[str], str, str | None]:
    """Return (text, items, note, repo_rel_path_or_None) for the Done definition."""
    done_cfg = tracks.get("done", {})
    candidates: list[str] = []
    if done_cfg.get("file"):
        candidates.append(str(done_cfg["file"]).strip())
    candidates.extend(
        [
            "peanuts-docs/development/core/done.md",
            "peanuts-docs/development/core/goals.md",
            "peanuts-docs/development/core/DONE.md",
        ]
    )
    for rel in candidates:
        p = repo / rel
        if p.is_file():
            para: list[str] = []
            items: list[str] = []
            for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
                s = raw.strip()
                if not s or s.startswith("#"):
                    continue
                if s.startswith(("- ", "* ")):
                    items.append(s[2:].strip())
                elif not items:
                    para.append(s)
            text = " ".join(para).strip() or f"See {rel}."
            return text, items, f"Read from {rel} on {BRANCH}.", rel
    text = str(done_cfg.get("text", "")).strip()
    items = [str(x).strip() for x in done_cfg.get("items", []) if str(x).strip()]
    note = str(done_cfg.get("note", "")).strip()
    return text, items, note, None


def bar(pct: int) -> str:
    pct = max(0, min(100, pct))
    return f'<div class="bar"><span style="width:{pct}%"></span></div>'


def render(
    repo: Path,
    tracks: dict,
    out: Path,
    prs_path: Path | None = None,
    progress_path: Path | None = None,
) -> None:
    e = html.escape
    c_total, c_files, plat_total, ceiling_exceptions, platform_only, c_cats, c_files_map = c_budget(repo)
    layers, present, missing, extra = crate_coverage(repo)
    r_loc, r_crates, r_groups = rust_lines(repo, layers)
    moved, gone, open_, fn_files, fn_per_file = function_ledger(repo)
    kl_counts, kl_files, kl_per_file = knowledge_ledger(repo)
    hotspots = c_hotspots(c_files_map, kl_per_file, limit=10)
    debt = guard_debt(repo)
    cert_phys, cert_all = certified_devices(repo)
    feed = commits(repo)
    prs, prs_hash = load_prs(prs_path)
    probe_ctx = ProbeContext(repo, c_files_map, fn_per_file)
    feat_groups, prog_repo_rel, prog_note, feat_machine, feat_manual = load_progress(
        repo, progress_path, ctx=probe_ctx
    )
    file_groups = build_file_map(layers, present, c_files_map, ceiling_exceptions, fn_per_file, kl_per_file)
    pr_map_data = map_prs_to_cells(prs, feat_groups, file_groups)
    feat_html, feat_score, feat_total, feat_pct = render_pmap_groups(feat_groups, e, pr_cell_map=pr_map_data["feat"])
    file_html, file_score, file_total, file_pct = render_pmap_groups(file_groups, e, pr_cell_map=pr_map_data["files"])
    full_rev = git(repo, "rev-parse", "HEAD").strip()
    rev = full_rev[:10]
    if prog_repo_rel or (feat_machine > 0 and feat_manual == 0):
        prog_chip = '<span class="chip">machine</span>'
    elif feat_machine > 0:
        prog_chip = f'<span class="chip">machine · {feat_machine}/{feat_total}</span>'
    else:
        prog_chip = '<span class="chip">manual</span>'
    if feat_machine > 0:
        prov_note = f"{feat_machine} auto-checked @ {rev}" + (f" · {feat_manual} manual" if feat_manual else "")
    else:
        prov_note = prog_note
    prog_subtitle = (
        f"Core v2 {feat_pct}% ({feat_score:.1f}/{feat_total}). One cell is one function or switch."
        + (f" {prov_note}" if prov_note else "")
    )
    file_subtitle = (
        f"C → Rust file map {file_pct}% ({file_score:.1f}/{file_total}). "
        "Blue = retired C or live Rust crate, amber = active migration, dark = untouched C."
    )

    rev_iso, rev_short, rev_full = to_utc_iso(git(repo, "log", "-1", "--format=%cI").strip())
    now_utc = datetime.now(timezone.utc)
    generated_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    generated_short = now_utc.strftime("%Y-%m-%d %H:%M UTC")

    core_rt = c_cats["gfx"] + c_cats["host"]
    named = len(layers)
    present_named = len(set(layers) & present)
    covered = round(100 * present_named / named) if named else 0

    fn_accounted = moved + gone

    kl_resolved = kl_counts["test"] + kl_counts["corpus"] + kl_counts["quirk"] + kl_counts["obsolete"]
    kl_total = kl_resolved + kl_counts["open"]
    kl_pct = round(100 * kl_resolved / kl_total) if kl_total else 0

    feat_cells_cur, feat_gscores_cur, _, _ = _flatten_groups(feat_groups, skip_manual=True)
    file_cells_cur, file_gscores_cur, _, _ = _flatten_groups(file_groups, skip_manual=False)
    cur_state = {
        "feat_cells": feat_cells_cur,
        "feat_gscores": feat_gscores_cur,
        "feat_score": feat_score,
        "feat_total": feat_total,
        "file_cells": file_cells_cur,
        "file_gscores": file_gscores_cur,
        "file_score": file_score,
        "file_total": file_total,
        "has_layers": True,
        "core_rt": core_rt,
        "kl_resolved": kl_resolved,
        "fn_accounted": fn_accounted,
    }
    time_windows = compute_time_windows(repo, full_rev, cur_state, progress_path)
    windows_json = json.dumps({"cur_rev": rev, "windows": time_windows}, separators=(",", ":")).replace("</", "<\\/")

    track_list = tracks.get("track", [])
    track_rows_html = []
    for t in track_list:
        tid = str(t.get("id", "?"))
        domain = str(t.get("domain", "open")).strip().lower()
        domain_chip = '<span class="chip warn-chip">open-domain</span>' if domain == "open" else '<span class="chip">closed-domain</span>'
        status = str(t.get("status", "in progress")).strip().lower()

        guard_txt = track_machine_summary(tid, c_cats, c_files_map, kl_counts["open"], missing, debt, cert_phys)
        guard_html = f'<p class="track-guard"><code>machine</code> {e(guard_txt)}</p>' if guard_txt else ""

        gap_items = [str(x) for x in t.get("gaps", [])]
        unk_items = [str(x) for x in t.get("unknowns", [])]
        ver_items = [str(x) for x in (t.get("verified") or t.get("done") or [])]
        def_items = [str(x) for x in t.get("deferred", [])]

        gaps_html = ""
        if gap_items:
            gaps_lis = "".join(f"<li>{e(g)}</li>" for g in gap_items)
            gaps_html = f'<p class="sub-label">Known gaps</p><ul class="gap-list">{gaps_lis}</ul>'

        unk_html = ""
        if unk_items:
            unk_lis = "".join(f"<li>{e(u)}</li>" for u in unk_items)
            unk_html = f'<p class="sub-label unk-label">Unverified / unknowns</p><ul class="unk-list">{unk_lis}</ul>'

        details_parts = []
        if ver_items:
            ver_lis = "".join(f"<li>{e(v)}</li>" for v in ver_items)
            details_parts.append(f'<p class="muted"><strong>Verified:</strong></p><ul>{ver_lis}</ul>')
        if def_items:
            def_lis = "".join(f"<li>{e(d)}</li>" for d in def_items)
            details_parts.append(f'<p class="muted"><strong>Deferred:</strong></p><ul>{def_lis}</ul>')

        details_html = ""
        if details_parts:
            summary_txt = f"{len(ver_items)} verified" + (f" · {len(def_items)} deferred" if def_items else "")
            details_html = f"<details><summary>{e(summary_txt)}</summary>{''.join(details_parts)}</details>"

        note_fallback = ""
        if not (gap_items or unk_items or ver_items or def_items) and t.get("note"):
            note_fallback = f'<p class="muted">{e(str(t.get("note", "")))}</p>'

        track_rows_html.append(
            f'<div class="track" id="sec-track-{e(tid)}"><div class="trackhead"><strong>{e(tid)} · '
            f'{e(str(t.get("title", "")))}</strong><span class="chip">{e(status)}</span>'
            f'{domain_chip}<span class="muted">updated {e(str(t.get("updated", "?")))}</span></div>'
            f'<div class="track-body">{guard_html}{gaps_html}{unk_html}{details_html}{note_fallback}</div></div>'
        )

    done_text, done_items, done_note, done_file = load_done(repo, tracks)
    placeholder = done_text.upper().startswith("PLACEHOLDER")

    cert_short_names = ", ".join(m for _, m, _ in cert_phys) or "none"
    exc_sub = (
        f"temp Rust bridges · +{len(platform_only)} x86_64 guards"
        if platform_only
        else "temp Rust bridges above C ceiling"
    )
    tiles = [
        (
            f"{core_rt:,}",
            "↓ toward 0",
            "",
            "Core C runtime",
            "engine/gfx + host lines to retire",
            "sec-core-c",
            "Remaining C lines in engine/gfx and engine/host (excluding tests, SPV headers, and C++ companion) targeted for Rust migration.",
        ),
        (
            f"{kl_resolved:,} / {kl_total:,}",
            f"↑ {kl_pct}%",
            "up",
            "Driver fixes triaged",
            f"{kl_counts['open']:,} historical notes still open",
            "sec-knowledge",
            "Historical driver workarounds and PEANUTS notes in engine/gfx that must be accounted for before their C files can be deleted.",
        ),
        (
            f"{fn_accounted}",
            f"↑ · {open_} open",
            "up" if open_ == 0 else "",
            "Removed C logged",
            f"{moved} moved to Rust · {gone} dead",
            "sec-functions",
            "Removed C functions and driver/switch branches logged in the function ledger. CI requires 0 unaccounted (open) removals.",
        ),
        (
            f"{len(debt['known_failures'])}",
            "↓ toward 0",
            "",
            "Failing legacy tests",
            "shrink-only debt in known_failures.tsv",
            "sec-debt",
            "Old Python/host tool tests failing after core-v2 refactors. CI treats this list as shrink-only until every test is updated.",
        ),
        (
            f"{len(ceiling_exceptions)}",
            "↓ toward 0",
            "",
            "C growth exceptions",
            exc_sub,
            "sec-functions",
            "C files temporarily granted extra lines above the line ratchet for Rust FFI bridges or shadow hooks (plus desktop x86_64 #ifdef guards).",
        ),
        (
            f"{len(cert_phys)}",
            "↑ more GPUs",
            "up",
            "Certified devices",
            f"{len(cert_all)} profiles ({cert_short_names})",
            "sec-track-F",
            "Physical devices registered in tests/testlab/certified.tsv with passing native + simulated-Mali conformance baselines.",
        ),
    ]
    tile_html = "\n".join(
        f'<a class="tile" href="#{e(anchor)}" title="{e(tip)}">'
        f'<div class="tile-top"><div class="big">{e(v)}</div>'
        f'<span class="goal {e(g_cls)}">{e(g_txt)}</span></div>'
        f'<div class="tile-label">{e(lbl)}</div>'
        f'<div class="tile-sub">{e(sub)}</div></a>'
        for v, g_txt, g_cls, lbl, sub, anchor, tip in tiles
    )

    hotspot_html = "\n".join(
        f"<li><code>{e(p)}</code> — {c:,} lines"
        + (f" · {ko} open / {kt} ledger notes" if kt else "")
        + "</li>"
        for p, c, ko, kt in hotspots
    ) or "<li>none</li>"

    exc_items = []
    for p, c, x, pl, px in ceiling_exceptions:
        extra_plat = f" (+{pl} platform lines: {px})" if pl and px else (f" (+{pl} platform lines)" if pl else "")
        exc_items.append(f"<li><code>{e(p)}</code> — {c:,} lines. {e(x)}{e(extra_plat)}</li>")
    for p, c, pl, px in platform_only:
        reason = px or f"{pl} platform lines"
        exc_items.append(f"<li><code>{e(p)}</code> — {c:,} lines (+{pl} platform lines). {e(reason)}</li>")
    exc_html = "\n".join(exc_items) or "<li>none recorded</li>"

    debt_items = []
    for hp, hr in debt["hotpath_env"]:
        debt_items.append(f"<li><code>hotpath_env</code> <code>{e(hp)}</code> — {e(hr)}</li>")
    if debt["fmt_pending"]:
        crates_str = ", ".join(e(c) for c in debt["fmt_pending"])
        debt_items.append(f"<li><code>rustfmt pending ({len(debt['fmt_pending'])})</code> — {crates_str}</li>")
    for mod, area, kind, why in debt["known_failures"]:
        debt_items.append(f"<li><code>known_failure</code> <code>{e(mod)}</code> ({e(area)}, {e(kind)}) — {e(why)}</li>")
    debt_html = "\n".join(debt_items) or "<li>none recorded</li>"

    pr_section_html = ""
    if prs is not None:
        if prs:
            pr_items = []
            for p in prs:
                num = p["number"]
                badges = []
                if p["draft"]:
                    badges.append('<span class="chip">draft</span>')
                if p["base"] and p["base"] != BRANCH_NAME:
                    badges.append(f'<span class="chip">base: {e(p["base"])}</span>')
                pfiles = p.get("files") or []
                f_count = int(p.get("file_count", len(pfiles)))
                f_trunc = bool(p.get("files_truncated", False))
                p_add = int(p.get("additions", 0))
                p_del = int(p.get("deletions", 0))
                if f_count > 0:
                    plus_s = "+" if f_trunc else ""
                    f_lbl = f"{f_count}{plus_s} file" + ("" if f_count == 1 and not f_trunc else "s")
                    badges.append(
                        f'<span class="chip pr-stat">{e(f_lbl)} · '
                        f'<span class="stat-add">+{p_add}</span>/<span class="stat-del">-{p_del}</span></span>'
                    )
                badge_html = " ".join(badges)
                pr_url = p["html_url"] or f"https://github.com/{REPO_SLUG}/pull/{num}"

                pr_entry = pr_map_data["prs"].get(str(num))
                map_row_html = ""
                if pr_entry:
                    touched_file_keys = pr_entry["file_cells"]
                    touched_feat_keys = pr_entry["feat_cells"]
                    if touched_file_keys or touched_feat_keys:
                        chip_labels = [k.split("/", 1)[1] for k in touched_file_keys]
                        if not chip_labels:
                            chip_labels = [k.split("/", 1)[1] for k in touched_feat_keys]
                        shown = chip_labels[:6]
                        more = len(chip_labels) - len(shown)
                        target_chips = "".join(f'<span class="pr-target-chip"><code>{e(lbl)}</code></span>' for lbl in shown)
                        if more > 0:
                            target_chips += f'<span class="muted pr-more">+{more} more</span>'
                        map_row_html = (
                            f'<div class="pr-map-row">'
                            f'<button type="button" class="live-btn mark-btn pr-focus-btn" data-focus-pr="{num}">Show on map</button>'
                            f'{target_chips}'
                            f'</div>'
                        )

                files_html = ""
                if pfiles:
                    grouped_files = _group_pr_files(pfiles)
                    grp_parts = []
                    for glabel, glist in grouped_files:
                        lis = []
                        for f in glist:
                            st = str(f.get("status", "modified")).lower()
                            st_ch = {"added": "A", "removed": "D", "renamed": "R", "modified": "M"}.get(st, "M")
                            lis.append(
                                f'<li><span class="pr-fst pr-fst-{e(st_ch)}" title="{e(st)}">{e(st_ch)}</span> '
                                f'<code>{e(f["path"])}</code> '
                                f'<span class="muted pr-fstat"><span class="stat-add">+{int(f["additions"])}</span>/'
                                f'<span class="stat-del">-{int(f["deletions"])}</span></span></li>'
                            )
                        grp_parts.append(
                            f'<div class="pr-fgroup"><div class="pr-fghead">{e(glabel)} '
                            f'<span class="muted">({len(glist)})</span></div>'
                            f'<ul class="pr-file-list">{"".join(lis)}</ul></div>'
                        )
                    trunc_note = (
                        '<p class="muted pr-trunc">Showing first 300 files (GitHub API cap).</p>'
                        if f_trunc
                        else ""
                    )
                    sum_lbl = f"Affected files ({f_count}{'+' if f_trunc else ''})"
                    files_html = (
                        f'<details class="pr-files"><summary>{e(sum_lbl)}</summary>'
                        f'{"".join(grp_parts)}{trunc_note}</details>'
                    )

                pr_items.append(
                    f'<li class="feed-item" data-pr="{num}" data-pr-updated="{e(p["updated_iso"])}">'
                    f'<div class="feed-meta">'
                    f'<a href="{e(pr_url)}"><code>#{num}</code></a>'
                    f'<span>{e(p["author"])}</span>'
                    f'{badge_html}'
                    f'<time class="ts" data-prefix="updated " datetime="{e(p["updated_iso"])}" '
                    f'title="Opened {e(p["created_full"])} · Updated {e(p["updated_full"])}">'
                    f'updated {e(p["updated_short"])}</time>'
                    f'</div><div class="feed-title">{e(p["title"])}</div>'
                    f'{map_row_html}{files_html}</li>'
                )
            pr_body = f'<ul class="feed">{chr(10).join(pr_items)}</ul>'
        else:
            pr_body = f'<p class="muted">No open PRs on {e(REPO_SLUG)}.</p>'
        pr_section_html = f'<section><h2>Open PRs <span class="chip">machine</span></h2>{pr_body}</section>'

    commit_items = []
    for fh, sh, c_iso_raw, subj in feed:
        c_iso, c_short, c_full = to_utc_iso(c_iso_raw)
        commit_items.append(
            f'<li class="feed-item" data-commit="{e(fh)}"><div class="feed-meta">'
            f'<a href="https://github.com/{REPO_SLUG}/commit/{e(fh)}"><code>{e(sh[:7])}</code></a>'
            f'<time class="ts" datetime="{e(c_iso)}" title="{e(c_full)}">{e(c_short)}</time>'
            f'</div><div class="feed-title">{e(subj)}</div></li>'
        )
    commit_html = "\n".join(commit_items) or '<li class="feed-item"><div class="muted">no commits found</div></li>'

    highlight_items = []
    for h in tracks.get("highlight", []):
        upd = str(h.get("updated", "")).strip()
        prefix = f'<span class="muted">({e(upd)})</span> ' if upd else ""
        highlight_items.append(f"<li>{prefix}{e(str(h.get('text', '')))}</li>")
    highlight_html = "\n".join(highlight_items)

    open_html = "\n".join(f"<li>{e(str(o.get('text', '')))}</li>" for o in tracks.get("open_work", []))

    done_chip = '<span class="chip">machine</span>' if done_file else '<span class="chip">maintainer</span>'
    done_list_html = ""
    if done_items:
        done_list_html = '<ul class="done-list">' + "".join(f"<li>{e(x)}</li>" for x in done_items) + "</ul>"
    note_html = ""
    if done_file:
        note_html = (
            f'<p class="muted">Read from <a href="https://github.com/{REPO_SLUG}/blob/{BRANCH_NAME}/{e(done_file)}">'
            f"<code>{e(done_file)}</code></a> on {e(BRANCH)}.</p>"
        )
    elif done_note:
        note_html = f'<p class="muted">{e(done_note)}</p>'
    elif placeholder:
        note_html = '<p class="muted">Placeholder: the maintainer has not set the wording yet.</p>'

    done_cls = "done-details warn" if placeholder else "done-details"
    done_block = (
        f'<details class="{done_cls}"><summary>Done definition (core-v2 release) {done_chip}</summary>'
        f'<div class="done-body"><p>{e(done_text)}</p>{done_list_html}{note_html}</div></details>'
    )

    missing_txt = ", ".join(e(m) for m in missing) or "none"
    extra_txt = f" Unlisted in LAYERS: {', '.join(e(x) for x in extra)}." if extra else ""
    fn_chip = '<span class="chip warn-chip">action needed</span>' if open_ > 0 else '<span class="chip">0 open</span>'

    win_btns = ['<button type="button" class="pmap-win active" data-win="total" aria-pressed="true">Total</button>']
    rel_win = time_windows.get("release")
    if rel_win and rel_win.get("available"):
        rel_lbl = str(rel_win.get("short_label") or f"Since {rel_win.get('tag', 'release')}")
        rel_tip = f"Changes landed on {BRANCH_NAME} since tag {rel_win.get('tag', '')} (not yet in that APK build)"
        win_btns.append(
            f'<button type="button" class="pmap-win" data-win="release" aria-pressed="false" '
            f'title="{e(rel_tip)}">{e(rel_lbl)}</button>'
        )
    for wkey, wlabel, _ in TIME_WINDOWS:
        avail = bool(time_windows.get(wkey, {}).get("available"))
        if avail:
            win_btns.append(
                f'<button type="button" class="pmap-win" data-win="{e(wkey)}" aria-pressed="false">{e(wlabel)}</button>'
            )
        else:
            win_btns.append(
                f'<button type="button" class="pmap-win" data-win="{e(wkey)}" aria-pressed="false" '
                f'disabled title="Not enough git history">{e(wlabel)}</button>'
            )

    prs_map_json = json.dumps(pr_map_data, separators=(",", ":")).replace("</", "<\\/")
    core_pr_count = len(pr_map_data["core_prs"])
    pr_touch_count = len(pr_map_data["feat"]) + len(pr_map_data["files"])
    if core_pr_count > 0:
        if pr_touch_count > 0:
            win_btns.append(
                f'<button type="button" class="pmap-win pmap-win-pr" data-win="prs" aria-pressed="false" '
                f'title="Highlight cells touched by open PRs targeting {e(BRANCH_NAME)}">'
                f'In PRs ({core_pr_count})</button>'
            )
        else:
            win_btns.append(
                f'<button type="button" class="pmap-win pmap-win-pr" data-win="prs" aria-pressed="false" '
                f'disabled title="Open PRs do not touch any mapped cells">'
                f'In PRs (0)</button>'
            )

    pmap_section_html = (
        f'<section class="pmap" id="sec-pmap">'
        f'<div class="pmap-head"><h2>Progress</h2>'
        f'<div class="pmap-controls">'
        f'<div class="pmap-tabs" role="tablist" aria-label="Progress map view">'
        f'<button type="button" class="pmap-tab active" role="tab" aria-selected="true" data-tab="feat">'
        f'Feature map {prog_chip}</button>'
        f'<button type="button" class="pmap-tab" role="tab" aria-selected="false" data-tab="files">'
        f'C → Rust files <span class="chip">machine</span></button>'
        f'</div>'
        f'<div class="pmap-window-bar" role="group" aria-label="Progress time window">'
        f'{"".join(win_btns)}'
        f'</div></div></div>'
        f'<div class="pmap-wsummary" id="pmap-wsummary" hidden></div>'
        f'<div class="pmap-panel" data-panel="feat">'
        f'<p class="muted pmap-sub">{e(prog_subtitle)}</p>'
        f'{feat_html or "<p class=muted>No progress groups configured.</p>"}'
        f'</div>'
        f'<div class="pmap-panel" data-panel="files" hidden>'
        f'<p class="muted pmap-sub">{e(file_subtitle)}</p>'
        f'{file_html}'
        f'</div>'
        f'<div class="pmap-legend">'
        f'<span><i class="sw cell-done"></i> done</span>'
        f'<span><i class="sw cell-built"></i> built, not default</span>'
        f'<span><i class="sw cell-open"></i> open</span>'
        f'<span><i class="sw sw-up"></i> advanced in window</span>'
        f'<span><i class="sw sw-pr"></i> in open PR</span>'
        f'</div>'
        f'<div class="pmap-inspect muted" id="pmap-inspect">Tap or hover any cell for details.</div>'
        f'<script id="pmap-windows-data" type="application/json">{windows_json}</script>'
        f'<script id="pmap-prs-data" type="application/json">{prs_map_json}</script>'
        f'</section>'
    )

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
        --border: #d8dce2; --accent: #3b6fd4; --pr-accent: #7c3aed; --warn: #a35a00; --ok: #1f8b4c; --bad: #c9372c;
        --cell-done-bg: #2f6ee5; --cell-done-fg: #ffffff;
        --cell-built-bg: #f6e3b8; --cell-built-border: #d49b2a; --cell-built-fg: #5c3d00;
        --cell-open-bg: #eceff3; --cell-open-fg: #5c636e; }}
@media (prefers-color-scheme: dark) {{ :root {{ --fg: #e6e8ea; --muted: #9aa1ab; --bg: #14161a;
        --surface: #1d2025; --border: #33383f; --accent: #6f9bee; --pr-accent: #a78bfa; --warn: #e0a458; --ok: #4cc37d; --bad: #f06c64;
        --cell-done-bg: #5b9bff; --cell-done-fg: #0b1628;
        --cell-built-bg: #3d2e14; --cell-built-border: #a67624; --cell-built-fg: #f0c26b;
        --cell-open-bg: #1e2228; --cell-open-fg: #8b93a0; }} }}
* {{ box-sizing: border-box; }}
body {{ margin: 0 auto; padding: 20px 16px 40px; max-width: 900px; background: var(--bg); color: var(--fg);
       font: 15px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }}
h1 {{ font-size: 22px; margin: 0 0 4px; }}
h2 {{ font-size: 16px; margin: 22px 0 6px; }}
a {{ color: var(--accent); text-decoration: none; }}
a:hover {{ text-decoration: underline; }}
code {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 13px; }}
.muted {{ color: var(--muted); }}
.stamp {{ margin: 0 0 14px; color: var(--muted); font-size: 13px; line-height: 1.6; }}
.live-btn {{ display: inline-flex; align-items: center; gap: 5px; font: inherit; font-size: 12px; color: var(--fg);
             background: var(--surface); border: 1px solid var(--border); border-radius: 999px;
             padding: 1px 9px; cursor: pointer; vertical-align: baseline; }}
.live-btn::before {{ content: ""; width: 7px; height: 7px; border-radius: 50%; background: var(--muted); }}
.live-btn[aria-pressed="true"]::before {{ background: var(--ok); }}
.mark-btn::before {{ display: none; }}
.since-bar {{ display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
              margin: 0 0 12px; padding: 8px 12px;
              border: 1px solid color-mix(in srgb, var(--accent) 45%, var(--border));
              border-left: 4px solid var(--accent); border-radius: 6px; background: var(--surface); font-size: 13px; }}
.since-bar[hidden] {{ display: none; }}
#since-text {{ display: inline-flex; align-items: center; gap: 6px; flex-wrap: wrap; }}
.delta {{ display: inline-block; font-size: 12px; font-weight: 550; font-variant-numeric: tabular-nums;
          padding: 1px 8px; border-radius: 999px; border: 1px solid var(--border); }}
.delta-good {{ color: var(--ok); border-color: color-mix(in srgb, var(--ok) 45%, var(--border));
               background: color-mix(in srgb, var(--ok) 14%, transparent); }}
.delta-bad {{ color: var(--bad); border-color: color-mix(in srgb, var(--bad) 45%, var(--border));
              background: color-mix(in srgb, var(--bad) 14%, transparent); }}
section {{ margin: 14px 0; }}
.done-details {{ margin: 20px 0 0; border: 1px solid var(--border); border-radius: 6px;
                padding: 8px 12px; background: var(--surface); font-size: 13px; }}
.done-details.warn {{ border-left: 4px solid var(--warn); }}
.done-details summary {{ font-weight: 600; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }}
.done-body {{ margin-top: 8px; }}
.done-body p {{ margin: 4px 0 0; }}
.done-list {{ margin: 6px 0 4px; padding-left: 18px; font-size: 13px; }}
.done-list li {{ margin: 3px 0; }}
.pmap {{ margin: 14px 0 18px; padding: 12px 14px; border: 1px solid var(--border);
         border-radius: 8px; background: var(--surface); }}
.pmap-head {{ display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; }}
.pmap-head h2 {{ margin: 0; font-size: 18px; }}
.pmap-controls {{ display: flex; align-items: center; gap: 8px 12px; flex-wrap: wrap; }}
.pmap-tabs {{ display: flex; gap: 6px; flex-wrap: wrap; }}
.pmap-tab {{ display: inline-flex; align-items: center; gap: 6px; font: inherit; font-size: 12px; color: var(--muted);
             background: transparent; border: 1px solid var(--border); border-radius: 999px;
             padding: 3px 10px; cursor: pointer; }}
.pmap-tab.active {{ color: var(--fg); background: var(--bg); border-color: var(--accent); font-weight: 600; }}
.pmap-window-bar {{ display: inline-flex; gap: 4px; flex-wrap: wrap; padding: 2px; border: 1px solid var(--border);
                    border-radius: 999px; background: var(--bg); }}
.pmap-win {{ font: inherit; font-size: 11px; color: var(--muted); background: transparent; border: none;
             border-radius: 999px; padding: 2px 9px; cursor: pointer; }}
.pmap-win.active {{ color: var(--fg); background: var(--surface); box-shadow: inset 0 0 0 1px var(--accent); font-weight: 600; }}
.pmap-win:disabled {{ opacity: 0.4; cursor: not-allowed; }}
.pmap-wsummary {{ display: flex; align-items: center; gap: 6px; flex-wrap: wrap; margin: 8px 0 4px;
                  padding: 6px 10px; border-radius: 6px; background: var(--bg);
                  border: 1px solid color-mix(in srgb, var(--accent) 35%, var(--border)); font-size: 12px; }}
.pmap-wsummary[hidden] {{ display: none; }}
.pmap-sub {{ margin: 8px 0 10px; font-size: 13px; }}
.pmap-group {{ margin: 10px 0; }}
.pmap-ghead {{ display: flex; gap: 8px; align-items: baseline; font-size: 13px; margin-bottom: 4px; }}
.pmap-gdelta {{ font-size: 11px; font-weight: 600; font-variant-numeric: tabular-nums; padding: 0 6px;
                border-radius: 999px; border: 1px solid color-mix(in srgb, var(--ok) 45%, var(--border));
                color: var(--ok); background: color-mix(in srgb, var(--ok) 12%, transparent); }}
.pmap-gdelta.neg {{ color: var(--bad); border-color: color-mix(in srgb, var(--bad) 45%, var(--border));
                    background: color-mix(in srgb, var(--bad) 12%, transparent); }}
.pmap-gdelta.pr {{ color: var(--pr-accent); border-color: color-mix(in srgb, var(--pr-accent) 45%, var(--border));
                   background: color-mix(in srgb, var(--pr-accent) 12%, transparent); }}
.pmap-grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(76px, 1fr)); gap: 4px; }}
.pmap-cell {{ position: relative; padding: 4px 6px; font: 11px/1.25 ui-monospace, SFMono-Regular, Menlo, monospace; text-align: left;
              border-radius: 3px; border: 1px solid var(--border); overflow: hidden; text-overflow: ellipsis;
              white-space: nowrap; cursor: pointer; transition: opacity 0.15s, box-shadow 0.15s; }}
.pmap-cell.has-pr::after {{ content: ""; position: absolute; top: 2px; right: 2px; width: 5px; height: 5px;
                            border-radius: 50%; background: var(--pr-accent); box-shadow: 0 0 0 1px var(--bg); }}
.pmap-cell.selected {{ outline: 2px solid var(--accent); outline-offset: 1px; }}
.pmap-diff-mode .pmap-cell.cell-dim {{ opacity: 0.28; filter: saturate(0.35); }}
.pmap-diff-mode .pmap-cell.cell-up {{ opacity: 1; box-shadow: 0 0 0 2px var(--ok); font-weight: 650; }}
.pmap-diff-mode .pmap-cell.cell-down {{ opacity: 1; box-shadow: 0 0 0 2px var(--bad); font-weight: 650; }}
.pmap-diff-mode .pmap-cell.cell-pr {{ opacity: 1; box-shadow: 0 0 0 2px var(--pr-accent); font-weight: 650; }}
.cell-done {{ background: var(--cell-done-bg); color: var(--cell-done-fg); border-color: transparent; }}
.cell-built {{ background: var(--cell-built-bg); color: var(--cell-built-fg); border-color: var(--cell-built-border); }}
.cell-open {{ background: var(--cell-open-bg); color: var(--cell-open-fg); border-color: var(--border); }}
.pmap-legend {{ display: flex; gap: 14px; flex-wrap: wrap; margin-top: 10px; font-size: 12px; color: var(--muted); }}
.pmap-legend .sw {{ display: inline-block; width: 10px; height: 10px; border-radius: 2px; vertical-align: -1px;
                    margin-right: 4px; border: 1px solid var(--border); }}
.pmap-legend .sw.cell-built {{ border-color: var(--cell-built-border); }}
.pmap-legend .sw.cell-done {{ border-color: transparent; }}
.pmap-legend .sw.sw-up {{ background: transparent; border-color: var(--ok); box-shadow: 0 0 0 1px var(--ok); }}
.pmap-legend .sw.sw-pr {{ background: transparent; border-color: var(--pr-accent); box-shadow: 0 0 0 1px var(--pr-accent); }}
.pmap-win-pr.active {{ box-shadow: inset 0 0 0 1px var(--pr-accent); color: var(--pr-accent); }}
.pr-chip-btn {{ font: inherit; font-size: 11px; color: var(--fg); background: var(--surface);
                border: 1px solid var(--border); border-radius: 999px; padding: 1px 8px; cursor: pointer; }}
.pr-chip-btn.active {{ border-color: var(--pr-accent); color: var(--pr-accent); font-weight: 600;
                       background: color-mix(in srgb, var(--pr-accent) 12%, transparent); }}
.pr-stat {{ font-variant-numeric: tabular-nums; }}
.stat-add {{ color: var(--ok); }}
.stat-del {{ color: var(--bad); }}
.pr-map-row {{ display: flex; align-items: center; gap: 6px; flex-wrap: wrap; margin-top: 6px; font-size: 12px; }}
.pr-focus-btn {{ border-color: color-mix(in srgb, var(--pr-accent) 55%, var(--border)); color: var(--pr-accent); }}
.pr-target-chip {{ background: var(--surface); border: 1px solid var(--border); border-radius: 4px; padding: 0 5px; line-height: 1.5; }}
.pr-target-chip code {{ font-size: 11px; }}
.pr-more {{ font-size: 11px; }}
.pr-files {{ margin-top: 6px; font-size: 12px; }}
.pr-files > summary {{ color: var(--muted); }}
.pr-fgroup {{ margin: 6px 0 4px; }}
.pr-fghead {{ font-size: 11px; font-weight: 600; color: var(--fg); margin-bottom: 2px; }}
.pr-file-list {{ list-style: none; padding: 0; margin: 0 0 4px 6px; }}
.pr-file-list li {{ display: flex; align-items: baseline; gap: 6px; margin: 2px 0; overflow-wrap: anywhere; }}
.pr-file-list code {{ font-size: 11px; }}
.pr-fst {{ display: inline-block; width: 14px; text-align: center; font: 700 10px/1.4 ui-monospace, SFMono-Regular, Menlo, monospace;
           border-radius: 3px; flex-shrink: 0; }}
.pr-fst-A {{ color: var(--ok); background: color-mix(in srgb, var(--ok) 15%, transparent); }}
.pr-fst-D {{ color: var(--bad); background: color-mix(in srgb, var(--bad) 15%, transparent); }}
.pr-fst-M {{ color: var(--warn); background: color-mix(in srgb, var(--warn) 15%, transparent); }}
.pr-fst-R {{ color: var(--accent); background: color-mix(in srgb, var(--accent) 15%, transparent); }}
.pr-fstat {{ font-size: 11px; white-space: nowrap; font-variant-numeric: tabular-nums; margin-left: auto; }}
.pr-trunc {{ font-size: 11px; margin: 4px 0 0; }}
.pmap-inspect {{ margin-top: 8px; padding: 6px 8px; border-radius: 4px; background: var(--bg);
                 border: 1px solid var(--border); font-size: 12px; min-height: 28px; }}
.fold-section {{ margin: 16px 0; border: 1px solid var(--border); border-radius: 6px;
                 padding: 8px 12px; background: var(--surface); }}
.fold-section > summary {{ font-weight: 600; font-size: 14px; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }}
.fold-body {{ margin-top: 10px; }}
.fold-body h3 {{ font-size: 14px; margin: 14px 0 4px; }}
.tiles {{ display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; }}
.tile {{ display: block; color: inherit; text-decoration: none; border: 1px solid var(--border);
         border-radius: 6px; padding: 10px 12px; background: var(--surface); transition: border-color 0.15s; }}
.tile:hover {{ border-color: var(--accent); text-decoration: none; }}
.tile-top {{ display: flex; justify-content: space-between; align-items: baseline; gap: 6px; flex-wrap: wrap; }}
.goal {{ font-size: 11px; color: var(--muted); border: 1px solid var(--border); border-radius: 999px;
         padding: 0 7px; white-space: nowrap; }}
.goal.up {{ color: var(--ok); border-color: color-mix(in srgb, var(--ok) 40%, var(--border)); }}
.tile-label {{ font-size: 13px; font-weight: 600; margin-top: 4px; }}
.tile-sub {{ font-size: 12px; color: var(--muted); margin-top: 2px; line-height: 1.35; }}
.big {{ font-size: 22px; font-weight: 650; font-variant-numeric: tabular-nums; }}
.track {{ margin: 16px 0; }}
.trackhead {{ display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin-bottom: 4px; }}
.track-body {{ margin: 4px 0 0 6px; padding-left: 12px; border-left: 2px solid var(--border); }}
.chip {{ border: 1px solid var(--border); border-radius: 999px; padding: 1px 9px; font-size: 12px; white-space: nowrap; }}
.warn-chip {{ border-color: var(--warn); color: var(--warn); }}
.bar {{ height: 10px; background: var(--border); border-radius: 6px; overflow: hidden; }}
.bar > span {{ display: block; height: 100%; background: var(--accent); }}
.track p, .trackhead .muted, .track details {{ font-size: 13px; }}
.gap-list {{ margin: 4px 0 4px; padding-left: 18px; font-size: 13px; }}
.gap-list li {{ margin: 2px 0; }}
.unk-list {{ margin: 4px 0 4px; padding-left: 18px; font-size: 13px; color: var(--muted); }}
.unk-list li {{ margin: 2px 0; }}
.track-guard {{ margin: 3px 0 4px; font-size: 12px; color: var(--muted); }}
.sub-label {{ margin: 6px 0 2px; font-size: 12px; font-weight: 600; color: var(--fg); }}
.unk-label {{ color: var(--warn); }}
ul {{ margin: 6px 0; padding-left: 20px; }}
li {{ margin: 4px 0; }}
ul.feed {{ list-style: none; padding: 0; margin: 6px 0; }}
.feed-item {{ margin: 0; padding: 8px 0; border-bottom: 1px solid var(--border); }}
.feed-item:last-child {{ border-bottom: none; }}
.feed-item.is-new {{ border-left: 2px solid var(--accent); padding-left: 10px; }}
.feed-meta {{ display: flex; align-items: baseline; gap: 6px 8px; flex-wrap: wrap; font-size: 12px; color: var(--muted); }}
.feed-title {{ font-size: 14px; line-height: 1.4; margin-top: 2px; overflow-wrap: anywhere; }}
details {{ margin: 6px 0; }}
summary {{ cursor: pointer; }}
footer {{ margin-top: 26px; padding-top: 10px; border-top: 1px solid var(--border); font-size: 13px; color: var(--muted); }}
@media (max-width: 600px) {{
  body {{ padding: 14px 12px 32px; }}
  h1 {{ font-size: 20px; }}
  .tiles {{ grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }}
  .tile {{ padding: 8px 10px; }}
  .big {{ font-size: 20px; }}
  .track-body {{ margin-left: 3px; padding-left: 10px; }}
  .pmap {{ padding: 10px; }}
  .pmap-grid {{ grid-template-columns: repeat(auto-fill, minmax(64px, 1fr)); }}
}}
</style>
</head>
<body data-rev="{e(full_rev)}" data-generated="{e(generated_iso)}" data-prs-hash="{e(prs_hash)}" data-core-rt="{core_rt}" data-kl-resolved="{kl_resolved}" data-known-failures="{len(debt['known_failures'])}" data-exceptions="{len(ceiling_exceptions)}" data-certified="{len(cert_phys)}" data-progress-score="{feat_score:.1f}">
<header>
<h1>core-v2 migration tracker</h1>
<p class="stamp"><a href="https://github.com/{REPO_SLUG}/tree/{BRANCH_NAME}">{e(BRANCH)}</a> @
<a href="https://github.com/{REPO_SLUG}/commit/{e(full_rev)}"><code>{e(rev)}</code></a>
(<time class="ts" datetime="{e(rev_iso)}" title="{e(rev_full)}">{e(rev_short)}</time>) ·
generated {e(generated_short)} · <span title="Polls every minute; publishes after 5 min quiet (15 min max wait)">checks every 1 min (5 min debounce)</span> ·
<button type="button" class="live-btn" id="live-toggle" aria-pressed="true" title="Poll meta.json every 60s while tab is visible">live: on</button></p>
</header>
<div class="since-bar" id="since-bar" hidden><span id="since-text"></span><button type="button" class="live-btn mark-btn" id="mark-read">Mark read</button></div>
{pmap_section_html}
<section class="tiles">
{tile_html}
</section>
{pr_section_html}
<section>
<h2>Recent commits <span class="chip">machine</span></h2>
<p class="muted">Last {len(feed)} commits on {e(BRANCH)}:</p>
<ul class="feed">{commit_html}</ul>
</section>
<details class="fold-section" id="tracks-details">
<summary>Tracks A–F, highlights &amp; open work <span class="chip">manual</span></summary>
<div class="fold-body">
{chr(10).join(track_rows_html) or "<p class='muted'>No tracks in tracks.toml.</p>"}
{f'<h3>Highlights</h3><ul>{highlight_html}</ul>' if highlight_html else ""}
{f'<h3>Open work</h3><ul>{open_html}</ul>' if open_html else ""}
</div>
</details>
<details class="fold-section" id="eng-details">
<summary>Engineering &amp; CI guard details <span class="chip">machine</span></summary>
<div class="fold-body">
<div class="track" id="sec-core-c"><div class="trackhead"><strong>Core C runtime burn-down</strong><span class="muted">{core_rt:,} lines</span></div>
<div class="track-body"><p class="muted"><code>engine/gfx</code> ({c_cats['gfx']:,}) + <code>engine/host</code> ({c_cats['host']:,}). Other C/C++: {c_cats['other']:,} companion/import/mods · {c_cats['tests']:,} tests · {c_cats['spv']:,} embedded SPV = {c_total:,} total (+{plat_total} platform lines). Rust: {r_loc:,} lines across {r_crates} crates ({r_groups['runtime']:,} runtime/base · {r_groups['build']:,} build · {r_groups['tool']:,} tool/test).</p>
<details><summary>Top {len(hotspots)} remaining C runtime hotspots</summary><ul>{hotspot_html}</ul></details></div></div>
<div class="track" id="sec-knowledge"><div class="trackhead"><strong>Knowledge ledger (C driver fixes &amp; notes)</strong><span class="muted">{kl_resolved:,} / {kl_total:,} · {kl_pct}%</span></div>
<div class="track-body">{bar(kl_pct)}<p class="muted">{kl_counts['test']} test · {kl_counts['corpus']} corpus · {kl_counts['quirk']} quirk · {kl_counts['obsolete']} obsolete · {kl_counts['open']:,} open across {kl_files} files in <code>peanuts-docs/development/core/ledger/</code>.</p></div></div>
<div class="track"><div class="trackhead"><strong>Crate scaffolding (<code>LAYERS</code>)</strong><span class="muted">{present_named} / {named} · {covered}%</span></div>
<div class="track-body">{bar(covered)}<p class="muted">Workspace crate presence in <code>scripts/check_crate_layers.py</code> (not C retirement). Missing: {missing_txt}.{extra_txt}</p></div></div>
<div class="track" id="sec-functions"><div class="trackhead"><strong>Function ledger (removed C)</strong>{fn_chip}<span class="muted">{fn_accounted} accounted ({moved} moved · {gone} gone) · {open_} open · {fn_files} files</span></div>
<div class="track-body"><p class="muted">Every removed C function or driver/switch branch must be recorded in <code>peanuts-docs/development/core/functions/</code>; CI requires 0 open.</p>
<details><summary>{len(ceiling_exceptions)} baseline ceiling exceptions + {len(platform_only)} platform-guard-only entries</summary><ul>{exc_html}</ul></details></div></div>
<div class="track" id="sec-debt"><div class="trackhead"><strong>Guard debt &amp; allowlists</strong><span class="muted">driver branches outside HAL: {debt['driver_branches']} · hotpath env: {len(debt['hotpath_env'])} · rustfmt pending: {len(debt['fmt_pending'])} · known failing tests: {len(debt['known_failures'])}</span></div>
<div class="track-body"><details><summary>View allowlists &amp; known failing tool tests</summary><ul>{debt_html}</ul></details></div></div>
</div>
</details>
{done_block}
<footer>Every computed number comes from guard-enforced repo files in <a href="https://github.com/{REPO_SLUG}/tree/{BRANCH_NAME}">{e(REPO_SLUG)}</a>:
<code>scripts/c_subsystem_baseline.json</code> (C/C++ budget &amp; hotspots), <code>scripts/check_crate_layers.py</code> (crate plan),
<code>crates/</code> (Rust lines), <code>peanuts-docs/development/core/ledger/</code> (knowledge ledger),
<code>peanuts-docs/development/core/functions/</code> (function ledger), <code>scripts/hotpath_env_allowlist.tsv</code>,
<code>tests/known_failures.tsv</code>, <code>tests/testlab/certified.tsv</code>, and <code>git log</code> (feed).
Feature Map cell probes live in <a href="{TRACKER_URL}/blob/main/progress.toml"><code>progress.toml</code></a>
(auto-checked against the repo on every run; Open bugs and external items remain manual).
Track checklists, highlights, open work, and the done definition are manual in
<a href="{TRACKER_URL}/blob/main/tracks.toml"><code>tracks.toml</code></a> and carry their own update dates.
Regenerate: <code>python3 generate_tracker.py --repo &lt;core-v2 checkout&gt; --out site/index.html</code></footer>
<script>
(() => {{
  function fmtTimes() {{
    const now = Date.now();
    const hm = new Intl.DateTimeFormat(undefined, {{ hour: "2-digit", minute: "2-digit", hour12: false }});
    const md = new Intl.DateTimeFormat(undefined, {{ month: "short", day: "numeric" }});
    document.querySelectorAll("time.ts[datetime]").forEach((el) => {{
      const d = new Date(el.getAttribute("datetime"));
      if (Number.isNaN(d.getTime())) return;
      const mins = Math.round((now - d.getTime()) / 60000);
      const prefix = el.dataset.prefix || "";
      let rel;
      if (mins < 1) rel = "just now";
      else if (mins < 60) rel = mins + "m ago · " + hm.format(d);
      else if (mins < 1440) rel = Math.floor(mins / 60) + "h ago · " + hm.format(d);
      else rel = md.format(d) + " · " + hm.format(d);
      el.textContent = prefix + rel;
      el.title = d.toLocaleString();
    }});
  }}
  fmtTimes();
  setInterval(fmtTimes, 60000);

  // Progress map tab switching, time-window diffs, PR overlays & cell inspector
  const inspect = document.getElementById("pmap-inspect");
  const wsummary = document.getElementById("pmap-wsummary");
  let winData = {{ cur_rev: "", windows: {{}} }};
  let prData = {{ core_prs: [], prs: {{}}, feat: {{}}, files: {{}} }};
  try {{
    const el = document.getElementById("pmap-windows-data");
    if (el) winData = JSON.parse(el.textContent || "{{}}");
  }} catch (_) {{}}
  try {{
    const pel = document.getElementById("pmap-prs-data");
    if (pel) prData = JSON.parse(pel.textContent || "{{}}");
  }} catch (_) {{}}
  let activeTab = "feat";
  let activeWin = "total";
  let activePrFilter = null;

  function addSumBadge(text, dir) {{
    if (!wsummary) return;
    const sp = document.createElement("span");
    sp.className = "delta" + (dir === "good" ? " delta-good" : dir === "bad" ? " delta-bad" : "");
    sp.textContent = text;
    wsummary.appendChild(sp);
  }}

  function addPrChip(label, prNum, isActive) {{
    if (!wsummary) return;
    const b = document.createElement("button");
    b.type = "button";
    b.className = "pr-chip-btn" + (isActive ? " active" : "");
    b.textContent = label;
    b.addEventListener("click", () => {{
      activeWin = "prs";
      activePrFilter = prNum;
      applyWindow();
    }});
    wsummary.appendChild(b);
  }}

  function applyWindow() {{
    document.querySelectorAll(".pmap-win").forEach((b) => {{
      const on = b.dataset.win === activeWin;
      b.classList.toggle("active", on);
      b.setAttribute("aria-pressed", String(on));
    }});
    const panel = document.querySelector(`.pmap-panel[data-panel="${{activeTab}}"]`);
    if (!panel) return;
    panel.querySelectorAll(".pmap-cell").forEach((c) => c.classList.remove("cell-dim", "cell-up", "cell-down", "cell-pr"));
    panel.querySelectorAll(".pmap-gdelta").forEach((g) => {{
      g.hidden = true;
      g.textContent = "";
      g.classList.remove("neg", "pr");
    }});

    if (activeWin === "prs") {{
      const tabMap = prData[activeTab] || {{}};
      panel.classList.add("pmap-diff-mode");
      let prCellCount = 0;
      panel.querySelectorAll(".pmap-group").forEach((grp) => {{
        let grpCount = 0;
        grp.querySelectorAll(".pmap-cell").forEach((c) => {{
          const hits = tabMap[c.dataset.cellKey || ""] || [];
          const match = activePrFilter
            ? hits.some((h) => String(h.pr) === String(activePrFilter))
            : hits.length > 0;
          if (match) {{
            c.classList.add("cell-pr");
            prCellCount += 1;
            grpCount += 1;
          }} else {{
            c.classList.add("cell-dim");
          }}
        }});
        const gd = grp.querySelector(".pmap-gdelta");
        if (gd && grpCount > 0) {{
          gd.textContent = grpCount + " in PR" + (activePrFilter ? "" : "s");
          gd.classList.add("pr");
          gd.hidden = false;
        }}
      }});
      if (wsummary) {{
        wsummary.textContent = "";
        if (activePrFilter && prData.prs[String(activePrFilter)]) {{
          const info = prData.prs[String(activePrFilter)];
          const a = document.createElement("a");
          a.href = info.url;
          const code = document.createElement("code");
          code.textContent = "#" + info.number;
          a.appendChild(code);
          wsummary.appendChild(a);
          const ttl = document.createElement("span");
          ttl.className = "muted";
          ttl.textContent = info.title;
          wsummary.appendChild(ttl);
          addSumBadge(prCellCount + " cell" + (prCellCount === 1 ? "" : "s") + " in view", "");
          if (info.file_count > 0) {{
            addSumBadge("+" + info.additions + "/-" + info.deletions, "");
          }}
          addPrChip("All PRs", null, false);
          const resetBtn = document.createElement("button");
          resetBtn.type = "button";
          resetBtn.className = "pr-chip-btn";
          resetBtn.textContent = "Total";
          resetBtn.addEventListener("click", () => {{
            activeWin = "total";
            activePrFilter = null;
            applyWindow();
          }});
          wsummary.appendChild(resetBtn);
        }} else {{
          const head = document.createElement("strong");
          head.textContent = "Open PRs (not merged yet):";
          wsummary.appendChild(head);
          addSumBadge(prCellCount + " cell" + (prCellCount === 1 ? "" : "s") + " touched", "");
          addPrChip("All", null, !activePrFilter);
          (prData.core_prs || []).forEach((num) => {{
            const info = prData.prs[String(num)];
            if (!info) return;
            if ((info.feat_cells || []).length === 0 && (info.file_cells || []).length === 0) return;
            addPrChip("#" + num, String(num), String(activePrFilter) === String(num));
          }});
        }}
        wsummary.hidden = false;
      }}
      return;
    }}

    if (activeWin === "total" || !winData.windows[activeWin] || !winData.windows[activeWin].available) {{
      panel.classList.remove("pmap-diff-mode");
      if (wsummary) wsummary.hidden = true;
      return;
    }}
    const w = winData.windows[activeWin];
    const diff = w[activeTab] || {{ available: false, changes: {{}}, group_deltas: {{}}, delta_score: 0, delta_pct: 0 }};
    panel.classList.add("pmap-diff-mode");
    const changes = diff.changes || {{}};
    let upCount = 0;
    let downCount = 0;
    panel.querySelectorAll(".pmap-cell").forEach((c) => {{
      const ch = changes[c.dataset.cellKey || ""];
      if (ch) {{
        if (ch.dir === "up") {{ c.classList.add("cell-up"); upCount += 1; }}
        else {{ c.classList.add("cell-down"); downCount += 1; }}
      }} else {{
        c.classList.add("cell-dim");
      }}
    }});
    panel.querySelectorAll(".pmap-group").forEach((grp) => {{
      const gd = grp.querySelector(".pmap-gdelta");
      if (!gd) return;
      const d = (diff.group_deltas || {{}})[grp.dataset.groupName || ""];
      if (typeof d === "number" && d !== 0) {{
        gd.textContent = (d > 0 ? "+" : "") + d.toFixed(1);
        gd.classList.toggle("neg", d < 0);
        gd.hidden = false;
      }}
    }});
    if (wsummary) {{
      wsummary.textContent = "";
      const head = document.createElement("strong");
      head.textContent = w.label.charAt(0).toUpperCase() + w.label.slice(1) + ":";
      wsummary.appendChild(head);
      const meta = document.createElement("span");
      meta.className = "muted";
      const commitTxt = typeof w.commits === "number"
        ? " (" + w.commits + " commit" + (w.commits === 1 ? "" : "s") + ")"
        : "";
      meta.textContent = w.base_rev + " → " + (winData.cur_rev || "") + commitTxt;
      wsummary.appendChild(meta);
      if (!diff.available) {{
        addSumBadge("file map baseline unavailable", "");
      }} else if (upCount === 0 && downCount === 0) {{
        addSumBadge("no cell changes", "");
      }} else {{
        const ds = diff.delta_score || 0;
        const dp = diff.delta_pct || 0;
        if (ds !== 0) addSumBadge((ds > 0 ? "+" : "") + ds.toFixed(1) + " (" + (dp > 0 ? "+" : "") + dp + "%)", ds > 0 ? "good" : "bad");
        if (upCount > 0) addSumBadge(upCount + " advanced", "good");
        if (downCount > 0) addSumBadge(downCount + " regressed", "bad");
      }}
      const k = w.kpis || {{}};
      if (typeof k.core_rt === "number" && k.core_rt !== 0) {{
        addSumBadge("Core C " + (k.core_rt > 0 ? "+" : "") + k.core_rt.toLocaleString() + " lines", k.core_rt < 0 ? "good" : "bad");
      }}
      if (typeof k.kl_resolved === "number" && k.kl_resolved !== 0) {{
        addSumBadge("Ledger " + (k.kl_resolved > 0 ? "+" : "") + k.kl_resolved.toLocaleString(), k.kl_resolved > 0 ? "good" : "bad");
      }}
      if (typeof k.fn_accounted === "number" && k.fn_accounted !== 0) {{
        addSumBadge("Removed C " + (k.fn_accounted > 0 ? "+" : "") + k.fn_accounted.toLocaleString(), k.fn_accounted > 0 ? "good" : "bad");
      }}
      wsummary.hidden = false;
    }}
  }}

  function switchTab(tabName) {{
    activeTab = tabName;
    document.querySelectorAll(".pmap-tab").forEach((t) => {{
      const on = t.dataset.tab === activeTab;
      t.classList.toggle("active", on);
      t.setAttribute("aria-selected", String(on));
    }});
    document.querySelectorAll(".pmap-panel").forEach((p) => {{
      p.hidden = p.dataset.panel !== activeTab;
    }});
  }}

  document.querySelectorAll(".pmap-tab").forEach((tab) => {{
    tab.addEventListener("click", () => {{
      switchTab(tab.dataset.tab || "feat");
      applyWindow();
      if (inspect) inspect.textContent = "Tap or hover any cell for details.";
    }});
  }});
  document.querySelectorAll(".pmap-win").forEach((btn) => {{
    btn.addEventListener("click", () => {{
      if (btn.disabled) return;
      activeWin = btn.dataset.win || "total";
      if (activeWin !== "prs") activePrFilter = null;
      applyWindow();
    }});
  }});
  document.querySelectorAll(".pr-focus-btn").forEach((btn) => {{
    btn.addEventListener("click", () => {{
      const prNum = btn.dataset.focusPr;
      if (!prNum) return;
      const info = prData.prs[String(prNum)];
      if (info) {{
        const curHas = activeTab === "feat" ? (info.feat_cells || []).length > 0 : (info.file_cells || []).length > 0;
        if (!curHas) {{
          if (activeTab === "feat" && (info.file_cells || []).length > 0) switchTab("files");
          else if (activeTab === "files" && (info.feat_cells || []).length > 0) switchTab("feat");
        }}
      }}
      activeWin = "prs";
      activePrFilter = String(prNum);
      applyWindow();
      const sec = document.getElementById("sec-pmap");
      if (sec) sec.scrollIntoView({{ behavior: "smooth", block: "start" }});
    }});
  }});
  function showCell(el) {{
    if (!inspect) return;
    let stText = el.dataset.state || "";
    if (activeWin !== "total" && activeWin !== "prs" && winData.windows[activeWin] && winData.windows[activeWin].available) {{
      const w = winData.windows[activeWin];
      const ch = ((w[activeTab] || {{}}).changes || {{}})[el.dataset.cellKey || ""];
      if (ch) stText = ch.from + " → " + ch.to + " in " + w.label;
      else stText = stText + " · unchanged in " + w.label;
    }}
    inspect.textContent = "";
    inspect.appendChild(document.createTextNode(el.dataset.label + " [" + stText + "] — " + el.dataset.desc));
    const hits = (prData[activeTab] || {{}})[el.dataset.cellKey || ""] || [];
    if (hits.length > 0) {{
      inspect.appendChild(document.createTextNode(activeTab === "feat" ? " · Open PRs (touches related files): " : " · Open PRs: "));
      hits.forEach((h, idx) => {{
        if (idx > 0) inspect.appendChild(document.createTextNode(", "));
        const info = prData.prs[String(h.pr)];
        const a = document.createElement("a");
        a.href = (info && info.url) || ("https://github.com/{REPO_SLUG}/pull/" + h.pr);
        a.textContent = "#" + h.pr;
        inspect.appendChild(a);
        const notes = ["+" + (h.additions || 0) + "/-" + (h.deletions || 0)];
        if (h.retires) notes.push("retires file");
        if (h.adds_crate) notes.push("adds crate");
        inspect.appendChild(document.createTextNode(" (" + notes.join(", ") + ")"));
      }});
    }}
  }}
  document.querySelectorAll(".pmap-cell").forEach((el) => {{
    el.addEventListener("mouseenter", () => showCell(el));
    el.addEventListener("click", () => {{
      document.querySelectorAll(".pmap-cell.selected").forEach((s) => s.classList.remove("selected"));
      el.classList.add("selected");
      showCell(el);
    }});
  }});

  // Auto-open collapsed parent <details> when jumping from a KPI tile
  document.querySelectorAll('a.tile[href^="#"]').forEach((link) => {{
    link.addEventListener("click", () => {{
      const id = link.getAttribute("href").slice(1);
      const target = document.getElementById(id);
      if (!target) return;
      let node = target.parentElement;
      while (node) {{
        if (node.tagName === "DETAILS") node.open = true;
        node = node.parentElement;
      }}
    }});
  }});

  const SEEN_KEY = "tracker_seen_v1";
  const sinceBar = document.getElementById("since-bar");
  const sinceText = document.getElementById("since-text");
  const markBtn = document.getElementById("mark-read");
  const commitEls = Array.from(document.querySelectorAll("li[data-commit]"));
  const prEls = Array.from(document.querySelectorAll("li[data-pr]"));

  function snapshotNow() {{
    const ds = document.body.dataset;
    const prs = {{}};
    prEls.forEach((el) => {{ prs[el.dataset.pr] = el.dataset.prUpdated || ""; }});
    return {{
      at: Date.now(),
      commits: commitEls.map((el) => el.dataset.commit),
      prs,
      coreRt: Number(ds.coreRt || 0),
      klResolved: Number(ds.klResolved || 0),
      kf: Number(ds.knownFailures || 0),
      exc: Number(ds.exceptions || 0),
      cert: Number(ds.certified || 0),
      prog: Number(ds.progressScore || 0),
    }};
  }}

  function fmtAgo(ms) {{
    const mins = Math.max(1, Math.round((Date.now() - ms) / 60000));
    if (mins < 60) return mins + "m ago";
    if (mins < 1440) return Math.floor(mins / 60) + "h ago";
    return Math.floor(mins / 1440) + "d ago";
  }}

  try {{
    const raw = localStorage.getItem(SEEN_KEY);
    if (!raw) {{
      localStorage.setItem(SEEN_KEY, JSON.stringify(snapshotNow()));
    }} else if (sinceBar && sinceText) {{
      const prev = JSON.parse(raw);
      const seenCommits = new Set(prev.commits || []);
      const prevPrs = prev.prs || {{}};
      let newCommits = 0;
      let newPrs = 0;
      commitEls.forEach((el) => {{
        if (!seenCommits.has(el.dataset.commit)) {{
          el.classList.add("is-new");
          newCommits += 1;
        }}
      }});
      prEls.forEach((el) => {{
        const id = el.dataset.pr;
        if (!(id in prevPrs) || prevPrs[id] !== (el.dataset.prUpdated || "")) {{
          el.classList.add("is-new");
          newPrs += 1;
        }}
      }});
      const cur = snapshotNow();
      const badges = [];
      function addBadge(text, dir) {{
        const sp = document.createElement("span");
        sp.className = "delta" + (dir === "good" ? " delta-good" : dir === "bad" ? " delta-bad" : "");
        sp.textContent = text;
        badges.push(sp);
      }}
      if (newCommits > 0) {{
        const plus = newCommits === commitEls.length && commitEls.length > 0 ? "+" : "";
        addBadge(newCommits + plus + " new commit" + (newCommits === 1 && !plus ? "" : "s"), "");
      }}
      if (newPrs > 0) addBadge(newPrs + " updated PR" + (newPrs === 1 ? "" : "s"), "");
      function addDelta(key, label, unit, lowerIsGood) {{
        if (typeof prev[key] !== "number") return;
        const d = cur[key] - prev[key];
        if (d === 0) return;
        const good = lowerIsGood ? d < 0 : d > 0;
        addBadge(label + " " + (d > 0 ? "+" : "") + d.toLocaleString() + (unit || ""), good ? "good" : "bad");
      }}
      addDelta("prog", "Progress", "", false);
      addDelta("coreRt", "Core C", " lines", true);
      addDelta("klResolved", "Ledger", "", false);
      addDelta("kf", "Tests", "", true);
      addDelta("exc", "Exceptions", "", true);
      addDelta("cert", "Certified", "", false);
      if (badges.length > 0) {{
        sinceText.textContent = "";
        sinceText.appendChild(document.createTextNode("Since last visit (" + fmtAgo(prev.at || Date.now()) + "):"));
        badges.forEach((b) => sinceText.appendChild(b));
        sinceBar.hidden = false;
      }}
    }}
    if (markBtn) {{
      markBtn.addEventListener("click", () => {{
        try {{ localStorage.setItem(SEEN_KEY, JSON.stringify(snapshotNow())); }} catch (_) {{}}
        document.querySelectorAll(".feed-item.is-new").forEach((el) => el.classList.remove("is-new"));
        if (sinceBar) sinceBar.hidden = true;
      }});
    }}
  }} catch (_) {{}}

  const btn = document.getElementById("live-toggle");
  if (!btn || location.protocol === "file:") {{
    if (btn) btn.hidden = true;
    return;
  }}
  let live = localStorage.getItem("tracker_live") !== "0";
  let timer = null;
  let lastCheck = 0;

  async function check() {{
    if (!live || document.visibilityState !== "visible") return;
    lastCheck = Date.now();
    try {{
      const res = await fetch("meta.json?t=" + lastCheck, {{ cache: "no-store" }});
      if (!res.ok) return;
      const meta = await res.json();
      const ds = document.body.dataset;
      if (
        meta.generated !== ds.generated ||
        meta.rev !== ds.rev ||
        (meta.prs_hash || "") !== (ds.prsHash || "")
      ) {{
        location.reload();
      }}
    }} catch (_) {{}}
  }}

  function sync() {{
    btn.setAttribute("aria-pressed", String(live));
    btn.textContent = live ? "live: on" : "live: off";
    if (timer) clearInterval(timer);
    timer = live ? setInterval(check, 60000) : null;
  }}

  btn.addEventListener("click", () => {{
    live = !live;
    localStorage.setItem("tracker_live", live ? "1" : "0");
    sync();
    if (live) check();
  }});
  document.addEventListener("visibilitychange", () => {{
    if (live && document.visibilityState === "visible" && Date.now() - lastCheck > 30000) {{
      check();
    }}
  }});
  sync();
}})();
</script>
</body>
</html>
""",
        encoding="utf-8",
    )

    meta_path = out.with_name("meta.json")
    meta_path.write_text(
        json.dumps(
            {
                "rev": full_rev,
                "short_rev": rev,
                "generated": generated_iso,
                "prs_hash": prs_hash,
                "progress_score": feat_score,
                "progress_total": feat_total,
                "progress_machine": feat_machine,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    print(
        f"wrote {out} ({rev} @ {rev_short}): C {c_total:,}/{c_files} (core_rt {core_rt:,}), Rust {r_loc:,}, "
        f"crates {present_named}/{named}, knowledge {kl_resolved}/{kl_total}, "
        f"functions {moved}+{gone} filled / {open_} open, exceptions {len(ceiling_exceptions)}+{len(platform_only)}, "
        f"known_failures {len(debt['known_failures'])}"
        + (f", prs {len(prs)}" if prs is not None else "")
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
    ap.add_argument("--prs", default=None, help="optional open PRs JSON file from GitHub pulls API")
    ap.add_argument(
        "--progress",
        default=str(Path(__file__).resolve().parent / "progress.toml"),
        help="feature progress map file (default: progress.toml next to this script)",
    )
    args = ap.parse_args()
    repo = Path(args.repo).resolve()
    if not (repo / "scripts" / "c_subsystem_baseline.json").is_file():
        print(f"error: {repo} does not look like a core-v2 checkout", file=sys.stderr)
        return 1
    tracks = tomllib.loads(Path(args.tracks).read_text(encoding="utf-8"))
    prs_path = Path(args.prs).resolve() if args.prs else None
    progress_path = Path(args.progress).resolve() if args.progress else None
    render(repo, tracks, Path(args.out), prs_path=prs_path, progress_path=progress_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
