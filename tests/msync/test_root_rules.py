"""ROOT_RULES (Stephen, 15 Dec 2026, spec 2026-12-15-marcosynegy-desktop-only.md): MarcoSynegy is the desktop's.
Only its shadow/analysis code goes to the other PCs, one way; the desktop's vault keeps the whole root; the desktop
publishes its holdings, and clean-root on the other PCs removes only what the desktop holds byte for byte."""
import gzip
import json
import os
import time
from datetime import datetime
from pathlib import Path

from machine_sync.clean_root import clean_root, holdings_path, read_holdings
from machine_sync.data_files import data_files, hash_file
from machine_sync.data_sync import load_state, read_note, read_peer_notes, sync_data
from machine_sync.settings import ROOT_RULES, Settings
from machine_sync.status import render
from machine_sync.data_sync import ImportResult
from msync.helpers import TempDirCase, clone, commit, make_origin, run, syncthing

MS = "MarcoSynegy"
SHARED = ["shadow/run_day.py", "shadow/legs/gr.json", "analysis/cfg/a.YAML", "analysis/b.toml", "shadow/x.cfg"]
NOT_SHARED = ["shadow/NOTES.md", "shadow/out.csv", "data/jpmaqs/x.parquet", "data_staging/raw.zip", "notes/a.md",
              "README.md", "fxmgt/src/build.py", "analysis/plot.png"]


class RootRulesCase(TempDirCase):
    def setUp(self) -> None:
        super().setUp()
        self.clock = time.time() + 1000  # every file written below is older than STABLE_S at these times
        self.desk, self.lap = self.pcs()

    def pcs(self, rules: dict | None = None) -> tuple[Settings, Settings]:
        kw = {} if rules is None else {"root_rules": rules}
        return tuple(Settings(home=self.tmp / m, machine=m, repos=(), plain_roots={MS: []}, **kw)
                     for m in ("desktop", "laptop"))

    def tick(self) -> float:
        self.clock += 61
        return self.clock

    def write(self, cfg, rel: str, text: str, age: float = 600) -> Path:
        p = cfg.home / MS / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text.encode())
        os.utime(p, (self.clock - age, self.clock - age))
        return p

    def has(self, cfg, rel: str) -> bool:
        return (cfg.home / MS / rel).exists()

    def read(self, cfg, rel: str) -> str:
        return (cfg.home / MS / rel).read_text()

    def pc_run(self, cfg):
        return sync_data(cfg, load_state(cfg), read_peer_notes(cfg), self.tick())

    def exchange(self) -> None:
        syncthing(self.desk, self.lap)
        syncthing(self.lap, self.desk)

    def cycle(self, first=None, second=None) -> None:
        first, second = first or self.desk, second or self.lap
        for cfg in (first, second, first, second):
            self.pc_run(cfg)
            self.exchange()


class ShareTest(RootRulesCase):
    def test_rule_table(self) -> None:
        self.assertEqual(ROOT_RULES[MS]["writer"], "desktop")
        self.assertEqual(set(ROOT_RULES[MS]["share"]), {"shadow/", "analysis/"})

    def test_only_shadow_and_analysis_code_is_sync_data(self) -> None:
        for rel in SHARED + NOT_SHARED + ["JPMQS.txt", "shadow/__pycache__/a.cpython-312.pyc", "shadow/.git/config",
                                          ".venv/Lib/site.py"]:
            self.write(self.desk, rel, f"x {rel}")
        self.assertEqual(sorted(data_files(self.desk, shared_only=True)), sorted(f"{MS}/{r}" for r in SHARED))
        # the old rules (the vault, the holdings) still see the whole root
        self.assertEqual(sorted(data_files(self.desk)), sorted(f"{MS}/{r}" for r in SHARED + NOT_SHARED))
        self.cycle()
        for rel in SHARED:
            self.assertEqual(self.read(self.lap, rel), f"x {rel}", rel)
        for rel in NOT_SHARED + ["JPMQS.txt"]:
            self.assertFalse(self.has(self.lap, rel), rel)
        self.assertEqual(sorted(read_note(self.desk, "desktop")["files"]), sorted(f"{MS}/{r}" for r in SHARED))

    def test_roots_without_a_rule_sync_as_before(self) -> None:
        self.desk, self.lap = self.pcs(rules={})
        self.write(self.desk, "data/x.csv", "1")
        self.cycle()
        self.assertEqual(self.read(self.lap, "data/x.csv"), "1")


