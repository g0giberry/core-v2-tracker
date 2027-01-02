#!/usr/bin/env python3
"""Unit tests for generate_tracker.py."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import generate_tracker as gt


def init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)


class TrackerTests(unittest.TestCase):
    def test_c_budget_separates_ceiling_exceptions_and_platform_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "scripts").mkdir()
            (repo / "scripts" / "c_subsystem_baseline.json").write_text(
                json.dumps(
                    {
                        "files": {
                            "engine/a.c": 100,
                            "engine/b.c": {"ceiling": 200, "exception": "in-flight"},
                            "engine/c.c": {
                                "ceiling": 300,
                                "platform_lines": 12,
                                "platform_exception": "x86_64 desktop replay",
                            },
                            "engine/d.c": {
                                "ceiling": 400,
                                "exception": "shadow hook",
                                "platform_lines": 6,
                                "platform_exception": "counter",
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            total, count, plat, ceil_exc, plat_only, cats, _ = gt.c_budget(repo)
            self.assertEqual(total, 1000)
            self.assertEqual(count, 4)
            self.assertEqual(plat, 18)
            self.assertEqual([x[0] for x in ceil_exc], ["engine/b.c", "engine/d.c"])
            self.assertEqual([x[0] for x in plat_only], ["engine/c.c"])
            self.assertEqual(cats["other"], 1000)

    def test_crate_coverage_supports_assign_and_annassign(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "scripts").mkdir()
            (repo / "crates" / "rt-config").mkdir(parents=True)
            (repo / "crates" / "rt-config" / "Cargo.toml").write_text("[package]\nname='rt-config'\n", encoding="utf-8")

            (repo / "scripts" / "check_crate_layers.py").write_text(
                'LAYERS: dict[str, str] = {"rt-config": "base", "rt-nvn": "backend"}\n',
                encoding="utf-8",
            )
            layers, present, missing, extra = gt.crate_coverage(repo)
            self.assertEqual(layers, {"rt-config": "base", "rt-nvn": "backend"})
            self.assertEqual(present, {"rt-config"})
            self.assertEqual(missing, ["rt-nvn"])
            self.assertEqual(extra, [])

    def test_rust_lines_ignores_target_dir_only_inside_crates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Parent directory named "target" must NOT cause crates to be skipped
            repo = Path(tmp) / "target" / "checkout"
            (repo / "crates" / "rt-config" / "src").mkdir(parents=True)
            (repo / "crates" / "rt-config" / "Cargo.toml").write_text("[package]\nname='rt-config'\n", encoding="utf-8")
            (repo / "crates" / "rt-config" / "src" / "lib.rs").write_text("fn a() {}\nfn b() {}\n", encoding="utf-8")
            (repo / "crates" / "rt-config" / "target").mkdir()
            (repo / "crates" / "rt-config" / "target" / "gen.rs").write_text("fn ignored() {}\n", encoding="utf-8")

            total, count, groups = gt.rust_lines(repo, {"rt-config": "base"})
            self.assertEqual(total, 2)
            self.assertEqual(count, 1)
            self.assertEqual(groups, {"runtime": 2, "build": 0, "tool": 0})

    def test_function_ledger_recurses_nested_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            nested = repo / "peanuts-docs" / "development" / "core" / "functions" / "engine" / "gfx"
            nested.mkdir(parents=True)
            (nested / "vka_mem.c.tsv").write_text(
                "kind\tname\tfunction\tcommit\tfate\twhere\ttest\twhy\n"
                "function\tfoo\t\tabc1234\tmoved\tcrates/rt-memory/src/lib.rs::foo\t\t\n"
                "function\tbar\t\tabc1234\tgone\t\t\tdead\n"
                "branch\tif (x)\tfn\tabc1234\topen\t\t\t\n"
                "branch\tif (y)\tfn\tabc1234\t\t\t\t\n",
                encoding="utf-8",
            )
            moved, gone, open_, files, per_file = gt.function_ledger(repo)
            self.assertEqual((moved, gone, open_, files), (1, 1, 2, 1))
            self.assertEqual(per_file["engine/gfx/vka_mem.c"], (1, 1, 2))

    def test_knowledge_ledger_counts_dispositions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            ld = repo / "peanuts-docs" / "development" / "core" / "ledger"
            ld.mkdir(parents=True)
            (ld / "vka_tex.c.tsv").write_text(
                "line\tref\tnote\tdisposition\tproof\tphase\tfunction\n"
                "10\tPEANUTS\tnote1\ttest\tp1\t\t\n"
                "11\tPEANUTS\tnote2\tcorpus\tp2\t\t\n"
                "12\tPEANUTS\tnote3\tquirk\tp3\t\t\n"
                "13\tPEANUTS\tnote4\tobsolete\t\t\t\n"
                "14\tPEANUTS\tnote5\topen\t\t\t\n",
                encoding="utf-8",
            )
            counts, files, per_file = gt.knowledge_ledger(repo)
            self.assertEqual(files, 1)
            self.assertEqual(counts, {"test": 1, "corpus": 1, "quirk": 1, "obsolete": 1, "open": 1})
            self.assertEqual(per_file, {"vka_tex.c": (1, 5)})

    def test_c_hotspots_and_guard_debt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "scripts").mkdir()
            (repo / "tests").mkdir()
            (repo / "scripts" / "driver_branch_baseline.json").write_text(
                json.dumps({"ceilings": {"engine/gfx/a.c": 3}}), encoding="utf-8"
            )
            (repo / "scripts" / "hotpath_env_allowlist.tsv").write_text(
                "path\treason\nengine/gfx/b.c\ttool\n", encoding="utf-8"
            )
            (repo / "tests" / "known_failures.tsv").write_text(
                "mod\tarea\tkind\twhy\ntests/t.py\tapp\treal\tbroken\n", encoding="utf-8"
            )
            (repo / "scripts" / "rust_core_gate.py").write_text(
                'FMT_PENDING = ["rt-config", "archives"]\n', encoding="utf-8"
            )
            debt = gt.guard_debt(repo)
            self.assertEqual(debt["driver_branches"], 1)
            self.assertEqual(len(debt["hotpath_env"]), 1)
            self.assertEqual(len(debt["known_failures"]), 1)
            self.assertEqual(debt["fmt_pending"], ["rt-config", "archives"])

            hot = gt.c_hotspots(
                {"engine/gfx/vka_tex.c": 500, "engine/host/tests/t.c": 900, "engine/peanuts/rt/a.cpp": 800},
                {"vka_tex.c": (10, 12)},
            )
            self.assertEqual(hot, [("engine/gfx/vka_tex.c", 500, 10, 12)])

            (repo / "tests" / "testlab").mkdir()
            (repo / "tests" / "testlab" / "certified.tsv").write_text(
                "device_key\tmodel\tgpu\tdriver\tram_gb\towner\tperf_mode\tnotes\n"
                "powervr\tGoogle Pixel 10\tPowerVR\tPV\t12\tg0giberry\tdefault\tnote\n"
                "powervr-sim\tGoogle Pixel 10\tPowerVR\tPV\t12\tg0giberry\tdefault\tsim\n",
                encoding="utf-8",
            )
            phys, all_p = gt.certified_devices(repo)
            self.assertEqual(len(phys), 1)
            self.assertEqual(len(all_p), 2)

    def test_render_escaping_and_done_note(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            out = Path(tmp) / "out" / "index.html"
            (repo / "scripts").mkdir(parents=True)
            (repo / "crates" / "rt-config" / "src").mkdir(parents=True)
            (repo / "crates" / "rt-config" / "Cargo.toml").write_text("[package]\nname='rt-config'\n", encoding="utf-8")
            (repo / "crates" / "rt-config" / "src" / "lib.rs").write_text("pub fn x() {}\n", encoding="utf-8")
            (repo / "scripts" / "check_crate_layers.py").write_text('LAYERS = {"rt-config": "base"}\n', encoding="utf-8")
            (repo / "scripts" / "c_subsystem_baseline.json").write_text(
                json.dumps({"files": {"engine/a.c": 120, "engine/b.c": {"ceiling": 80, "platform_lines": 5, "platform_exception": "x86_64 <guard>"}}}),
                encoding="utf-8",
            )
            init_git_repo(repo)
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "initial commit"], check=True)

            (repo / "scripts" / "c_subsystem_baseline.json").write_text(
                json.dumps({"files": {"engine/a.c": 100, "engine/b.c": {"ceiling": 80, "platform_lines": 5, "platform_exception": "x86_64 <guard>"}}}),
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "shrink <c>"], check=True)

            tracks = {
                "done": {"text": "C retired.", "items": ["Goal 1", "Goal 2"], "note": "Custom done note."},
                "track": [
                    {
                        "id": "A",
                        "title": "Thermal",
                        "domain": "open",
                        "status": "verification open",
                        "updated": "2026-12-18",
                        "verified": ["bisect", "smoke"],
                        "gaps": ["automate smoke"],
                        "unknowns": ["no LM3 soak on core-v2"],
                        "deferred": ["optional"],
                    },
                    {
                        "id": "C",
                        "title": "Config",
                        "domain": "closed",
                        "status": "landed",
                        "updated": "2026-12-18",
                        "verified": ["rt-config"],
                        "gaps": [],
                    },
                ],
                "highlight": [{"updated": "2026-12-18", "text": "Highlight <1>"}],
                "open_work": [{"text": "Open <item>"}],
            }
            prs_file = Path(tmp) / "prs.json"
            prs_file.write_text(
                json.dumps(
                    [
                        {
                            "number": 45,
                            "title": "PR <older>",
                            "html_url": "https://github.com/davdxpx/peanuts-native/pull/45",
                            "user": {"login": "g0giberry"},
                            "base": {"ref": "core-v2"},
                            "draft": False,
                            "created_at": "2026-12-17T15:38:55Z",
                            "updated_at": "2026-12-17T22:50:10Z",
                        },
                        {
                            "number": 54,
                            "title": "PR <newer>",
                            "html_url": "https://github.com/davdxpx/peanuts-native/pull/54",
                            "user": {"login": "Shape6253"},
                            "base": {"ref": "dev"},
                            "draft": True,
                            "created_at": "2026-12-18T13:37:56Z",
                            "updated_at": "2026-12-18T13:37:56Z",
                        },
                    ]
                ),
                encoding="utf-8",
            )
            gt.render(repo, tracks, out, prs_path=prs_file)
            html_out = out.read_text(encoding="utf-8")
            self.assertIn('<details class="done-details">', html_out)
            self.assertNotIn('done-details warn', html_out)
            self.assertLess(html_out.index('<section class="tiles">'), html_out.index('<details class="done-details">'))
            self.assertIn('class="done-list"', html_out)
            self.assertIn("Goal 1", html_out)
            self.assertIn("Custom done note.", html_out)

            # Verify repo-backed done file overrides tracks.toml when present
            done_md = repo / "peanuts-docs" / "development" / "core" / "done.md"
            done_md.parent.mkdir(parents=True)
            done_md.write_text("# Done\n\nRepo summary.\n- Item A\n- Item B\n", encoding="utf-8")
            text_r, items_r, _, rel_r = gt.load_done(repo, tracks)
            self.assertEqual(text_r, "Repo summary.")
            self.assertEqual(items_r, ["Item A", "Item B"])
            self.assertEqual(rel_r, "peanuts-docs/development/core/done.md")
            self.assertNotIn("zero point", html_out.lower())
            self.assertIn("x86_64 &lt;guard&gt;", html_out)
            self.assertIn("shrink &lt;c&gt;", html_out)
            self.assertIn("Highlight &lt;1&gt;", html_out)
            self.assertIn("Open &lt;item&gt;", html_out)
            self.assertIn("open-domain", html_out)
            self.assertIn("closed-domain", html_out)
            self.assertIn("Unverified / unknowns", html_out)
            self.assertIn("no LM3 soak on core-v2", html_out)
            self.assertIn("automate smoke", html_out)
            self.assertIn("2 verified · 1 deferred", html_out)
            self.assertIn('id="since-bar"', html_out)
            self.assertIn('id="mark-read"', html_out)
            self.assertIn('data-core-rt="0"', html_out)
            self.assertIn('data-kl-resolved="0"', html_out)
            self.assertIn('data-commit="', html_out)
            self.assertIn('data-pr-updated="', html_out)
            self.assertIn('id="sec-pmap"', html_out)
            self.assertIn('id="tracks-details"', html_out)
            self.assertIn('id="eng-details"', html_out)
            self.assertLess(html_out.index('id="sec-pmap"'), html_out.index('<section class="tiles">'))
            tracks_section = html_out.split('id="tracks-details"', 1)[1].split('id="eng-details"', 1)[0]
            self.assertNotIn('class="bar"', tracks_section)
            self.assertIn('class="feed-item"', html_out)
            self.assertIn('<time class="ts"', html_out)
            self.assertIn('id="live-toggle"', html_out)
            self.assertIn("PR &lt;newer&gt;", html_out)
            self.assertIn('<span class="chip">draft</span>', html_out)
            self.assertIn('<span class="chip">base: dev</span>', html_out)
            self.assertLess(html_out.index("#54"), html_out.index("#45"))

            meta = json.loads(out.with_name("meta.json").read_text(encoding="utf-8"))
            self.assertEqual(len(meta["rev"]), 40)
            self.assertEqual(len(meta["prs_hash"]), 12)
            self.assertIn(f'data-generated="{meta["generated"]}"', html_out)
            self.assertIn(f'data-prs-hash="{meta["prs_hash"]}"', html_out)

    def test_progress_toml_seed_and_file_map(self) -> None:
        prog_path = Path(__file__).resolve().parent / "progress.toml"
        groups, repo_rel, _, machine_cnt, manual_cnt = gt.load_progress(Path("/nonexistent"), prog_path, ctx=None)
        self.assertIsNone(repo_rel)
        self.assertEqual(len(groups), 9)
        self.assertGreater(machine_cnt, 80)
        self.assertGreater(manual_cnt, 0)

        for g in groups:
            ids = [c["id"] for c in g["cells"]]
            self.assertEqual(len(ids), len(set(ids)), f"duplicate cell IDs in {g['name']}")
            for c in g["cells"]:
                if "check" in c:
                    self.assertIn(c["check"].get("kind"), gt.VALID_CHECK_KINDS)
                else:
                    self.assertIn(c.get("state"), gt.VALID_CELL_STATES)

        fmap = gt.build_file_map(
            layers={"rt-config": "base", "rt-nvn": "backend"},
            present_crates={"rt-config"},
            c_files_map={"engine/gfx/vk_android/vka_tex.c": 5000, "engine/host/hle_new.c": 100},
            ceiling_exceptions=[],
            fn_per_file={
                "engine/gfx/vk_android/vka_holes.h": (10, 1, 0),
                "engine/gfx/vk_android/vka_tex.c": (2, 0, 0),
            },
            kl_per_file={},
        )
        by_name = {g["name"]: {c["id"]: c["state"] for c in g["cells"]} for g in fmap}
        self.assertEqual(by_name["Rust crates (LAYERS)"]["rt-config"], "done")
        self.assertEqual(by_name["Rust crates (LAYERS)"]["rt-nvn"], "open")
        self.assertEqual(by_name["Vulkan replay (vk_android)"]["vka_holes.h"], "done")
        self.assertEqual(by_name["Vulkan replay (vk_android)"]["vka_tex.c"], "built")
        self.assertEqual(by_name["Host & HLE (host)"]["hle_new.c"], "open")

    def test_texture_probes_require_runtime_callers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            texture = repo / "crates/rt-texture/src"
            backend = repo / "crates/rt-vk-backend/src/texture"
            vk = repo / "engine/gfx/vk_android"
            for folder in (texture, backend, vk):
                folder.mkdir(parents=True)
            groups, *_ = gt.load_progress(repo, Path(__file__).with_name("progress.toml"), ctx=None)
            cells = {c["id"]: c for g in groups for c in g["cells"]}

            def states() -> list[str]:
                ctx = gt.ProbeContext(repo, c_files_map={}, fn_per_file={})
                return [gt.evaluate_cell(cells[key], ctx)["state"]
                        for key in ("texlimit", "bcn-cpu", "bc7-tab", "bcn-pitch")]

            self.assertEqual(states(), ["open"] * 4)
            (texture / "texlimit.rs").write_text("pub fn prune_plan() {}", encoding="utf-8")
            decoder = texture / "bcn.rs"
            declarations = "pub fn decode_surface() {}\nconst BC7_PART2: [u16; 1] = [0];\n"
            decoder.write_text(declarations, encoding="utf-8")
            self.assertEqual(states(), ["built"] * 3 + ["open"])
            (backend / "limit.rs").write_text("fn prune() { prune_plan(); }", encoding="utf-8")
            decoder.write_text(declarations + "fn part() -> u16 { BC7_PART2[0] }", encoding="utf-8")
            bridge = vk / "vka_bcn_fallback.c"
            bridge.write_text("int decode() { return pn_bcn_decode_surface(); }", encoding="utf-8")
            self.assertEqual(states(), ["done"] * 3 + ["open"])
            with decoder.open("a", encoding="utf-8") as f:
                f.write("\npub unsafe extern \"C\" fn pn_bcn_decode_pitched() {}")
            self.assertEqual(states(), ["done"] * 3 + ["built"])
            bridge.write_text("int decode() { return pn_bcn_decode_pitched(); }", encoding="utf-8")
            self.assertEqual(states(), ["done"] * 4)

    def test_probe_engine_all_kinds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            rg_src = repo / "crates" / "rt-rendergraph" / "src"
            rg_src.mkdir(parents=True)
            (rg_src / "abi.rs").write_text(
                "pub const PN_RG_RULE_B1: u32 = 1 << 0;\n"
                "pub const PN_RG_RULE_L2: u32 = 1 << 1;\n"
                "pub const PN_RG_RULE_L6: u32 = 1 << 2;\n"
                "pub const PN_RG_RULES_DEFAULT: u32 = 0x1;\n"
                "const _: () = assert!(PN_RG_RULES_DEFAULT == PN_RG_RULE_B1);\n"
                "fn run(mask: u32) -> bool { (mask & PN_RG_RULE_L2) != 0 }\n"
                "#[cfg(test)]\n"
                "mod tests { const _X: u32 = PN_RG_RULE_L6; }\n",
                encoding="utf-8",
            )
            cfg_src = repo / "crates" / "rt-config" / "src"
            cfg_src.mkdir(parents=True)
            (cfg_src / "live.rs").write_text(
                "impl PnLiveControls {\n"
                "    pub fn new() -> Self {\n"
                "        Self {\n"
                "            vmirror: AtomicBool::new(false),\n"
                "            view_learn: AtomicBool::new(true),\n"
                "            watchdog_s_bits: AtomicU32::new(0.0f32.to_bits()),\n"
                "        }\n"
                "    }\n"
                "}\n",
                encoding="utf-8",
            )
            (cfg_src / "vulkan.rs").write_text(
                "impl Default for PnMemConfig {\n"
                "    fn default() -> Self {\n"
                "        Self {\n"
                "            vwin: true,\n"
                "        }\n"
                "    }\n"
                "}\n",
                encoding="utf-8",
            )
            (repo / "peanuts-docs" / "reference").mkdir(parents=True)
            (repo / "peanuts-docs" / "reference" / "env_switches.tsv").write_text(
                "name\tclass\tmeaning\n"
                "DM_OPT_IN\tswitch\t`1` enables opt-in mode (default off)\n"
                "DM_DEF_ON\tswitch\t`0` disables feature (default 1)\n",
                encoding="utf-8",
            )
            (repo / "engine" / "gfx").mkdir(parents=True)
            (repo / "engine" / "gfx" / "caller.c").write_text("void f() { pn_foo(); }\n", encoding="utf-8")
            (repo / "crates" / "demo" / "src").mkdir(parents=True)
            (repo / "crates" / "demo" / "src" / "lib.rs").write_text(
                "pub fn foo() {}\n#[cfg(test)]\nmod t { pub fn only_in_test() {} }\n",
                encoding="utf-8",
            )

            ctx = gt.ProbeContext(
                repo,
                c_files_map={"engine/gfx/old.c": 120},
                fn_per_file={},
            )

            # rg_rule: default / active / defined-only (test ref ignored)
            self.assertEqual(gt.evaluate_cell({"id": "b1", "check": {"kind": "rg_rule", "rule": "PN_RG_RULE_B1"}}, ctx)["state"], "done")
            self.assertEqual(gt.evaluate_cell({"id": "l2", "check": {"kind": "rg_rule", "rule": "PN_RG_RULE_L2"}}, ctx)["state"], "built")
            self.assertEqual(gt.evaluate_cell({"id": "l6", "check": {"kind": "rg_rule", "rule": "PN_RG_RULE_L6"}}, ctx)["state"], "open")

            # rust_default: plain Default + AtomicBool + nonzero float bits
            self.assertEqual(
                gt.evaluate_cell(
                    {"id": "vwin", "check": {"kind": "rust_default", "file": "crates/rt-config/src/vulkan.rs", "struct": "PnMemConfig", "field": "vwin", "done": ["true"]}},
                    ctx,
                )["state"],
                "done",
            )
            self.assertEqual(
                gt.evaluate_cell(
                    {"id": "vm", "check": {"kind": "rust_default", "file": "crates/rt-config/src/live.rs", "struct": "PnLiveControls", "field": "vmirror", "done": ["true"]}},
                    ctx,
                )["state"],
                "built",
            )
            self.assertEqual(
                gt.evaluate_cell(
                    {"id": "wd", "check": {"kind": "rust_default", "file": "crates/rt-config/src/live.rs", "struct": "PnLiveControls", "field": "watchdog_s_bits", "done_if_nonzero": True}},
                    ctx,
                )["state"],
                "built",
            )

            # c_retired
            self.assertEqual(gt.evaluate_cell({"id": "gone", "check": {"kind": "c_retired", "paths": ["engine/gfx/gone.c"]}}, ctx)["state"], "done")
            self.assertEqual(gt.evaluate_cell({"id": "old", "check": {"kind": "c_retired", "paths": ["engine/gfx/old.c"]}}, ctx)["state"], "open")

            # env_switch: opt-in / default-on / retired-is-done
            self.assertEqual(gt.evaluate_cell({"id": "s1", "check": {"kind": "env_switch", "name": "DM_OPT_IN", "default_on_patterns": ["default 1"]}}, ctx)["state"], "built")
            self.assertEqual(gt.evaluate_cell({"id": "s2", "check": {"kind": "env_switch", "name": "DM_DEF_ON", "default_on_patterns": ["default 1"]}}, ctx)["state"], "done")
            self.assertEqual(
                gt.evaluate_cell(
                    {"id": "s3", "check": {"kind": "env_switch", "name": "DM_RETIRED", "retired_is_done": True, "impl_glob": "crates/demo/src/*.rs", "impl_pattern": "pub fn foo"}},
                    ctx,
                )["state"],
                "done",
            )

            # symbol_wired: test exclusion, caller check, absent_c blocker
            self.assertEqual(
                gt.evaluate_cell(
                    {"id": "w1", "check": {"kind": "symbol_wired", "impl_glob": "crates/demo/src/*.rs", "impl_pattern": "pub fn foo", "caller_glob": "engine/gfx/*.c", "caller_pattern": "pn_foo"}},
                    ctx,
                )["state"],
                "done",
            )
            self.assertEqual(
                gt.evaluate_cell(
                    {"id": "w2", "check": {"kind": "symbol_wired", "impl_glob": "crates/demo/src/*.rs", "impl_pattern": "pub fn foo", "absent_c": ["engine/gfx/old.c"]}},
                    ctx,
                )["state"],
                "built",
            )
            self.assertEqual(
                gt.evaluate_cell(
                    {"id": "w3", "check": {"kind": "symbol_wired", "impl_glob": "crates/demo/src/*.rs", "impl_pattern": "only_in_test"}},
                    ctx,
                )["state"],
                "open",
            )

            # path_exists
            self.assertEqual(gt.evaluate_cell({"id": "p1", "check": {"kind": "path_exists", "paths": ["crates/demo/src/lib.rs"]}}, ctx)["state"], "done")
            self.assertEqual(gt.evaluate_cell({"id": "p2", "check": {"kind": "path_exists", "paths": ["crates/demo/src/missing.rs"]}}, ctx)["state"], "open")

            # manual fallback
            m = gt.evaluate_cell({"id": "m1", "state": "built", "desc": "bug"}, ctx)
            self.assertEqual((m["state"], m["source"]), ("built", "manual"))

    def test_time_windows_first_parent_and_diff(self) -> None:
        import os
        import time

        now = int(time.time())

        def commit_at(repo: Path, msg: str, ts: int) -> str:
            env = os.environ.copy()
            env["GIT_AUTHOR_DATE"] = f"{ts} +0000"
            env["GIT_COMMITTER_DATE"] = f"{ts} +0000"
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=env)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", msg], check=True, env=env)
            return subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            out = Path(tmp) / "out" / "index.html"
            prog = Path(tmp) / "progress.toml"
            prog.write_text(
                '[[group]]\nname = "Pass graph"\ncells = [\n'
                '  { id = "L7", desc = "Rule L7", check = { kind = "rg_rule", rule = "PN_RG_RULE_L7_DS_NONE" } },\n'
                '  { id = "bug", state = "open", desc = "Manual bug" },\n'
                "]\n",
                encoding="utf-8",
            )
            rg_abi = repo / "crates" / "rt-rendergraph" / "src" / "abi.rs"
            rg_abi.parent.mkdir(parents=True)
            (repo / "scripts").mkdir(parents=True)
            (repo / "crates" / "rt-rendergraph" / "Cargo.toml").write_text("[package]\nname='rt-rendergraph'\n", encoding="utf-8")
            (repo / "scripts" / "check_crate_layers.py").write_text('LAYERS = {"rt-rendergraph": "runtime"}\n', encoding="utf-8")
            (repo / "scripts" / "c_subsystem_baseline.json").write_text(
                json.dumps({"files": {"engine/gfx/a.c": 200}}), encoding="utf-8"
            )
            rg_abi.write_text(
                "pub const PN_RG_RULE_L7_DS_NONE: u32 = 1 << 0;\n"
                "pub const PN_RG_RULES_DEFAULT: u32 = 0;\n",
                encoding="utf-8",
            )

            init_git_repo(repo)
            rev_48h = commit_at(repo, "48h baseline", now - 48 * 3600)

            # Side branch commit at now - 30h (must be ignored by --first-parent)
            subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "side"], check=True)
            (repo / "scripts" / "c_subsystem_baseline.json").write_text(
                json.dumps({"files": {"engine/gfx/a.c": 999}}), encoding="utf-8"
            )
            rev_side = commit_at(repo, "side branch commit", now - 30 * 3600)
            subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-"], check=True)

            # Mainline commit at now - 10h: L7 wired (built), C=180
            rg_abi.write_text(
                "pub const PN_RG_RULE_L7_DS_NONE: u32 = 1 << 0;\n"
                "pub const PN_RG_RULES_DEFAULT: u32 = 0;\n"
                "pub fn active(m: u32) -> bool { m & PN_RG_RULE_L7_DS_NONE != 0 }\n",
                encoding="utf-8",
            )
            (repo / "scripts" / "c_subsystem_baseline.json").write_text(
                json.dumps({"files": {"engine/gfx/a.c": 180}}), encoding="utf-8"
            )
            rev_10h = commit_at(repo, "l7 built", now - 10 * 3600)

            # Merge side branch at now - 8h (keeping a.c=180), then advance L7 to done at now - 1h
            env_m = os.environ.copy()
            env_m["GIT_AUTHOR_DATE"] = f"{now - 8 * 3600} +0000"
            env_m["GIT_COMMITTER_DATE"] = f"{now - 8 * 3600} +0000"
            subprocess.run(
                ["git", "-C", str(repo), "merge", "-q", "--no-ff", "--strategy=ours", "-m", "merge side", rev_side],
                check=True,
                env=env_m,
            )
            rg_abi.write_text(
                "pub const PN_RG_RULE_L7_DS_NONE: u32 = 1 << 0;\n"
                "pub const PN_RG_RULES_DEFAULT: u32 = 1;\n"
                "pub fn active(m: u32) -> bool { m & PN_RG_RULE_L7_DS_NONE != 0 }\n",
                encoding="utf-8",
            )
            (repo / "scripts" / "c_subsystem_baseline.json").write_text(
                json.dumps({"files": {"engine/gfx/a.c": 150}}), encoding="utf-8"
            )
            commit_at(repo, "l7 default on", now - 3600)

            # Verify --first-parent ignores rev_side for 24h window
            r24, _ = gt.resolve_window_rev(repo, 24 * 3600, now)
            self.assertEqual(r24, rev_48h)
            self.assertNotEqual(r24, rev_side)

            # Verify 6h picks rev_merge (after 10h, before 1h) with L7=built and a.c=180
            tracks = {"done": {"text": "done"}, "track": [], "highlight": [], "open_work": []}
            gt.render(repo, tracks, out, progress_path=prog)
            html_out = out.read_text(encoding="utf-8")
            self.assertIn('class="pmap-window-bar"', html_out)
            self.assertIn('data-cell-key="Pass graph/L7"', html_out)
            self.assertIn('id="pmap-windows-data"', html_out)

            payload = json.loads(
                html_out.split('<script id="pmap-windows-data" type="application/json">', 1)[1].split("</script>", 1)[0]
            )
            wins = payload["windows"]
            self.assertNotIn("zero", wins)
            self.assertFalse(wins["7d"]["available"])
            self.assertTrue(wins["24h"]["available"])
            self.assertEqual(wins["24h"]["base_rev"], rev_48h[:10])
            self.assertEqual(wins["24h"]["feat"]["changes"]["Pass graph/L7"], {"from": "open", "to": "done", "dir": "up"})
            self.assertEqual(wins["24h"]["kpis"]["core_rt"], -50)

            self.assertTrue(wins["6h"]["available"])
            self.assertEqual(wins["6h"]["feat"]["changes"]["Pass graph/L7"], {"from": "built", "to": "done", "dir": "up"})
            self.assertAlmostEqual(wins["6h"]["feat"]["delta_score"], 0.5)
            self.assertEqual(wins["6h"]["kpis"]["core_rt"], -30)
            self.assertNotIn("Pass graph/bug", wins["6h"]["feat"]["changes"])

    def test_load_prs_normalizes_rest_and_graphql_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prs_file = Path(tmp) / "prs.json"
            prs_file.write_text(
                json.dumps(
                    [
                        {
                            "number": 10,
                            "title": "REST PR",
                            "html_url": "https://example.com/10",
                            "user": {"login": "alice"},
                            "base": {"ref": "core-v2"},
                            "head": {"sha": "deadbeef1234"},
                            "draft": False,
                            "created_at": "2026-12-18T10:00:00Z",
                            "updated_at": "2026-12-18T12:00:00Z",
                            "files_truncated": True,
                            "files": [
                                {"filename": "engine/gfx/vk_android/vka_tex.c", "status": "modified", "additions": 10, "deletions": 4},
                                {"filename": "engine/gfx/vk_android/old.c", "status": "removed", "additions": 0, "deletions": 50},
                            ],
                        },
                        {
                            "number": 11,
                            "title": "GraphQL PR",
                            "html_url": "https://example.com/11",
                            "user": {"login": "bob"},
                            "base": {"ref": "core-v2"},
                            "draft": False,
                            "created_at": "2026-12-18T11:00:00Z",
                            "updated_at": "2026-12-18T11:30:00Z",
                            "files": [
                                {"path": "crates/rt-new/Cargo.toml", "changeType": "ADDED", "additions": 8, "deletions": 0},
                            ],
                        },
                        {
                            "number": 12,
                            "title": "No files PR",
                            "html_url": "https://example.com/12",
                            "user": {"login": "carol"},
                            "base": {"ref": "core-v2"},
                            "draft": False,
                            "created_at": "2026-12-18T09:00:00Z",
                            "updated_at": "2026-12-18T09:00:00Z",
                        },
                    ]
                ),
                encoding="utf-8",
            )
            prs, h1 = gt.load_prs(prs_file)
            assert prs is not None
            by_num = {p["number"]: p for p in prs}
            self.assertEqual(by_num[10]["file_count"], 2)
            self.assertEqual(by_num[10]["additions"], 10)
            self.assertEqual(by_num[10]["deletions"], 54)
            self.assertTrue(by_num[10]["files_truncated"])
            self.assertEqual(by_num[10]["head_sha"], "deadbeef1234")
            self.assertEqual(by_num[11]["files"][0]["status"], "added")
            self.assertEqual(by_num[11]["files"][0]["path"], "crates/rt-new/Cargo.toml")
            self.assertEqual(by_num[12]["file_count"], 0)

            # Changing head sha changes prs_hash
            raw = json.loads(prs_file.read_text(encoding="utf-8"))
            raw[0]["head"]["sha"] = "cafebabe5678"
            prs_file.write_text(json.dumps(raw), encoding="utf-8")
            _, h2 = gt.load_prs(prs_file)
            self.assertNotEqual(h1, h2)

    def test_map_prs_to_cells_and_glob_matching(self) -> None:
        self.assertTrue(gt._glob_match("crates/rt-texture/src/format.rs", "crates/rt-texture/src/*.rs"))
        self.assertFalse(gt._glob_match("crates/rt-texture/src/sub/format.rs", "crates/rt-texture/src/*.rs"))
        self.assertTrue(gt._glob_match("crates/rt-texture/src/sub/format.rs", "crates/rt-texture/src/**/*.rs"))

        feat_groups = [
            {
                "name": "Textures",
                "cells": [
                    {
                        "id": "format",
                        "check": {
                            "kind": "symbol_wired",
                            "impl_glob": "crates/rt-texture/src/*.rs",
                            "impl_pattern": "pub fn ",
                            "caller_glob": "engine/gfx/vk_android/*.c",
                            "caller_pattern": "pn_tex_format_plan",
                        },
                    },
                    {
                        "id": "vka-tex",
                        "check": {"kind": "c_retired", "paths": ["engine/gfx/vk_android/vka_tex.c"]},
                    },
                ],
            },
            {
                "name": "Pass graph",
                "cells": [
                    {"id": "B1", "check": {"kind": "rg_rule", "rule": "PN_RG_RULE_B1_UB_BARRIER"}},
                ],
            },
        ]
        file_groups = gt.build_file_map(
            layers={"rt-texture": "runtime", "rt-nvn": "backend"},
            present_crates={"rt-texture"},
            c_files_map={"engine/gfx/vk_android/vka_tex.c": 100, "engine/gfx/vk_android/vka_other.c": 50},
            ceiling_exceptions=[],
            fn_per_file={},
            kl_per_file={},
        )
        prs = [
            {
                "number": 102,
                "title": "Tex fix",
                "html_url": "https://example.com/102",
                "author": "g0giberry",
                "base": "core-v2",
                "draft": False,
                "file_count": 3,
                "files_truncated": False,
                "additions": 20,
                "deletions": 10,
                "files": [
                    {"path": "crates/rt-texture/src/format.rs", "status": "modified", "additions": 10, "deletions": 2},
                    {"path": "crates/rt-texture/tests/format_tests.rs", "status": "modified", "additions": 5, "deletions": 0},
                    {"path": "engine/gfx/vk_android/vka_other.c", "status": "removed", "additions": 5, "deletions": 8},
                ],
            },
            {
                "number": 103,
                "title": "Add rt-nvn crate",
                "html_url": "https://example.com/103",
                "author": "alice",
                "base": "core-v2",
                "draft": False,
                "file_count": 1,
                "files_truncated": False,
                "additions": 15,
                "deletions": 0,
                "files": [
                    {"path": "crates/rt-nvn/Cargo.toml", "status": "added", "additions": 15, "deletions": 0},
                ],
            },
            {
                "number": 99,
                "title": "Non-core-v2 PR",
                "html_url": "https://example.com/99",
                "author": "bob",
                "base": "dev",
                "draft": False,
                "file_count": 1,
                "files_truncated": False,
                "additions": 50,
                "deletions": 50,
                "files": [
                    {"path": "engine/gfx/vk_android/vka_tex.c", "status": "modified", "additions": 50, "deletions": 50},
                ],
            },
        ]
        mapped = gt.map_prs_to_cells(prs, feat_groups, file_groups)
        self.assertEqual(mapped["core_prs"], [102, 103])
        # Feature map matches impl_glob (ignoring caller_glob) and ignores tests
        self.assertIn("Textures/format", mapped["feat"])
        self.assertEqual(mapped["feat"]["Textures/format"][0]["files"], ["crates/rt-texture/src/format.rs"])
        # Non-core-v2 PR #99 excluded
        self.assertNotIn("Textures/vka-tex", mapped["feat"])
        self.assertNotIn("Vulkan replay (vk_android)/vka_tex.c", mapped["files"])
        # File map detects retired C file and added crate
        other_hit = mapped["files"]["Vulkan replay (vk_android)/vka_other.c"][0]
        self.assertTrue(other_hit["retires"])
        nvn_hit = mapped["files"]["Rust crates (LAYERS)/rt-nvn"][0]
        self.assertTrue(nvn_hit["adds_crate"])
        # PR #102 also matches rt-texture crate in file map
        self.assertIn("Rust crates (LAYERS)/rt-texture", mapped["files"])

    def test_release_tag_window_and_pr_overlay_render(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            out = Path(tmp) / "out" / "index.html"
            prog = Path(tmp) / "progress.toml"
            prog.write_text(
                '[[group]]\nname = "Textures"\ncells = [\n'
                '  { id = "vka-tex", desc = "Retire vka_tex.c", check = { kind = "c_retired", paths = ["engine/gfx/vk_android/vka_tex.c"] } },\n'
                "]\n",
                encoding="utf-8",
            )
            (repo / "scripts").mkdir(parents=True)
            (repo / "engine" / "gfx" / "vk_android").mkdir(parents=True)
            (repo / "crates" / "rt-texture" / "src").mkdir(parents=True)
            (repo / "crates" / "rt-texture" / "Cargo.toml").write_text("[package]\nname='rt-texture'\n", encoding="utf-8")
            (repo / "crates" / "rt-texture" / "src" / "lib.rs").write_text("pub fn t() {}\n", encoding="utf-8")
            (repo / "scripts" / "check_crate_layers.py").write_text('LAYERS = {"rt-texture": "runtime"}\n', encoding="utf-8")
            (repo / "scripts" / "c_subsystem_baseline.json").write_text(
                json.dumps({"files": {"engine/gfx/vk_android/vka_tex.c": 300}}), encoding="utf-8"
            )
            (repo / "engine" / "gfx" / "vk_android" / "vka_tex.c").write_text("void t() {}\n", encoding="utf-8")

            init_git_repo(repo)
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "v0.1.5 base"], check=True)
            subprocess.run(["git", "-C", str(repo), "tag", "-a", "core-0.1.5", "-m", "release 0.1.5"], check=True)
            subprocess.run(["git", "-C", str(repo), "tag", "core-0.1.4"], check=True)

            # Advance HEAD after core-0.1.5
            (repo / "scripts" / "c_subsystem_baseline.json").write_text(
                json.dumps({"files": {"engine/gfx/vk_android/vka_tex.c": 220}}), encoding="utf-8"
            )
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "shrink vka_tex"], check=True)

            rel = gt.resolve_latest_release_tag(repo)
            self.assertIsNotNone(rel)
            assert rel is not None
            self.assertEqual(rel[0], "core-0.1.5")
            self.assertEqual(rel[2], 1)

            prs_file = Path(tmp) / "prs.json"
            prs_file.write_text(
                json.dumps(
                    [
                        {
                            "number": 102,
                            "title": "Tex <xss>",
                            "html_url": "https://github.com/davdxpx/peanuts-native/pull/102",
                            "user": {"login": "g0giberry"},
                            "base": {"ref": "core-v2"},
                            "draft": False,
                            "created_at": "2026-12-20T10:00:00Z",
                            "updated_at": "2026-12-20T12:00:00Z",
                            "files": [
                                {"filename": "engine/gfx/vk_android/vka_tex.c", "status": "modified", "additions": 11, "deletions": 16},
                                {"filename": "engine/gfx/vk_android/<evil>.c", "status": "added", "additions": 5, "deletions": 0},
                            ],
                        }
                    ]
                ),
                encoding="utf-8",
            )
            tracks = {"done": {"text": "done"}, "track": [], "highlight": [], "open_work": []}
            gt.render(repo, tracks, out, prs_path=prs_file, progress_path=prog)
            html_out = out.read_text(encoding="utf-8")

            self.assertIn("Since core-0.1.5", html_out)
            self.assertIn("In PRs (1)", html_out)
            self.assertIn("Show on map", html_out)
            self.assertIn("Affected files (2)", html_out)
            self.assertIn("has-pr", html_out)
            self.assertIn('data-prs="102"', html_out)
            self.assertIn("engine/gfx/vk_android/&lt;evil&gt;.c", html_out)
            self.assertNotIn("<evil>.c", html_out.split('<script id="pmap-prs-data"', 1)[0])

            win_payload = json.loads(
                html_out.split('<script id="pmap-windows-data" type="application/json">', 1)[1].split("</script>", 1)[0]
            )
            self.assertTrue(win_payload["windows"]["release"]["available"])
            self.assertEqual(win_payload["windows"]["release"]["tag"], "core-0.1.5")
            self.assertEqual(win_payload["windows"]["release"]["commits"], 1)
            self.assertEqual(win_payload["windows"]["release"]["kpis"]["core_rt"], -80)

            pr_payload = json.loads(
                html_out.split('<script id="pmap-prs-data" type="application/json">', 1)[1].split("</script>", 1)[0]
            )
            self.assertEqual(pr_payload["core_prs"], [102])
            self.assertIn("Textures/vka-tex", pr_payload["feat"])
            self.assertIn("Vulkan replay (vk_android)/vka_tex.c", pr_payload["files"])


if __name__ == "__main__":
    unittest.main()
