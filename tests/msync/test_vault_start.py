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
from machine_sync.settings import VAULT_EVERY_H, Settings
from machine_sync.vault import init_vault
from machine_sync.vault_backup import backup_command, maybe_start, read_record, status_line, update_record
from msync.helpers import TempDirCase, two_pcs


class NoDrives(list):
    def __iter__(self):
        raise AssertionError("the drives were looked at")


class StartTest(TempDirCase):
    def setUp(self) -> None:
        super().setUp()
        self.cfg = Settings(home=self.tmp / "pc", machine="desktop", repos=(), plain_roots={"Data": []})
        self.drive = self.tmp / "drive"
        self.drive.mkdir()
        self.vault = init_vault(self.drive)
        self.spawned: list[list[str]] = []
        self.now = time.time()

    def spawn(self, cmd, cwd) -> None:
        self.spawned.append(cmd)

    def start(self, roots=None, spawn=None):
        return maybe_start(self.cfg, self.now, roots=[self.drive] if roots is None else roots,
                           spawn=spawn or self.spawn)

    def test_a_pc_without_a_vault_record_looks_at_no_drive(self) -> None:
        self.assertIsNone(maybe_start(self.cfg, self.now, roots=NoDrives(), spawn=self.spawn))
        self.assertEqual(self.spawned, [])

    def test_starts_when_due_and_not_again_while_one_may_be_running(self) -> None:
        update_record(self.cfg, id=self.vault.id)
        self.assertIn("started", self.start())
        self.assertEqual(len(self.spawned), 1)
        self.assertEqual(self.spawned[0][-5:], ["vault", "backup", "--budget-min", "20", "--quiet"])
        self.now += 60
        self.assertIsNone(self.start())  # just started: the next try waits VAULT_RETRY_MIN
        self.assertEqual(len(self.spawned), 1)

    def test_not_started_when_the_last_backup_is_recent(self) -> None:
        update_record(self.cfg, id=self.vault.id, last_backup=self.now - (VAULT_EVERY_H - 1) * 3600)
        self.assertIsNone(self.start())
        update_record(self.cfg, last_backup=self.now - (VAULT_EVERY_H + 1) * 3600)
        self.assertIsNotNone(self.start())

    def test_absent_locked_or_broken_vaults_start_nothing_and_never_raise(self) -> None:
        update_record(self.cfg, id=self.vault.id)
        self.assertIsNone(self.start(roots=[self.tmp / "nowhere"]))
        self.vault.lock("laptop")
        self.assertIsNone(self.start())
        self.vault.unlock()
        (self.vault.path / "VAULT.json").write_text("garbage")
        self.assertIsNone(self.start())
        self.assertEqual(self.spawned, [])

    def test_a_failing_start_is_only_reported(self) -> None:
        update_record(self.cfg, id=self.vault.id)

        def broken(cmd, cwd):
            raise OSError("cannot start")

        self.assertIn("could not start", self.start(spawn=broken))
        (self.cfg.sync_dir / "vault.json").write_text("[not a dict]")
        self.assertIsNone(self.start())

    def test_the_started_command_runs_this_copy_of_the_tool(self) -> None:
        cmd, cwd = backup_command()
        probe = cmd[:5] + ["selftest"]  # the same start-up, a harmless command
        done = subprocess.run(probe, cwd=cwd, capture_output=True, text=True, timeout=300)
        self.assertEqual(done.returncode, 0, done.stderr)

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


class RunnerStartTest(TempDirCase):
    def setUp(self) -> None:
        super().setUp()
        self.desk, _ = two_pcs(self.tmp, ("Trend",))

    def run_pc(self) -> str:
        return runner.run_once(self.desk, now=datetime.now() + timedelta(minutes=5), procs=[], tasks=[])

    def test_a_vault_start_that_raises_never_fails_the_sync_run(self) -> None:
        with mock.patch.object(runner, "maybe_start_backup", side_effect=RuntimeError("boom")):
            text = self.run_pc()
        self.assertIn("Sync status on desktop", text)

    def test_the_run_logs_a_started_backup_and_the_status_shows_the_vault(self) -> None:
        update_record(self.desk, id="x", last_backup=time.time() - 3600, last_files=5)
        with mock.patch.object(runner, "maybe_start_backup", return_value="vault: started a backup to X") as start:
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
                mock.patch.object(cli, "_say", self.said.append):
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

    def test_no_vault_is_an_error_not_a_crash(self) -> None:
        self.assertEqual(self.cmd("vault", "--vault", str(self.tmp / "nothing"), "backup"), 1)
        self.assertIn("no vault", self.said[0])

    def test_selftest_imports_the_vault_modules(self) -> None:
        self.assertIn("vault", cli.MODULES)
        self.assertIn("vault_backup", cli.MODULES)
        self.assertIs(vault_backup.backup, vault_backup.backup)