class LeaveSyncSetTest(RootRulesCase):
    def test_paths_leaving_the_sync_set_are_never_deleted_either_order(self) -> None:
        old_desk, old_lap = self.pcs(rules={})
        for rel in ("data/x.csv", "notes/n.md", "shadow/a.py"):
            self.write(old_desk, rel, f"v1 {rel}")
        self.cycle(old_desk, old_lap)
        self.assertEqual(self.read(old_lap, "data/x.csv"), "v1 data/x.csv")
        # the desktop updates first; the laptop still runs the old tool for a while
        self.pc_run(self.desk)
        self.exchange()
        self.pc_run(old_lap)
        self.exchange()
        for cfg in (self.desk, self.lap):
            self.assertTrue(self.has(cfg, "data/x.csv"))
            self.assertTrue(self.has(cfg, "notes/n.md"))
        note = read_note(self.desk, "desktop")["files"]
        self.assertEqual(sorted(note), [f"{MS}/shadow/a.py"])  # forgotten, not a deletion
        # then the laptop updates, and its copies are removed by hand (clean-root): nothing reaches the desktop
        self.cycle()
        (self.lap.home / MS / "data" / "x.csv").unlink()
        (self.lap.home / MS / "notes" / "n.md").unlink()
        self.cycle(self.lap, self.desk)
        self.assertEqual(self.read(self.desk, "data/x.csv"), "v1 data/x.csv")
        self.assertEqual(self.read(self.desk, "notes/n.md"), "v1 notes/n.md")
        for m, cfg in (("desktop", self.desk), ("laptop", self.lap)):
            self.assertFalse(any(e[4] for e in read_note(cfg, m)["files"].values()), m)
        self.assertFalse((self.desk.sync_dir / "backup").exists())

    def test_an_old_tool_deleting_there_never_reaches_the_writer(self) -> None:
        old_desk, old_lap = self.pcs(rules={})
        self.write(old_desk, "data/x.csv", "v1")
        self.cycle(old_desk, old_lap)
        (old_lap.home / MS / "data" / "x.csv").unlink()
        for _ in range(2):  # missing on two runs: the old laptop records the deletion
            self.pc_run(old_lap)
        self.exchange()
        self.assertTrue(read_note(old_lap, "laptop")["files"][f"{MS}/data/x.csv"][4])
        self.pc_run(self.desk)
        self.assertEqual(self.read(self.desk, "data/x.csv"), "v1")


