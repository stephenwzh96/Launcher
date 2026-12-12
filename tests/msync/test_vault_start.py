"""The sync's automatic start of a vault backup (never raises into or delays the run), the status line, and the
`vault` commands, all on temp folders as "drives"."""
import json
import os
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from machine_sync import __main__ as cli
from machine_sync import runner, vault_backup
from machine_sync import vault as vault_mod
from machine_sync.settings import VAULT_EVERY_H, Settings
from machine_sync.vault import init_vault
from machine_sync.vault_backup import backup_command, maybe_start, read_record, status_line, update_record
from msync.helpers import TempDirCase, two_pcs


class StartTest(TempDirCase):
    def setUp(self) -> None:
        super().setUp()
        self.cfg = Settings(home=self.tmp / "pc", machine="desktop", repos=(), plain_roots={"Data": []})
        self.drive = self.tmp / "drive"
        self.drive.mkdir()
        self.vault = init_vault(self.drive, min_free=0)
        self.spawned: list[tuple[list[str], str]] = []
        self.now = time.time()

    def spawn(self, cmd, cwd) -> None:
        self.spawned.append((cmd, cwd))

    def start(self, spawn=None):
        return maybe_start(self.cfg, self.now, spawn=spawn or self.spawn)

    def test_a_pc_without_a_vault_record_starts_nothing(self) -> None:
        with mock.patch.object(vault_mod, "drive_roots", side_effect=AssertionError("a drive was looked at")):
            self.assertIsNone(self.start())
            update_record(self.cfg, id=self.vault.id)
            self.start()  # nor does a PC with one: the started process looks for the drive
        self.assertEqual(len(self.spawned), 1)

    def test_starts_when_due_in_machinesync_and_not_again_while_one_may_be_running(self) -> None:
        update_record(self.cfg, id=self.vault.id)
        self.assertIn("started", self.start())
        cmd, cwd = self.spawned[0]
        self.assertEqual(cmd[-6:], ["vault", "backup", "--budget-min", "20", "--quiet", "--background"])
        self.assertEqual(cwd, str(self.cfg.sync_dir))  # never the tool's folder, which the self-update renames
        self.now += 60
        self.assertIsNone(self.start())  # just started: the next try waits VAULT_RETRY_MIN
        self.assertEqual(len(self.spawned), 1)

    def test_not_started_when_the_last_backup_is_recent(self) -> None:
        update_record(self.cfg, id=self.vault.id, last_backup=self.now - (VAULT_EVERY_H - 1) * 3600)
        self.assertIsNone(self.start())
        update_record(self.cfg, last_backup=self.now - (VAULT_EVERY_H + 1) * 3600)
        self.assertIsNotNone(self.start())

    def test_a_failing_start_is_only_reported(self) -> None:
        update_record(self.cfg, id=self.vault.id)

        def broken(cmd, cwd):
            raise OSError("cannot start")

        self.assertIn("could not start", self.start(spawn=broken))
        (self.cfg.sync_dir / "vault.json").write_text("[not a dict]")
        self.assertIsNone(self.start())

    def test_the_backup_breaks_away_from_the_tasks_job_or_runs_inside_it(self) -> None:
        calls = []

        def popen(cmd, creationflags=0, **kw):
            calls.append(creationflags)
            if creationflags & vault_backup.BREAKAWAY:
                raise PermissionError(5, "Access is denied")
            return mock.Mock()

        with mock.patch.object(vault_backup.subprocess, "Popen", popen), \
                mock.patch.object(vault_backup.sys, "platform", "win32"):
            vault_backup._spawn(["x"], str(self.tmp))
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0] & vault_backup.BREAKAWAY)
        self.assertFalse(calls[1] & vault_backup.BREAKAWAY)
        for flags in calls:
            self.assertEqual(flags & 0x208, 0x208)  # detached, its own process group
            self.assertTrue(flags & vault_backup.BELOW_NORMAL)

    def test_the_started_command_runs_this_copy_of_the_tool_from_machinesync(self) -> None:
        probe = backup_command()[:5] + ["selftest"]  # the same start-up, a harmless command
        self.cfg.sync_dir.mkdir(parents=True)
        done = subprocess.run(probe, cwd=self.cfg.sync_dir, capture_output=True, text=True, timeout=300)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_the_started_backup_ends_quietly_when_the_vault_is_absent_locked_or_broken(self) -> None:
        def child() -> int:
            ns = mock.Mock(vcmd="backup", vault=None, budget_min=20, quiet=True, background=False)
            return vault_backup.vault_main(ns, self.cfg, lambda _line: None, roots=[self.drive])

        update_record(self.cfg, id=self.vault.id)
        with mock.patch.object(vault_backup, "find_vault", return_value=None):
            self.assertEqual(child(), 1)
        self.assertIn("no vault drive", read_record(self.cfg)["last_error"])
        self.vault.lock("laptop")
        self.assertEqual(child(), 1)
        self.assertIn("in use", read_record(self.cfg)["last_error"])
        self.vault.unlock()
        (self.vault.path / "VAULT.json").write_text("garbage")
        self.assertEqual(child(), 1)

    def test_status_line_warns_when_no_backup_for_a_week(self) -> None:
        self.assertIsNone(status_line(self.cfg, self.now))
        update_record(self.cfg, id=self.vault.id, set_up=self.now)
        self.assertNotIn("WARNING", status_line(self.cfg, self.now))  # just set up
        self.assertIn("WARNING", status_line(self.cfg, self.now + 8 * 86400))  # and never completed
        update_record(self.cfg, id=self.vault.id, last_backup=self.now - 3600, last_files=12, last_new_objects=3,
                      last_new_bytes=2048)
        line = status_line(self.cfg, self.now)
        self.assertIn("12 files", line)
        self.assertNotIn("WARNING", line)
        self.assertIn("WARNING", status_line(self.cfg, self.now + 8 * 86400))

    def test_an_unreadable_record_shows_in_the_status(self) -> None:
        self.cfg.sync_dir.mkdir(parents=True)
        (self.cfg.sync_dir / "vault.json").write_text("{torn")
        self.assertIn("unreadable", status_line(self.cfg, self.now))
        self.assertIsNone(self.start())