class OneWayTest(RootRulesCase):
    def setUp(self) -> None:
        super().setUp()
        self.write(self.desk, "shadow/a.py", "v1")
        self.cycle()
        self.assertEqual(self.read(self.lap, "shadow/a.py"), "v1")

    def test_laptop_edit_is_not_sent_and_the_desktops_next_version_replaces_it(self) -> None:
        self.write(self.lap, "shadow/a.py", "laptop edit")
        self.write(self.lap, "shadow/new.py", "laptop new")
        self.pc_run(self.lap)
        state = load_state(self.lap)
        self.assertEqual(sorted(state["held_local"]), [f"{MS}/shadow/a.py", f"{MS}/shadow/new.py"])
        note = read_note(self.lap, "laptop")["files"]
        self.assertEqual(note[f"{MS}/shadow/a.py"][0], hash_file(self.desk.home / MS / "shadow" / "a.py"))
        self.assertNotIn(f"{MS}/shadow/new.py", note)
        self.assertFalse((self.lap.own_outbox / MS).exists())
        text = render(self.lap, datetime.now(), [], ImportResult(), state, {}, [], [])
        self.assertIn("2 local changes under MarcoSynegy not sent", text)
        self.exchange()
        self.cycle()
        self.assertEqual(self.read(self.desk, "shadow/a.py"), "v1")
        self.assertFalse(self.has(self.desk, "shadow/new.py"))
        self.assertEqual(self.read(self.lap, "shadow/a.py"), "laptop edit")  # kept until the desktop's next version
        # the desktop's new version still arrives; the laptop's edit is backed up
        self.clock += 600
        self.write(self.desk, "shadow/a.py", "v2")
        self.cycle()
        self.assertEqual(self.read(self.lap, "shadow/a.py"), "v2")
        self.assertEqual(self.read(self.desk, "shadow/a.py"), "v2")
        backups = [p.read_text() for p in (self.lap.sync_dir / "backup").rglob("a*.py")]
        self.assertEqual(backups, ["laptop edit"])
        self.assertNotIn(f"{MS}/shadow/a.py", load_state(self.lap)["held_local"])

    def test_laptop_deletion_is_not_sent_and_the_file_comes_back(self) -> None:
        (self.lap.home / MS / "shadow" / "a.py").unlink()
        for _ in range(3):
            self.pc_run(self.lap)
        self.exchange()
        self.cycle(self.desk, self.lap)
        self.assertEqual(self.read(self.desk, "shadow/a.py"), "v1")
        self.assertEqual(self.read(self.lap, "shadow/a.py"), "v1")
        self.assertFalse(any(e[4] for e in read_note(self.lap, "laptop")["files"].values()))

    def test_a_version_the_laptop_made_before_the_rule_is_never_sent_or_taken(self) -> None:
        _, old_lap = self.pcs(rules={})
        self.write(old_lap, "shadow/a.py", "made on the laptop before the rule")
        self.pc_run(old_lap)  # the old tool: a version of the laptop's own, staged in its outbox
        self.assertTrue((self.lap.own_outbox / MS / "shadow" / "a.py").exists())
        self.exchange()
        self.pc_run(self.desk)
        self.assertEqual(self.read(self.desk, "shadow/a.py"), "v1")  # the writer never takes it
        self.pc_run(self.lap)  # the new tool: no longer staged
        self.assertFalse((self.lap.own_outbox / MS / "shadow" / "a.py").exists())

    def test_desktop_deletion_still_reaches_the_laptop(self) -> None:
        (self.desk.home / MS / "shadow" / "a.py").unlink()
        self.cycle()
        self.cycle()
        self.assertFalse(self.has(self.lap, "shadow/a.py"))


class VaultTest(RootRulesCase):
    def test_vault_on_the_writer_keeps_the_whole_root(self) -> None:
        from machine_sync.vault import init_vault
        from machine_sync.vault_backup import backup

        for rel in SHARED + NOT_SHARED + ["JPMQS.txt"]:
            self.write(self.desk, rel, f"x {rel}")
        drive = self.tmp / "drive"
        drive.mkdir()
        vault = init_vault(drive, pack_target=1 << 20, min_free=0)
        res = backup(self.desk, vault, now=self.tick())
        self.assertTrue(res.complete, res.error)
        self.assertEqual(sorted(vault.latest("desktop")["files"]), sorted(f"{MS}/{r}" for r in SHARED + NOT_SHARED))


class HoldingsTest(RootRulesCase):
    def test_writer_publishes_its_holdings_and_the_others_do_not(self) -> None:
        for rel in SHARED + NOT_SHARED + ["JPMQS.txt", ".env", "data/fetch.log"]:
            self.write(self.desk, rel, f"x {rel}")
        self.pc_run(self.desk)
        doc = read_holdings(self.desk, "desktop", MS)
        self.assertEqual(doc["machine"], "desktop")
        self.assertAlmostEqual(doc["written"], self.clock)
        want = {f"{MS}/{r}" for r in SHARED + NOT_SHARED} | {f"{MS}/data/fetch.log"}  # VAULT_ALSO kept too
        self.assertEqual(set(doc["files"]), want)
        p = self.desk.home / MS / "data" / "jpmaqs" / "x.parquet"
        self.assertEqual(doc["files"][f"{MS}/data/jpmaqs/x.parquet"], [p.stat().st_size, hash_file(p)])
        with gzip.open(holdings_path(self.desk, "desktop", MS), "rt") as f:
            self.assertNotIn("JPMQS", f.read())
        self.write(self.lap, "data/y.csv", "y")
        self.pc_run(self.lap)
        self.assertFalse(holdings_path(self.lap, "laptop", MS).exists())
        # a change is published at the next refresh; an unchanged root is not rewritten every run
        before = holdings_path(self.desk, "desktop", MS).stat().st_mtime_ns
        self.pc_run(self.desk)
        self.assertEqual(holdings_path(self.desk, "desktop", MS).stat().st_mtime_ns, before)
        self.write(self.desk, "data/new.csv", "n")
        self.clock += 3600
        self.pc_run(self.desk)
        self.assertIn(f"{MS}/data/new.csv", read_holdings(self.desk, "desktop", MS)["files"])


class CleanRootCase(RootRulesCase):
    def setUp(self) -> None:
        super().setUp()
        same = ["data/same.csv", "data/deep/a/b.parquet", "notes/same.md", "README.md"]
        for rel in same + SHARED:
            self.write(self.desk, rel, f"same {rel}")
            self.write(self.lap, rel, f"same {rel}")
        self.write(self.desk, "data/diff.csv", "desktop")
        self.write(self.lap, "data/diff.csv", "laptop's own")
        self.write(self.lap, "data/only_here.csv", "only here")
        self.write(self.desk, "JPMQS.txt", "key")
        self.write(self.lap, "JPMQS.txt", "key")
        self.write(self.lap, ".venv/Lib/site.py", "venv")
        self.write(self.lap, "tools/__pycache__/t.cpython-312.pyc", "pyc")
        self.write(self.lap, "pkg/x.egg-info/PKG-INFO", "egg")
        (self.lap.home / MS / "empty" / "inner").mkdir(parents=True)
        # nested repos: clean and pushed; with an unpushed commit; with an uncommitted change
        for name in ("clean", "unpushed", "dirty"):
            clone(make_origin(self.tmp, name), self.lap.home / MS / "repos" / name)
        commit(self.lap.home / MS / "repos" / "unpushed", "b.txt", "not pushed")
        (self.lap.home / MS / "repos" / "dirty" / "README.md").write_text("edited")
        self.pc_run(self.desk)
        syncthing(self.desk, self.lap)
        self.lap_files_before = self.all_files(self.lap)

    def all_files(self, cfg) -> set[str]:
        root = cfg.home / MS
        return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