class RunnerStartTest(TempDirCase):
    def setUp(self) -> None:
        super().setUp()
        self.desk, _ = two_pcs(self.tmp, ("Trend",))

    def run_pc(self) -> str:
        return runner.run_once(self.desk, now=datetime.now() + timedelta(minutes=5), procs=[], tasks=[])

    def test_a_vault_start_that_raises_never_fails_the_sync_run(self) -> None:
        with mock.patch.object(vault_backup, "maybe_start", side_effect=RuntimeError("boom")), \
                mock.patch.object(vault_backup, "status_line", side_effect=RuntimeError("boom")):
            text = self.run_pc()
        self.assertIn("Sync status on desktop", text)

    def test_the_run_logs_a_started_backup_and_the_status_shows_the_vault(self) -> None:
        update_record(self.desk, id="x", last_backup=time.time() - 3600, last_files=5)
        with mock.patch.object(vault_backup, "maybe_start", return_value="vault: started a backup") as start:
            text = self.run_pc()
        start.assert_called_once()
        self.assertIn("Vault: last backup", text)
        self.assertIn("vault: started a backup", (self.desk.sync_dir / "sync.log").read_text(encoding="utf-8"))


class CommandsTest(TempDirCase):
    def setUp(self) -> None:
        super().setUp()
        self.cfg = Settings(home=self.tmp / "pc", machine="desktop", repos=(), plain_roots={"Data": []})
        self.data = self.cfg.home / "Data"
        self.data.mkdir(parents=True)
        old = time.time() - 600
        for name, text in (("a.csv", "1\n"), ("sub/b.csv", "2\n")):
            p = self.data / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(text.encode())
            os.utime(p, (old, old))
        self.drive = self.tmp / "drive"
        self.drive.mkdir()
        self.said: list[str] = []

    def cmd(self, *args: str) -> int:
        self.said.clear()
        with mock.patch.object(cli.Settings, "real", return_value=self.cfg), \
                mock.patch.object(cli, "_say", self.said.append), \
                mock.patch.object(vault_mod.shutil, "disk_usage", return_value=mock.Mock(free=1 << 50)):
            return cli.main(list(args))

    def test_init_backup_list_verify_restore_check_manifest(self) -> None:
        self.assertEqual(self.cmd("vault", "init", str(self.drive)), 0)
        vault_path = str(self.drive / "MachineSyncVault")
        self.assertEqual(read_record(self.cfg)["id"], json.loads(Path(vault_path, "VAULT.json").read_text())["id"])
        self.assertEqual(self.cmd("vault", "init", str(self.drive)), 1)  # refuses: one is there
        self.assertEqual(self.cmd("vault", "--vault", str(self.drive), "backup"), 0, self.said)
        self.assertIn("snapshot", self.said[0])
        self.assertEqual(self.cmd("vault", "--vault", vault_path, "list", "--prefix", "Data/sub"), 0)
        self.assertEqual(len(self.said), 2)
        self.assertTrue(self.said[1].endswith("Data/sub/b.csv"))
        self.assertEqual(self.cmd("vault", "--vault", vault_path, "verify"), 0, self.said)
        self.assertEqual(self.cmd("vault", "--vault", vault_path, "status"), 0)
        self.assertTrue(any("desktop: 1 snapshots" in s for s in self.said), self.said)
        out = self.tmp / "out"
        self.assertEqual(self.cmd("vault", "--vault", vault_path, "restore", "Data", "--to", str(out)), 0)
        self.assertEqual((out / "Data" / "sub" / "b.csv").read_text(), "2\n")
        import hashlib

        manifest = self.tmp / "m.csv"
        manifest.write_text(f"path,sha256\na.csv,{hashlib.sha256(b'1\n').hexdigest()}\n")
        self.assertEqual(self.cmd("vault", "--vault", vault_path, "check-manifest", str(manifest),
                                  "--prefix", "Data"), 0, self.said)
        manifest.write_text("path,sha256\nmissing.csv,00\n")
        self.assertEqual(self.cmd("vault", "--vault", vault_path, "check-manifest", str(manifest),
                                  "--prefix", "Data"), 1)

    def test_restore_git_and_a_content_only_manifest_check(self) -> None:
        from msync.helpers import _identity, run

        repo = self.data / "proj"
        repo.mkdir()
        run(repo, "init", "-b", "main")
        _identity(repo)
        (repo / "p.py").write_text("p = 1\n")
        run(repo, "add", ".")
        run(repo, "commit", "-m", "only here")
        update_record(self.cfg, id="old", last_backup=time.time())
        self.assertEqual(self.cmd("vault", "init", str(self.drive)), 0)
        self.assertNotIn("last_backup", read_record(self.cfg))  # a new vault starts a new record
        vault_path = str(self.drive / "MachineSyncVault")
        self.assertEqual(self.cmd("vault", "--vault", vault_path, "backup"), 0, self.said)
        out = self.tmp / "proj_restored"
        self.assertEqual(self.cmd("vault", "--vault", vault_path, "restore-git", "Data/proj", "--to", str(out)), 0,
                         self.said)
        self.assertIn("only here", run(out, "log", "--oneline"))
        self.assertEqual(self.cmd("vault", "--vault", vault_path, "restore-git", "nope", "--to", str(out)), 1)
        import hashlib

        manifest = self.tmp / "m.csv"
        manifest.write_text(f"path,sha256\nmoved/elsewhere.csv,{hashlib.sha256(b'2\n').hexdigest()}\n")
        self.assertEqual(self.cmd("vault", "--vault", vault_path, "check-manifest", str(manifest),
                                  "--content-only"), 0, self.said)

    def test_no_vault_is_an_error_not_a_crash(self) -> None:
        self.assertEqual(self.cmd("vault", "--vault", str(self.tmp / "nothing"), "backup"), 1)
        self.assertIn("no vault", self.said[0])

    def test_selftest_needs_only_a_little_free_space(self) -> None:
        with mock.patch.object(vault_mod.shutil, "disk_usage", return_value=mock.Mock(free=20 << 20)):
            self.assertEqual(cli.selftest(), 0)

    def test_selftest_imports_the_vault_modules(self) -> None:
        self.assertIn("vault", cli.MODULES)
        self.assertIn("vault_backup", cli.MODULES)
        self.assertIs(vault_backup.backup, vault_backup.backup)