class CleanRootTest(CleanRootCase):
    def test_refused_on_the_writer(self) -> None:
        code, lines = clean_root(self.desk, MS, apply=True, now=self.clock)
        self.assertEqual(code, 1)
        self.assertIn("writer", lines[0])
        self.assertTrue(self.has(self.desk, "data/same.csv"))

    def test_refused_without_the_rule(self) -> None:
        _, lap = self.pcs(rules={})
        code, lines = clean_root(lap, MS, apply=True, now=self.clock)
        self.assertEqual(code, 1)
        self.assertEqual(self.all_files(self.lap), self.lap_files_before)

    def test_refused_with_a_stale_or_missing_manifest(self) -> None:
        code, lines = clean_root(self.lap, MS, apply=True, now=self.clock + 4 * 3600)  # not confirmed for 4 h
        self.assertEqual(code, 1)
        self.assertIn("last confirmed its holdings 4.0 h ago", lines[0])
        holdings_path(self.lap, "desktop", MS).unlink()
        code, lines = clean_root(self.lap, MS, apply=True, now=self.clock)
        self.assertEqual(code, 1)
        self.assertIn("no holdings manifest", lines[0])
        self.assertEqual(self.all_files(self.lap), self.lap_files_before)

    def test_dry_run_deletes_nothing(self) -> None:
        code, lines = clean_root(self.lap, MS, apply=False, now=self.clock)
        self.assertEqual(code, 0, lines)
        self.assertEqual(self.all_files(self.lap), self.lap_files_before)
        self.assertTrue((self.lap.home / MS / "empty" / "inner").is_dir())
        self.assertIn("would remove 4 files", "\n".join(lines))
        text = "\n".join(lines)
        self.assertIn("dry run", text)
        self.assertIn(f"{MS}/data", text)
        self.assertTrue(list(self.lap.sync_dir.glob(f"clean_root_{MS}_*.txt")))

    def test_apply_removes_only_what_the_writer_holds(self) -> None:
        code, lines = clean_root(self.lap, MS, apply=True, now=self.clock)
        self.assertEqual(code, 0, lines)
        left = self.all_files(self.lap)
        for rel in ("data/same.csv", "data/deep/a/b.parquet", "notes/same.md", "README.md"):
            self.assertNotIn(rel, left)
        for rel in SHARED + ["data/diff.csv", "data/only_here.csv", "JPMQS.txt"]:
            self.assertIn(rel, left)
        self.assertEqual(self.read(self.lap, "data/diff.csv"), "laptop's own")
        for folder in (".venv", "tools/__pycache__", "pkg/x.egg-info", "repos/clean", "empty", "data/deep", "notes"):
            self.assertFalse((self.lap.home / MS / folder).exists(), folder)
        for folder in ("repos/unpushed/.git", "repos/dirty/.git"):
            self.assertTrue((self.lap.home / MS / folder).is_dir(), folder)
        self.assertEqual(run(self.lap.home / MS / "repos" / "unpushed", "log", "-1", "--format=%s"), "change b.txt")
        report = (self.lap.sync_dir / f"clean_root_{MS}_{datetime.fromtimestamp(self.clock):%Y-%m-%d}.txt").read_text()
        for rel, why in (("data/diff.csv", "differs"), ("data/only_here.csv", "not on the writer"),
                         ("JPMQS.txt", "secret"), ("repos/unpushed/", "not pushed"), ("repos/dirty/", "uncommitted")):
            line = next(ln for ln in report.splitlines() if ln.startswith(f"{MS}/{rel}\t"))
            self.assertIn(why, line)
        self.assertNotIn("shadow", report)  # shared files are not even listed
        # the next sync runs send no deletion
        self.cycle(self.lap, self.desk)
        self.assertTrue(self.has(self.desk, "data/same.csv"))
        self.assertFalse(any(e[4] for e in read_note(self.lap, "laptop")["files"].values()))

    def test_a_repo_whose_ignored_files_the_writer_lacks_is_kept(self) -> None:
        repo = self.lap.home / MS / "repos" / "clean"
        (repo / "data").mkdir()
        (repo / "data" / "unique.csv").write_text("only on the laptop")  # ignored by the repo's .gitignore
        code, lines = clean_root(self.lap, MS, apply=True, now=self.clock)
        self.assertEqual(code, 0, lines)
        self.assertTrue((repo / "data" / "unique.csv").exists())
        self.assertTrue((repo / ".git").is_dir())

    def test_a_clean_repo_holding_shared_files_is_kept(self) -> None:
        shadow = self.lap.home / MS / "shadow"
        run(shadow, "init", "-b", "main")
        code, lines = clean_root(self.lap, MS, apply=True, now=self.clock)
        self.assertEqual(code, 0, lines)
        for rel in SHARED:
            if rel.startswith("shadow/"):
                self.assertTrue(self.has(self.lap, rel), rel)


class ReviewFixesTest(CleanRootCase):
    """The review of 7da0e82 (15 Dec 2026): five findings, one test each (or more)."""

    def apply(self, **kw):
        code, lines = clean_root(self.lap, MS, apply=True, now=self.clock, **kw)
        self.assertEqual(code, 0, lines)
        return lines

    # 1. unpushed work outside branches, linked worktrees, stashes
    def test_repos_with_work_only_in_a_tag_a_detached_head_a_worktree_or_a_stash_are_kept(self) -> None:
        repos = self.lap.home / MS / "repos"
        tagged, detached, linked, stashed = (clone(make_origin(self.tmp, n), repos / n)
                                             for n in ("tagged", "detached", "linked", "stashed"))
        run(tagged, "checkout", "--detach")
        commit(tagged, "t.txt", "tag only")
        run(tagged, "tag", "keep-me")
        run(tagged, "checkout", "main")
        run(detached, "checkout", "--detach")
        commit(detached, "d.txt", "detached only")
        run(linked, "worktree", "add", str(self.tmp / "elsewhere_wt"), "-b", "side")
        (stashed / "README.md").write_text("stash me")
        run(stashed, "stash")
        self.apply()
        for repo in (tagged, detached, linked, stashed):
            self.assertTrue((repo / ".git").is_dir(), repo.name)
        report = next(self.lap.sync_dir.glob(f"clean_root_{MS}_*.txt")).read_text()
        self.assertIn("repos/linked/\t", report)
        self.assertIn("linked worktrees", report)
        self.assertFalse((repos / "clean").exists())

    # 2. the writer confirms its holdings every refresh; files are hashed again right before deletion
    def test_the_writer_confirms_unchanged_holdings_every_refresh(self) -> None:
        first = read_holdings(self.desk, "desktop", MS)
        self.clock += 3600
        self.pc_run(self.desk)
        again = read_holdings(self.desk, "desktop", MS)
        self.assertEqual(again["files"], first["files"])
        self.assertGreater(again["checked_utc"], first["checked_utc"] + 3000)

    def test_a_file_changed_after_planning_is_kept(self) -> None:
        from unittest import mock

        from machine_sync import clean_root as cr

        plan_clean = cr.plan_clean

        def plan_then_edit(*args):
            plan = plan_clean(*args)
            self.write(self.lap, "data/same.csv", "edited after the plan")
            return plan

        with mock.patch.object(cr, "plan_clean", plan_then_edit):
            self.apply()
        self.assertEqual(self.read(self.lap, "data/same.csv"), "edited after the plan")
        self.assertFalse(self.has(self.lap, "notes/same.md"))
        report = next(self.lap.sync_dir.glob(f"clean_root_{MS}_*.txt")).read_text()
        self.assertIn(f"{MS}/data/same.csv\t", report)
        self.assertIn("changed since planning", report)

    # 3. the holdings refresh has a budget, saves its cache as it goes, never publishes half a manifest
    def test_a_refresh_over_budget_keeps_the_old_manifest_and_goes_on_next_run(self) -> None:
        from machine_sync.clean_root import publish_holdings

        before = holdings_path(self.desk, "desktop", MS).read_bytes()
        for i in range(5):
            self.write(self.desk, f"data/more/{i}.csv", f"more {i}")
        self.clock += 3600
        lines = publish_holdings(self.desk, self.clock, budget_s=0)  # stops after one file
        self.assertIn("budget", lines[-1])
        self.assertEqual(holdings_path(self.desk, "desktop", MS).read_bytes(), before)
        for _ in range(5):
            if not publish_holdings(self.desk, self.clock, budget_s=0):
                break
        self.assertEqual(sorted(r for r in read_holdings(self.desk, "desktop", MS)["files"] if "/more/" in r),
                         [f"{MS}/data/more/{i}.csv" for i in range(5)])

    def test_a_refresh_killed_midway_keeps_what_it_hashed(self) -> None:
        from unittest import mock

        from machine_sync import clean_root as cr

        for i in range(5):
            self.write(self.desk, f"data/more/{i}.csv", f"more {i}")
        cache = self.desk.sync_dir / f"holdings_{MS}.json"
        cache.unlink()  # a first pass
        holdings_path(self.desk, "desktop", MS).unlink()
        calls = {"n": 0}

        def dies_on_the_fourth(path):
            calls["n"] += 1
            if calls["n"] == 4:
                raise KeyboardInterrupt("the task's time limit")
            return hash_file(path)

        with mock.patch.object(cr, "hash_file", dies_on_the_fourth), \
                mock.patch.object(cr, "HOLDINGS_CHECKPOINT_FILES", 1):
            with self.assertRaises(KeyboardInterrupt):
                cr.publish_holdings(self.desk, self.clock + 3600)
        self.assertEqual(len(json.loads(cache.read_text())["files"]), 3)
        self.assertFalse(holdings_path(self.desk, "desktop", MS).exists())  # never half a manifest

    # 5. the run lock only for the deletions, the plan checked again under it
    def test_the_plan_runs_without_the_lock_and_apply_waits_for_it(self) -> None:
        from machine_sync import runlock

        self.assertTrue(runlock.acquire(self.lap.sync_dir))
        try:
            code, lines = clean_root(self.lap, MS, apply=False, now=self.clock)
            self.assertEqual(code, 0, lines)
            code, lines = clean_root(self.lap, MS, apply=True, now=self.clock, lock_wait_s=0)
            self.assertEqual(code, 1)
            self.assertIn("run lock", lines[0])
        finally:
            runlock.release(self.lap.sync_dir)
        self.assertEqual(self.all_files(self.lap), self.lap_files_before)

    def test_a_manifest_gone_stale_while_planning_stops_the_deletions(self) -> None:
        from unittest import mock

        from machine_sync import clean_root as cr

        plan_clean = cr.plan_clean

        def plan_then_age(*args):
            plan = plan_clean(*args)
            path = holdings_path(self.lap, "desktop", MS)
            doc = read_holdings(self.lap, "desktop", MS)
            doc["checked_utc"] -= 10 * 3600
            with gzip.open(path, "wt", encoding="utf-8") as f:
                json.dump(doc, f)
            return plan

        with mock.patch.object(cr, "plan_clean", plan_then_age):
            code, lines = clean_root(self.lap, MS, apply=True, now=self.clock)
        self.assertEqual(code, 1)
        self.assertIn("before deleting anything", lines[0])
        self.assertEqual(self.all_files(self.lap), self.lap_files_before)


class StuckSharedTest(RootRulesCase):
    # 4. a shared file whose newest version a non-writer made before the rule
    def test_the_writer_restamps_it_so_it_reaches_the_other_pcs(self) -> None:
        old_desk, old_lap = self.pcs(rules={})
        self.write(old_lap, "shadow/b.py", "made on the laptop before the rule")
        self.cycle(old_lap, old_desk)
        self.assertEqual(read_note(old_desk, "desktop")["files"][f"{MS}/shadow/b.py"][2], "laptop")
        (self.lap.home / MS / "shadow" / "b.py").unlink()  # the laptop loses its copy after the update
        self.cycle()
        self.assertEqual(read_note(self.desk, "desktop")["files"][f"{MS}/shadow/b.py"][2], "desktop")
        self.assertEqual(self.read(self.lap, "shadow/b.py"), "made on the laptop before the rule")
        self.assertEqual(self.read(self.desk, "shadow/b.py"), "made on the laptop before the rule")


if __name__ == "__main__":
    import unittest

    unittest.main()
