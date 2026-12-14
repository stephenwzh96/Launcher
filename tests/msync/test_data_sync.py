import os
import stat
import time
from pathlib import Path

from machine_sync.data_files import data_files
from machine_sync.data_sync import load_state, read_alive, read_note, read_peer_notes, sync_data
from msync.helpers import TempDirCase, run, syncthing, two_pcs

SQLITE = b"SQLite format 3\x00" + b"\x00" * 84


class DataSyncTest(TempDirCase):
    def setUp(self) -> None:
        super().setUp()
        self.desk, self.lap = two_pcs(self.tmp, ("Trend",))
        self.clock = time.time() + 1000  # every real file is "stable" (older than 60 s) at these times
        if self._testMethodName not in ("test_nothing_sent_before_other_pcs_note", "test_bootstrap_keeps_newer_mtime"):
            self.handshake()

    def handshake(self) -> None:
        """Both PCs run once, so each has the other's note (as after the first runs on real PCs)."""
        self.pc_run(self.desk)
        self.exchange()
        self.pc_run(self.lap)
        self.exchange()

    # ---- helpers
    def tick(self) -> float:
        self.clock += 61  # runs are minutes apart on the real PCs
        return self.clock

    def path(self, cfg, rel: str) -> Path:
        return cfg.home / "Trend" / rel

    def write(self, cfg, rel: str, text: str | bytes, age: float = 600) -> Path:
        p = self.path(cfg, rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text if isinstance(text, bytes) else text.encode())
        os.utime(p, (self.clock - age, self.clock - age))
        return p

    def read(self, cfg, rel: str) -> str:
        return self.path(cfg, rel).read_text()

    def pc_run(self, cfg, frozen=frozenset(), allow_deletes=False):
        state = load_state(cfg)
        return sync_data(cfg, state, read_peer_notes(cfg), self.tick(), frozen_repos=set(frozen),
                         allow_deletes=allow_deletes)

    def exchange(self) -> None:
        syncthing(self.desk, self.lap)
        syncthing(self.lap, self.desk)

    def cycle(self, first, second) -> None:
        """first runs, Syncthing, second runs, Syncthing."""
        self.pc_run(first)
        self.exchange()
        self.pc_run(second)
        self.exchange()

    def outbox_files(self, cfg) -> list[str]:
        root = cfg.own_outbox
        return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()
                      and not p.relative_to(root).as_posix().startswith("_state"))

    def synced(self, rel: str, text: str) -> None:
        self.write(self.lap, rel, text)
        self.cycle(self.lap, self.desk)
        self.pc_run(self.lap)
        self.exchange()
        self.assertEqual(self.read(self.desk, rel), text)

    # ---- tests
    def test_new_file_reaches_other_pc(self) -> None:
        self.write(self.lap, "data/a.csv", "1")
        self.cycle(self.lap, self.desk)
        self.assertEqual(self.read(self.desk, "data/a.csv"), "1")

    def test_nothing_sent_before_other_pcs_note(self) -> None:
        self.write(self.lap, "data/a.csv", "1")
        self.pc_run(self.lap)  # no note from the desktop yet: it may already have every file
        self.assertEqual(self.outbox_files(self.lap), [])

    def test_note_rewritten_only_when_it_changes(self) -> None:
        note = self.lap.note_path("laptop")
        before = note.stat().st_mtime_ns
        self.pc_run(self.lap)  # nothing changed: only the small "alive" file is rewritten
        self.assertEqual(note.stat().st_mtime_ns, before)
        self.assertLess(read_alive(self.desk, "laptop"), self.clock)  # the desktop still has the handshake's
        self.exchange()
        self.assertEqual(read_alive(self.desk, "laptop"), self.clock)
        self.write(self.lap, "data/a.csv", "1")
        self.pc_run(self.lap)
        self.assertGreater(note.stat().st_mtime_ns, before)

    def test_change_reaches_other_pc(self) -> None:
        self.synced("data/a.csv", "1")
        self.write(self.lap, "data/a.csv", "2")
        self.cycle(self.lap, self.desk)
        self.assertEqual(self.read(self.desk, "data/a.csv"), "2")

    def test_change_reaches_other_pc_from_desktop(self) -> None:
        self.synced("data/a.csv", "1")
        self.write(self.desk, "data/a.csv", "from desk")
        self.cycle(self.desk, self.lap)
        self.assertEqual(self.read(self.lap, "data/a.csv"), "from desk")

    def test_no_bounce_back(self) -> None:
        self.synced("data/a.csv", "1")
        self.assertEqual(self.outbox_files(self.desk), [])
        self.assertEqual(self.outbox_files(self.lap), [])  # removed once the desktop's note showed it

    def test_revert_to_earlier_content_propagates(self) -> None:
        self.synced("data/f.csv", "v1")
        self.write(self.desk, "data/f.csv", "v2")
        self.cycle(self.desk, self.lap)
        self.assertEqual(self.read(self.lap, "data/f.csv"), "v2")
        self.write(self.lap, "data/f.csv", "v1", age=10 ** 6)  # put back from an old copy: an old modified time
        self.cycle(self.lap, self.desk)
        self.assertEqual(self.read(self.desk, "data/f.csv"), "v1")
        self.pc_run(self.lap)
        self.assertEqual(self.read(self.lap, "data/f.csv"), "v1")

    def test_clash_backs_up_loser_and_converges(self) -> None:
        self.synced("data/f.csv", "v1")
        self.write(self.desk, "data/f.csv", "D")
        self.pc_run(self.desk)
        self.write(self.lap, "data/f.csv", "L")
        self.pc_run(self.lap)  # later stamp: the laptop's change wins
        self.exchange()
        res = self.pc_run(self.desk)
        self.exchange()
        self.pc_run(self.lap)
        self.assertEqual(self.read(self.desk, "data/f.csv"), "L")
        self.assertEqual(self.read(self.lap, "data/f.csv"), "L")
        self.assertTrue(any("data/f.csv" in c for c in res.clashes), res.clashes)
        backups = list((self.desk.sync_dir / "backup").rglob("f.csv"))
        self.assertEqual([b.read_text() for b in backups], ["D"])
        self.assertTrue(any(c["path"] == "Trend/data/f.csv" for c in read_note(self.lap, "desktop")["clashes"]))

    def test_clash_goes_to_the_later_written_copy_not_the_later_scan(self) -> None:
        """12 Dec 2026: the desktop's Trend dashboard export of 8 Dec was first scanned at 23:44 on 11 Dec, after the
        VPS's export of 11 Dec 14:38. Stamped with the time of the scan, the 8 Dec copy won the clash on every PC and
        replaced the newer export. A change's stamp is the file's own modified time (never ahead of now)."""
        self.synced("data/export.json", "v0")
        self.write(self.desk, "data/export.json", "8 Dec export", age=3 * 86400)  # written days ago, not yet scanned
        self.write(self.lap, "data/export.json", "11 Dec export", age=600)
        self.pc_run(self.lap)
        self.exchange()
        res = self.pc_run(self.desk)  # its first scan of the old copy comes after the newer one
        self.exchange()
        self.pc_run(self.lap)
        self.assertEqual(self.read(self.desk, "data/export.json"), "11 Dec export")
        self.assertEqual(self.read(self.lap, "data/export.json"), "11 Dec export")
        self.assertTrue(any("data/export.json" in c for c in res.clashes), res.clashes)
        self.assertEqual([b.read_text() for b in (self.desk.sync_dir / "backup").rglob("export.json")], ["8 Dec export"])

    def test_deletion_propagates_with_backup(self) -> None:
        self.synced("data/gone.csv", "x")
        self.path(self.lap, "data/gone.csv").unlink()
        self.pc_run(self.lap)  # missing once: could be a file being regenerated
        self.cycle(self.lap, self.desk)
        self.assertFalse(self.path(self.desk, "data/gone.csv").exists())
        self.assertEqual([b.read_text() for b in (self.desk.sync_dir / "backup").rglob("gone.csv")], ["x"])

    def test_deletion_brake_holds_mass_delete(self) -> None:
        for i in range(100):
            self.write(self.lap, f"data/f{i:03}.csv", str(i))
        self.cycle(self.lap, self.desk)
        self.assertEqual(len(list(self.path(self.desk, "data").glob("*.csv"))), 100)
        for i in range(60):
            self.path(self.lap, f"data/f{i:03}.csv").unlink()
        self.pc_run(self.lap)
        self.pc_run(self.lap)
        self.exchange()
        res = self.pc_run(self.desk)
        self.assertEqual(res.held_deletes, 60)
        self.assertEqual(len(list(self.path(self.desk, "data").glob("*.csv"))), 100)
        res = self.pc_run(self.desk, allow_deletes=True)
        self.assertEqual(res.deleted, 60)
        self.assertEqual(len(list(self.path(self.desk, "data").glob("*.csv"))), 40)

    def test_bootstrap_keeps_newer_mtime(self) -> None:
        self.write(self.desk, "data/b.csv", "desk", age=100)  # the newer copy
        self.write(self.lap, "data/b.csv", "lap", age=1000)
        self.pc_run(self.desk)  # the PC with the newer copy runs first, so run order alone would pick the laptop
        self.exchange()
        self.pc_run(self.lap)
        self.exchange()
        self.pc_run(self.desk)  # now it knows the laptop lacks its copy: sends it
        self.exchange()
        self.pc_run(self.lap)
        self.assertEqual(self.read(self.desk, "data/b.csv"), "desk")
        self.assertEqual(self.read(self.lap, "data/b.csv"), "desk")

    def test_waits_for_content(self) -> None:
        self.write(self.lap, "data/late.csv", "late")
        self.pc_run(self.lap)
        self.exchange()
        (self.desk.home / "TripSync" / "Trend" / "data" / "late.csv").unlink()  # the note arrived first
        res = self.pc_run(self.desk)
        self.assertEqual(res.waiting, 1)
        self.assertFalse(self.path(self.desk, "data/late.csv").exists())
        self.exchange()
        self.pc_run(self.desk)
        self.assertEqual(self.read(self.desk, "data/late.csv"), "late")

    def test_waits_while_content_differs_from_note(self) -> None:
        self.write(self.lap, "data/late.csv", "complete")
        self.pc_run(self.lap)
        self.exchange()
        (self.desk.home / "TripSync" / "Trend" / "data" / "late.csv").write_text("parti")  # still arriving
        res = self.pc_run(self.desk)
        self.assertEqual(res.waiting, 1)
        self.assertFalse(self.path(self.desk, "data/late.csv").exists())

    def test_tracked_here_not_imported(self) -> None:
        desk_file = self.write(self.desk, "data/tracked.csv", "tracked on desk")
        run(desk_file.parents[1], "add", "-f", "data/tracked.csv")
        run(desk_file.parents[1], "commit", "-m", "track it")
        self.write(self.lap, "data/tracked.csv", "lap data", age=60 * 5)
        self.pc_run(self.lap)
        self.exchange()
        res = self.pc_run(self.desk)
        self.assertEqual(self.read(self.desk, "data/tracked.csv"), "tracked on desk")
        self.assertTrue(any("tracked" in s for s in res.skipped), res.skipped)

    def test_frozen_repo_not_imported(self) -> None:
        self.write(self.lap, "data/a.csv", "1")
        self.pc_run(self.lap)
        self.exchange()
        res = self.pc_run(self.desk, frozen={"Trend"})
        self.assertFalse(self.path(self.desk, "data/a.csv").exists())
        self.assertTrue(res.skipped)
        self.pc_run(self.desk)
        self.assertEqual(self.read(self.desk, "data/a.csv"), "1")

    def test_unstable_file_not_exported(self) -> None:
        self.write(self.lap, "data/busy.csv", "half", age=-30)  # modified 31 s before the next run
        self.pc_run(self.lap)
        self.assertEqual(self.outbox_files(self.lap), [])
        self.clock += 100
        self.pc_run(self.lap)
        self.assertEqual(self.outbox_files(self.lap), ["Trend/data/busy.csv"])

    def test_sqlite_moves_only_without_wal(self) -> None:
        self.write(self.lap, "data/x.db", SQLITE + b"v1")
        self.write(self.lap, "data/x.db-wal", b"wal")
        self.pc_run(self.lap)
        self.assertEqual(self.outbox_files(self.lap), [])
        self.path(self.lap, "data/x.db-wal").unlink()
        self.pc_run(self.lap)
        self.assertEqual(self.outbox_files(self.lap), ["Trend/data/x.db"])
        self.exchange()
        self.write(self.desk, "data/x.db-wal", b"open here")
        self.pc_run(self.desk)
        self.assertFalse(self.path(self.desk, "data/x.db").exists())
        self.path(self.desk, "data/x.db-wal").unlink()
        self.pc_run(self.desk)
        self.assertEqual(self.path(self.desk, "data/x.db").read_bytes(), SQLITE + b"v1")

    # ---- review fixes (final review of 17 Nov)
    def test_clash_detected_when_winner_changed_twice(self) -> None:
        self.synced("data/f.csv", "v1")
        self.write(self.desk, "data/f.csv", "D")
        self.pc_run(self.desk)  # the desktop's edit is recorded, then it sleeps before Syncthing sends it
        self.write(self.lap, "data/f.csv", "L1")
        self.pc_run(self.lap)
        self.write(self.lap, "data/f.csv", "L2!")
        self.pc_run(self.lap)
        self.exchange()
        res = self.pc_run(self.desk)
        self.assertEqual(self.read(self.desk, "data/f.csv"), "L2!")
        self.assertTrue(any("data/f.csv" in c for c in res.clashes), res.clashes)
        self.assertEqual([b.read_text() for b in (self.desk.sync_dir / "backup").rglob("f.csv")], ["D"])

    def test_no_false_clash_when_peer_edits_again_before_seeing_take(self) -> None:
        self.synced("data/f.csv", "v1")
        self.write(self.lap, "data/f.csv", "L1")
        self.cycle(self.lap, self.desk)  # the desktop takes L1
        self.write(self.lap, "data/f.csv", "L2!")
        self.pc_run(self.lap)  # before it has seen the desktop's note
        self.exchange()
        res = self.pc_run(self.desk)
        self.assertEqual(self.read(self.desk, "data/f.csv"), "L2!")
        self.assertEqual(res.clashes, [])

    def test_file_written_after_scan_is_not_replaced(self) -> None:
        from machine_sync.data_sync import import_from_peers, scan

        self.synced("data/f.csv", "v1")
        self.write(self.lap, "data/f.csv", "L")
        self.write(self.lap, "data/new.csv", "lap new")
        self.pc_run(self.lap)
        self.exchange()
        state = load_state(self.desk)
        now = self.tick()
        scan(self.desk, state, now)
        self.write(self.desk, "data/f.csv", "written after the scan", age=300)
        self.write(self.desk, "data/new.csv", "made here after the scan", age=300)
        res = import_from_peers(self.desk, state, read_peer_notes(self.desk), set(), False, now)
        self.assertEqual(self.read(self.desk, "data/f.csv"), "written after the scan")
        self.assertEqual(self.read(self.desk, "data/new.csv"), "made here after the scan")
        self.assertEqual(res.taken, 0)

    def test_locked_clash_target_leaves_no_backup_copies(self) -> None:
        from msync.helpers import locked

        self.synced("data/f.csv", "v1")
        self.write(self.desk, "data/f.csv", "D")
        self.pc_run(self.desk)
        self.write(self.lap, "data/f.csv", "L")
        self.pc_run(self.lap)
        self.exchange()
        with locked(self.path(self.desk, "data/f.csv"), share_read=True):
            for _ in range(3):
                self.pc_run(self.desk)
        self.assertEqual(list((self.desk.sync_dir / "backup").rglob("f.csv*")), [])
        self.assertEqual(list(self.path(self.desk, "data").glob("*.msync-tmp")), [])
        self.pc_run(self.desk)
        self.assertEqual(self.read(self.desk, "data/f.csv"), "L")
        self.assertEqual([b.read_text() for b in (self.desk.sync_dir / "backup").rglob("f.csv")], ["D"])

    def test_no_note_keeps_outbox(self) -> None:
        self.write(self.lap, "data/big.csv", "big")
        self.pc_run(self.lap)
        self.assertEqual(self.outbox_files(self.lap), ["Trend/data/big.csv"])
        self.lap.note_path("desktop").unlink()  # the desktop's note unreadable for a moment
        self.pc_run(self.lap)
        self.assertEqual(self.outbox_files(self.lap), ["Trend/data/big.csv"])

    def test_read_only_file_leaves_the_outbox_once_delivered(self) -> None:
        # Git makes its pack files read-only and Windows can neither delete nor replace a read-only file: the
        # desktop's data step failed on every run from 8 to 11 Dec 2026 removing a delivered pack from its outbox
        os.chmod(self.write(self.lap, "data/pack.idx", "v1"), stat.S_IREAD)
        self.cycle(self.lap, self.desk)
        self.assertEqual(self.read(self.desk, "data/pack.idx"), "v1")
        self.pc_run(self.lap)  # the desktop has it now: the laptop's outbox lets it go
        self.assertEqual(self.outbox_files(self.lap), [])

    def test_read_only_staged_copy_gives_way_to_a_newer_version(self) -> None:
        p = self.write(self.lap, "data/pack.idx", "v1")
        os.chmod(p, stat.S_IREAD)
        self.pc_run(self.lap)
        os.chmod(p, stat.S_IWRITE)
        self.write(self.lap, "data/pack.idx", "v2", age=300)
        os.chmod(p, stat.S_IREAD)
        self.pc_run(self.lap)  # the desktop has neither yet: the outbox now holds v2, and nothing half-written
        self.assertEqual(self.outbox_files(self.lap), ["Trend/data/pack.idx"])
        self.assertEqual((self.lap.own_outbox / "Trend" / "data" / "pack.idx").read_text(), "v2")

    def test_unreadable_file_does_not_stop_run(self) -> None:
        from msync.helpers import locked

        self.write(self.lap, "data/a.csv", "a")
        self.write(self.lap, "data/b.csv", "b")
        with locked(self.path(self.lap, "data/a.csv")):
            self.pc_run(self.lap)
        self.assertEqual(self.outbox_files(self.lap), ["Trend/data/b.csv"])
        self.pc_run(self.lap)
        self.assertEqual(self.outbox_files(self.lap), ["Trend/data/a.csv", "Trend/data/b.csv"])

    def test_note_paths_outside_data_are_refused(self) -> None:
        import json

        from machine_sync.data_files import hash_file

        note = read_note(self.desk, "laptop")
        for rel in ("../evil.txt", "Unknown/x.txt", "Trend/../../evil2.txt"):
            staged = self.desk.outbox("laptop") / rel
            staged.parent.mkdir(parents=True, exist_ok=True)
            staged.write_text("payload")
            note["files"][rel] = [hash_file(staged), self.clock + 999, "laptop", {"laptop": self.clock + 999}, False]
        self.desk.note_path("laptop").write_text(json.dumps(note))
        self.pc_run(self.desk)
        self.assertFalse((self.desk.home.parent / "evil.txt").exists())
        self.assertFalse((self.desk.home / "Unknown").exists())
        self.assertFalse((self.tmp / "evil2.txt").exists())

    def test_regenerated_file_is_not_a_deletion(self) -> None:
        self.synced("data/panel.csv", "p")
        self.path(self.lap, "data/panel.csv").unlink()  # a job rewriting its output folder
        self.pc_run(self.lap)
        self.exchange()
        self.pc_run(self.desk)
        self.assertTrue(self.path(self.desk, "data/panel.csv").exists())  # one missed run is not a deletion
        self.write(self.lap, "data/panel.csv", "p")
        self.cycle(self.lap, self.desk)
        self.assertEqual(self.read(self.desk, "data/panel.csv"), "p")
        self.assertFalse((self.desk.sync_dir / "backup").exists())

    def test_no_deletions_recorded_while_daily_task_runs(self) -> None:
        self.synced("data/out.csv", "o")
        self.path(self.lap, "data/out.csv").unlink()
        self.pc_run(self.lap, frozen={"Trend"})
        self.pc_run(self.lap, frozen={"Trend"})
        self.exchange()
        self.pc_run(self.desk)
        self.assertTrue(self.path(self.desk, "data/out.csv").exists())

    def test_adopt_peer_deletions_from_shared_baseline(self) -> None:
        from machine_sync.data_sync import adopt_peer_deletions

        self.write(self.desk, "data/old_cache.json", "deleted on the laptop during the trip")
        self.write(self.desk, "data/made_here.txt", "new on the desktop, never on the laptop")
        self.pc_run(self.desk)
        state = load_state(self.desk)
        plan = adopt_peer_deletions(self.desk, state, "laptop", read_note(self.desk, "laptop"),
                                    baseline={"Trend/data/old_cache.json"}, now=self.tick(), apply=False)
        self.assertEqual(plan, ["Trend/data/old_cache.json"])
        self.assertTrue(self.path(self.desk, "data/old_cache.json").exists())  # dry run changes nothing
        adopt_peer_deletions(self.desk, state, "laptop", read_note(self.desk, "laptop"),
                             baseline={"Trend/data/old_cache.json"}, now=self.tick(), apply=True)
        self.assertFalse(self.path(self.desk, "data/old_cache.json").exists())
        self.assertTrue(self.path(self.desk, "data/made_here.txt").exists())
        self.assertEqual([b.read_text() for b in (self.desk.sync_dir / "backup").rglob("old_cache.json")],
                         ["deleted on the laptop during the trip"])
        self.pc_run(self.desk)
        self.exchange()
        self.pc_run(self.lap)
        self.assertFalse(self.path(self.lap, "data/old_cache.json").exists())  # never resurrected
        self.assertTrue(self.path(self.lap, "data/made_here.txt").exists())

    def test_sod_records_in_logs_are_data(self) -> None:
        for rel in ("data/logs/sod_2026-11-17.json", "data/logs/sod_progress.json", "data/logs/fetch_status.json",
                    "data/logs/market_restatements.csv", "data/logs/sod.lock"):
            self.write(self.lap, rel, "x")
        self.assertEqual(sorted(r for r in data_files(self.lap) if "/logs/" in r), ["Trend/data/logs/sod_2026-11-17.json"])

    def test_sod_record_found_when_git_lists_logs_folder_on_its_own(self) -> None:
        tracked = self.write(self.lap, "data/README.md", "tracked inside data/")  # as in Trend: Git then lists data/logs/
        run(tracked.parents[1], "add", "-f", "data/README.md")
        run(tracked.parents[1], "commit", "-m", "track a file in data")
        self.write(self.lap, "data/logs/sod_2026-11-17.json", "x")
        self.write(self.lap, "data/logs/sod_progress.json", "x")
        self.assertEqual(sorted(r for r in data_files(self.lap) if "/logs/" in r), ["Trend/data/logs/sod_2026-11-17.json"])

    def test_sod_record_reaches_other_pc(self) -> None:
        self.write(self.lap, "data/logs/sod_2026-11-17.json", '{"verdict": "GO"}')
        self.cycle(self.lap, self.desk)
        self.assertEqual(self.read(self.desk, "data/logs/sod_2026-11-17.json"), '{"verdict": "GO"}')

    def test_no_import_into_this_pcs_own_syncthing_folder(self) -> None:
        self.desk.syncthing_folders = (self.path(self.desk, "data/settlements"),)
        self.write(self.lap, "data/settlements/settlements_2026-11-17.json", "from the VPS")
        self.pc_run(self.lap)
        self.exchange()
        res = self.pc_run(self.desk)
        self.assertFalse(self.path(self.desk, "data/settlements/settlements_2026-11-17.json").exists())
        self.assertTrue(any("Syncthing" in s for s in res.skipped), res.skipped)

    def test_excluded_files(self) -> None:
        for rel in ("data/ok.csv", "data/pg/PG_VERSION", "data/pg/base/1/2", "data/run.lock", "data/.env",
                    "data/node_modules/x.js", "data/logs/a.txt", "data/x.db-wal", "data/a.sync-conflict-1.csv"):
            self.write(self.lap, rel, "x")
        self.assertEqual(sorted(data_files(self.lap)), ["Trend/data/ok.csv"])

    def test_reappearing_path_after_tombstone_is_new_change(self) -> None:
        self.synced("data/r.csv", "old")
        self.path(self.lap, "data/r.csv").unlink()
        self.pc_run(self.lap)
        self.cycle(self.lap, self.desk)
        self.assertFalse(self.path(self.desk, "data/r.csv").exists())
        self.write(self.desk, "data/r.csv", "restored", age=10 ** 6)  # an old copy put back
        self.cycle(self.desk, self.lap)
        self.assertEqual(self.read(self.lap, "data/r.csv"), "restored")

    def test_files_still_being_written_are_not_data(self) -> None:
        for rel in ("data/ok.csv", "live/targets/mtfa/.staging/envelope.json", "data/prices.csv.tmp",
                    "data/big.zip.partial", "data/out.parquet.part", "data/ov.tmp/overlay.json",
                    "data/.paper.json.abc123.TMP"):
            self.write(self.lap, rel, "x")
        (self.lap.repo_path("Trend") / ".gitignore").write_text("data/\n*.log\nlive/\n")
        self.assertEqual(sorted(data_files(self.lap)), ["Trend/data/ok.csv"])

    def test_a_builds_previous_copies_are_not_data(self) -> None:
        """Trend's data/raw/.prev holds the copies one Start of Day build keeps until it releases them; the next build
        on the same PC recovers or deletes them. On another PC they would only be put back over a missing file."""
        for rel in ("data/raw/boe/rates.csv", "data/raw/.prev/boe/rates.csv@123-1"):
            self.write(self.lap, rel, "x")
        (self.lap.repo_path("Trend") / ".gitignore").write_text("data/\n")
        self.assertEqual(sorted(data_files(self.lap)), ["Trend/data/raw/boe/rates.csv"])

    def test_receiver_ignores_paths_its_own_rules_exclude(self) -> None:
        import json

        from machine_sync.data_files import hash_file

        note = read_note(self.desk, "laptop")  # as an older tool on the laptop would list them
        rels = ("Trend/data/half.csv.tmp", "Trend/live/.staging/envelope.json", "Trend/data/logs/fetch_status.json",
                "Trend/data/.env")
        for rel in rels:
            staged = self.desk.outbox("laptop") / rel
            staged.parent.mkdir(parents=True, exist_ok=True)
            staged.write_text("from the laptop")
            note["files"][rel] = [hash_file(staged), self.clock + 999, "laptop", {"laptop": self.clock + 999}, False]
        self.desk.note_path("laptop").write_text(json.dumps(note))
        (self.desk.repo_path("Trend") / ".gitignore").write_text("data/\n*.log\nlive/\n.env\n")
        res = self.pc_run(self.desk)
        for rel in rels:
            self.assertFalse((self.desk.home / rel).exists(), rel)
        self.assertTrue(any("4 files the other PCs list that this PC does not sync" in s for s in res.skipped),
                        res.skipped)

    def test_backups_kept_sixty_days(self) -> None:
        from datetime import datetime, timedelta

        backups = self.desk.sync_dir / "backup"
        now = datetime.fromtimestamp(self.clock)
        for days in (30, 59, 62):
            (backups / f"{now - timedelta(days=days):%Y-%m-%d}" / "Trend").mkdir(parents=True)
        self.pc_run(self.desk)
        kept = sorted(p.name for p in backups.iterdir())
        self.assertEqual(kept, sorted(f"{now - timedelta(days=d):%Y-%m-%d}" for d in (30, 59)))

    def _tombstone_on_laptop(self, rel: str) -> None:
        self.synced(rel, "x")
        self.path(self.lap, rel).unlink()
        self.pc_run(self.lap)
        self.pc_run(self.lap)  # missing on two runs: a deletion
        self.assertTrue(load_state(self.lap)["files"][f"Trend/{rel}"]["del"])

    def test_tombstone_kept_until_other_pc_shows_the_deletion(self) -> None:
        self._tombstone_on_laptop("data/t.csv")
        self.clock += 31 * 86400  # the desktop was off for a month: its note still shows the file
        self.pc_run(self.lap)
        self.assertIn("Trend/data/t.csv", load_state(self.lap)["files"])
        self.exchange()
        self.pc_run(self.desk)  # back on: the deletion arrives instead of the file coming back
        self.assertFalse(self.path(self.desk, "data/t.csv").exists())
        self.exchange()
        self.pc_run(self.lap)  # the desktop's note now shows it deleted: the tombstone can go
        self.assertNotIn("Trend/data/t.csv", load_state(self.lap)["files"])

    def test_tombstone_dropped_after_ninety_days_regardless(self) -> None:
        self._tombstone_on_laptop("data/u.csv")
        self.clock += 91 * 86400
        self.pc_run(self.lap)
        self.assertNotIn("Trend/data/u.csv", load_state(self.lap)["files"])

    def test_day_brake_holds_many_small_batches(self) -> None:
        from datetime import datetime

        from machine_sync.status import render

        self.clock = datetime(2026, 11, 18, 9, 0).timestamp()  # one day: no midnight inside this test
        for i in range(200):
            self.write(self.lap, f"data/m{i:03}.csv", str(i))
        self.cycle(self.lap, self.desk)
        for batch in range(4):  # 40 a time: under one run's brake, 160 in the day
            for i in range(batch * 40, batch * 40 + 40):
                self.path(self.lap, f"data/m{i:03}.csv").unlink()
            self.pc_run(self.lap)
            self.pc_run(self.lap)
            self.exchange()
            res = self.pc_run(self.desk)
            if batch < 3:
                self.assertEqual((res.deleted, res.held_deletes), (40, 0))
        self.assertEqual((res.deleted, res.held_deletes, res.held_today, res.day_limit), (0, 40, 120, 150))
        self.assertEqual(len(list(self.path(self.desk, "data").glob("m*.csv"))), 80)
        text = render(self.desk, datetime.fromtimestamp(self.clock), [], res, load_state(self.desk), None, [], [])
        self.assertIn("40 deletions from laptop held back: with the 120 already taken today they pass the day's "
                      "limit of 150", text)
        res = self.pc_run(self.desk, allow_deletes=True)
        self.assertEqual(res.deleted, 40)
        self.assertEqual(load_state(self.desk)["deleted_today"]["n"], 160)


    def test_held_deletions_are_recorded_for_the_launcher(self) -> None:
        for i in range(60):
            self.write(self.lap, f"data/h{i:03}.csv", str(i))
        self.cycle(self.lap, self.desk)
        for i in range(60):
            self.path(self.lap, f"data/h{i:03}.csv").unlink()
        self.pc_run(self.lap)
        self.pc_run(self.lap)
        self.exchange()
        self.assertEqual(self.pc_run(self.desk).held_deletes, 60)
        held = load_state(self.desk)["held_deletions"]
        self.assertEqual((len(held), held[0]), (60, "Trend/data/h000.csv"))
        self.pc_run(self.desk, allow_deletes=True)
        self.assertEqual(load_state(self.desk)["held_deletions"], [])

    def test_paths_now_excluded_leave_state_without_a_deletion(self) -> None:
        """Files synced before a rule excluded them (an older tool sent x.tmp) are forgotten, never deleted on the
        other PC (review item 5)."""
        self.synced("data/report.csv", "kept")
        state = load_state(self.lap)
        for rel in ("Trend/data/half.csv.tmp", "Trend/live/.staging/envelope.json"):
            state["files"][rel] = {"h": "abc", "t": self.clock - 600, "m": "laptop", "vv": {"laptop": self.clock - 600},
                                   "del": False, "size": 1, "mt": 0}
        state["files"]["Trend/data/gone.part"] = {"h": None, "t": self.clock - 600, "m": "laptop",
                                                  "vv": {"laptop": self.clock - 600}, "del": True, "size": 0, "mt": 0}
        from machine_sync.data_sync import save_state

        save_state(self.lap, state)
        self.write(self.lap, "live/.staging/envelope.json", "still here")  # on disk; the .tmp is gone
        self.pc_run(self.lap)
        self.pc_run(self.lap)  # missing on two runs would have made the .tmp a deletion
        files = load_state(self.lap)["files"]
        self.assertEqual(sorted(r for r in files if "data/report" not in r), [])
        self.assertFalse(any(e["del"] for e in files.values()))
        note = read_note(self.lap, "laptop")["files"]
        self.assertEqual(sorted(note), ["Trend/data/report.csv"])

    # ---- scratch folders (12 Dec 2026): build_check_*, scratch_evidence (bare repos *.git stay data)
    def test_scratch_folders_are_not_data(self) -> None:
        for rel in ("data/ok.csv", "data/build_check.txt", "data/my_build_check_1/z.csv",
                    "data/scratch_evidence_v2/y.csv", "data/fx/tmp/build_check_20261212/a.csv",
                    "data/a/b/c/d/build_check_x/e/f/deep.csv", "data/scratch_evidence/x.json",
                    "data/sub/.git/config", "data/Build_Check_2/b.csv", "data/Scratch_Evidence/c.json",
                    "scratch_evidence/q.json", "build_check_1/r.csv", "data/work_handoff/2026-12-14/a.csv",
                    "data/Work_Handoff/b.md", "work_handoff/c.json", "data/work_handoff_notes.md"):
            self.write(self.lap, rel, "x")
        (self.lap.repo_path("Trend") / ".gitignore").write_text(
            "data/\n*.log\nscratch_evidence/\nbuild_check_*/\n")  # Git lists these folders on their own
        self.assertEqual(sorted(data_files(self.lap)),
                         ["Trend/data/build_check.txt", "Trend/data/my_build_check_1/z.csv", "Trend/data/ok.csv",
                          "Trend/data/scratch_evidence_v2/y.csv", "Trend/data/work_handoff_notes.md"])
        from machine_sync.data_files import skipped

        for rel in ("MarcoSynegy/data/fx/tmp/build_check_20261212/a.csv", "X/scratch_evidence/a", "X/.git/HEAD",
                    "X/BUILD_CHECK_1/a", "X/Scratch_Evidence/a", "X/a/b/c/build_check_x/d/e.csv",
                    "MarcoSynegy/work_handoff/2026-12-14/restructure/a.py", "X/Work_Handoff/a"):
            self.assertTrue(skipped(rel), rel)
        for rel in ("X/build_check.txt", "X/build_check/a.csv", "X/scratch_evidence.json", "X/gitdir/a", "X/foo.git",
                    "X/my_build_check_1/a.csv", "X/foo.git/HEAD", "X/Foo.GIT/objects/ab/cd", "X/work_handoff.md",
                    "X/my_work_handoff/a"):
            self.assertFalse(skipped(rel), rel)

    def test_scratch_folders_in_plain_folders_are_not_data(self) -> None:
        from machine_sync.settings import Settings

        cfg = Settings(home=self.tmp / "plain", machine="desktop", repos=(), plain_roots={"MarcoSynegy": []})
        for rel in ("data/fx/tmp/build_check_20261212/a.csv", "data/fx/tmp/kept.csv", "docs/scratch_evidence/e.md",
                    "data/fx/raw/oecd/dbn_trees.git/HEAD", "work_handoff/2026-12-14/themes234/a.csv"):
            p = cfg.home / "MarcoSynegy" / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x")
        self.assertEqual(sorted(data_files(cfg)), ["MarcoSynegy/data/fx/raw/oecd/dbn_trees.git/HEAD",
                                                   "MarcoSynegy/data/fx/tmp/kept.csv"])

    def test_newly_skipped_folders_are_never_deleted_on_the_other_pc(self) -> None:
        """Files synced while the rule did not skip them stay on both PCs: the PC with the new rule drops them from its
        state and note without a deletion, whichever PC upgrades first, and nothing is backed up or deleted."""
        from unittest import mock

        from machine_sync import data_files as df

        def old_rule(name: str) -> bool:
            return name in df.SKIP_DIRS or name.endswith(".egg-info") or name.lower().endswith(df.TEMP_SUFFIX)

        rels = ("data/fx/tmp/build_check_20261212/a.csv", "data/scratch_evidence/e.json",
                "data/a/b/build_check_x/c.csv")
        with mock.patch.object(df, "_skipped_dir", old_rule):
            for rel in rels:
                self.write(self.lap, rel, f"scratch {rel}")
            self.cycle(self.lap, self.desk)
            self.pc_run(self.lap)
            self.exchange()
            for rel in rels:
                self.assertEqual(self.read(self.desk, rel), f"scratch {rel}")
                self.assertIn(f"Trend/{rel}", load_state(self.desk)["files"])
        # the laptop upgrades first; the desktop still runs the old rule
        self.write(self.lap, "data/new.csv", "new")
        for _ in range(3):  # missing on two runs STABLE_S apart is what makes a deletion
            self.pc_run(self.lap)
            self.exchange()
            with mock.patch.object(df, "_skipped_dir", old_rule):
                self.pc_run(self.desk)
            self.exchange()
        self.assertEqual(self.read(self.desk, "data/new.csv"), "new")
        # then the desktop upgrades too
        for _ in range(3):
            self.cycle(self.lap, self.desk)
        for cfg in (self.lap, self.desk):
            for rel in rels:
                self.assertEqual(self.read(cfg, rel), f"scratch {rel}", (cfg.machine, rel))
            state = load_state(cfg)
            self.assertFalse(any(e["del"] for e in state["files"].values()), cfg.machine)
            self.assertFalse(any(r.startswith("Trend/data/") and r != "Trend/data/new.csv" for r in state["files"]))
            note = read_note(cfg, cfg.machine)["files"]
            self.assertFalse(any(raw[4] for raw in note.values()), cfg.machine)
            self.assertFalse(any(rel in r for r in note for rel in rels))
            self.assertFalse((cfg.sync_dir / "backup").exists() and any((cfg.sync_dir / "backup").rglob("*.*")),
                             cfg.machine)

    # ---- checkpoints during a long import
    def _catch_up(self, n: int) -> list[str]:
        """The laptop has n new files staged for the desktop, its note listing them; the desktop has not run yet."""
        rels = [f"data/c/f{i:02}.csv" for i in range(n)]
        for i, rel in enumerate(rels):
            self.write(self.lap, rel, f"file {i}", age=600 + i)
        self.pc_run(self.lap)
        self.exchange()
        return rels

    def test_interrupted_import_resumes_and_loses_nothing(self) -> None:
        import shutil
        from unittest import mock

        from machine_sync import data_sync as ds
        from machine_sync.settings import Settings

        rels = self._catch_up(10)
        twin = Settings(home=self.tmp / "desk_twin", machine="desktop", repos=("Trend",), plain_roots={})
        shutil.copytree(self.desk.home, twin.home)  # the same PC, run without interruption
        now = self.tick()
        sync_data(twin, load_state(twin), read_peer_notes(twin), now)
        note_before = read_note(self.desk, "desktop")
        real_replace, calls = ds._replace, []

        def power_cut(*a, **k):
            if len(calls) == 7:
                raise RuntimeError("power cut")
            calls.append(a[1])
            return real_replace(*a, **k)

        with mock.patch.object(ds, "CHECKPOINT_FILES", 3), mock.patch.object(ds, "_replace", power_cut):
            with self.assertRaises(RuntimeError):
                sync_data(self.desk, load_state(self.desk), read_peer_notes(self.desk), now)
        self.assertEqual(sum(self.path(self.desk, r).exists() for r in rels), 7)
        saved = load_state(self.desk)["files"]
        self.assertEqual(sum(f"Trend/{r}" in saved for r in rels), 6)  # saved after the 3rd and the 6th
        self.assertEqual(read_note(self.desk, "desktop"), note_before)  # the note is written only at the end
        res = sync_data(self.desk, load_state(self.desk), read_peer_notes(self.desk), now)
        self.assertEqual(res.taken, 3)  # the 7th, written but not yet saved, is recognised as the laptop's version
        for i, rel in enumerate(rels):
            self.assertEqual(self.read(self.desk, rel), f"file {i}")
        self.assertEqual(load_state(self.desk), load_state(twin))
        self.assertEqual(read_note(self.desk, "desktop")["files"], read_note(twin, "desktop")["files"])
        self.assertEqual(self.outbox_files(self.desk), [])  # nothing sent back to the laptop

    def test_checkpoint_saves_only_files_on_disk(self) -> None:
        from unittest import mock

        from machine_sync import data_sync as ds
        from machine_sync.data_files import hash_file

        self.synced("data/gone1.csv", "a")
        self.synced("data/gone2.csv", "b")
        for rel in ("data/gone1.csv", "data/gone2.csv"):
            self.path(self.lap, rel).unlink()
        self.pc_run(self.lap)
        rels = self._catch_up(5)
        real_save, checks = ds.save_state, []

        def checked_save(cfg, state):
            if cfg is self.desk:
                for rel, e in state["files"].items():
                    path = cfg.home / rel
                    if e["del"]:
                        self.assertFalse(path.exists(), rel)
                    else:
                        self.assertTrue(path.is_file(), rel)
                        self.assertEqual(hash_file(path), e["h"], rel)
                checks.append(sum(f"Trend/{r}" in state["files"] for r in rels))
            real_save(cfg, state)

        with mock.patch.object(ds, "CHECKPOINT_FILES", 1), mock.patch.object(ds, "save_state", checked_save):
            res = self.pc_run(self.desk)
        self.assertEqual((res.taken, res.deleted), (5, 2))
        self.assertEqual(checks, [1, 2, 3, 4, 5, 5, 5, 5])  # 7 checkpoints (5 taken, 2 deleted), then the run's end
        self.assertEqual(load_state(self.desk)["deleted_today"]["n"], 2)
        # by time: CHECKPOINT_S since the last save, however few files
        rels = [f"data/t/g{i}.csv" for i in range(3)]
        for i, rel in enumerate(rels):
            self.write(self.lap, rel, f"g {i}")
        self.pc_run(self.lap)
        self.exchange()
        checks.clear()
        with mock.patch.object(ds, "CHECKPOINT_S", 0), mock.patch.object(ds, "save_state", checked_save):
            res = self.pc_run(self.desk)
        self.assertEqual(res.taken, 3)
        self.assertEqual(checks, [1, 2, 3, 3])

    def test_bare_repos_stay_data(self) -> None:
        """Ruling 12 Dec 2026: bare repos (foo.git) under data are raw source history and keep syncing; only a folder
        named .git is skipped."""
        for rel in ("data/fx/raw/dbn_trees.git/HEAD", "data/fx/raw/dbn_trees.git/objects/ab/cdef",
                    "data/sub/.git/HEAD"):
            self.write(self.lap, rel, "x")
        self.assertEqual(sorted(data_files(self.lap)), ["Trend/data/fx/raw/dbn_trees.git/HEAD",
                                                        "Trend/data/fx/raw/dbn_trees.git/objects/ab/cdef"])

    # ---- a run stopped after the import deleted files (review I-1)
    def _peer_deleted(self, rel: str) -> list:
        """rel synced, then deleted on the laptop and recorded there; the desktop holds the laptop's note."""
        self.synced(rel, "v1")
        self.path(self.lap, rel).unlink()
        for _ in range(2):
            self.pc_run(self.lap)
        self.exchange()
        raw = read_note(self.lap, "laptop")["files"][f"Trend/{rel}"]
        self.assertTrue(raw[4])
        return raw

    def _killed_after_import(self, cfg) -> None:
        """A run killed after its import, before any save (no checkpoint reached)."""
        from unittest import mock

        from machine_sync import data_sync as ds

        with mock.patch.object(ds, "refresh_outbox", side_effect=RuntimeError("power cut")):
            with self.assertRaises(RuntimeError):
                self.pc_run(cfg)

    def test_unrecorded_deletion_is_recorded_as_the_other_pcs(self) -> None:
        lap_del = self._peer_deleted("data/x.csv")
        self._killed_after_import(self.desk)
        self.assertFalse(self.path(self.desk, "data/x.csv").exists())
        self.assertFalse(load_state(self.desk)["files"]["Trend/data/x.csv"]["del"])  # deleted, not recorded
        self.pc_run(self.desk)  # at once: no STABLE_S wait
        e = load_state(self.desk)["files"]["Trend/data/x.csv"]
        self.assertEqual([e["h"], e["t"], e["m"], e["vv"], e["del"]], lap_del)
        self.assertEqual(load_state(self.desk)["deleted_today"]["n"], 1)

    def test_file_recreated_elsewhere_survives_an_unrecorded_deletion(self) -> None:
        self._peer_deleted("data/x.csv")
        self._killed_after_import(self.desk)
        self.write(self.lap, "data/x.csv", "v2 recreated on laptop", age=120)
        self.pc_run(self.lap)
        self.exchange()
        for _ in range(3):
            self.cycle(self.desk, self.lap)
        for cfg in (self.desk, self.lap):
            self.assertEqual(self.read(cfg, "data/x.csv"), "v2 recreated on laptop", cfg.machine)
            self.assertFalse(load_state(cfg)["files"]["Trend/data/x.csv"]["del"], cfg.machine)
        self.assertFalse((self.lap.sync_dir / "backup").exists() and any((self.lap.sync_dir / "backup").rglob("x*")))

    def test_interrupted_import_with_deletions_resumes_to_the_same_state(self) -> None:
        import shutil
        from unittest import mock

        from machine_sync import data_sync as ds
        from machine_sync.settings import Settings

        for rel in ("data/gone1.csv", "data/gone2.csv"):
            self.synced(rel, rel)
        for rel in ("data/gone1.csv", "data/gone2.csv"):
            self.path(self.lap, rel).unlink()
        self.pc_run(self.lap)
        rels = self._catch_up(4)  # the laptop's second run records the deletions too
        twin = Settings(home=self.tmp / "desk_twin", machine="desktop", repos=("Trend",), plain_roots={})
        shutil.copytree(self.desk.home, twin.home)
        now = self.tick()
        sync_data(twin, load_state(twin), read_peer_notes(twin), now)
        real_replace, calls = ds._replace, []

        def power_cut(*a, **k):
            if len(calls) == 5:  # 4 takes and the first deletion done; checkpoints after the 3rd only
                raise RuntimeError("power cut")
            calls.append(a[1])
            return real_replace(*a, **k)

        with mock.patch.object(ds, "CHECKPOINT_FILES", 3), mock.patch.object(ds, "_replace", power_cut):
            with self.assertRaises(RuntimeError):
                sync_data(self.desk, load_state(self.desk), read_peer_notes(self.desk), now)
        self.assertEqual(sum(not self.path(self.desk, r).exists() for r in ("data/gone1.csv", "data/gone2.csv")), 1)
        res = sync_data(self.desk, load_state(self.desk), read_peer_notes(self.desk), now)
        self.assertEqual((res.taken, res.deleted), (0, 1))
        for rel in rels:
            self.assertTrue(self.path(self.desk, rel).exists())
        self.assertEqual(load_state(self.desk), load_state(twin))
        self.assertEqual(read_note(self.desk, "desktop")["files"], read_note(twin, "desktop")["files"])
        self.assertEqual(self.outbox_files(self.desk), [])

    def test_failed_checkpoint_does_not_stop_the_import(self) -> None:
        from unittest import mock

        from machine_sync import data_sync as ds

        rels = self._catch_up(4)
        real, calls = ds.save_state, []

        def held_open(cfg, state):
            calls.append(1)
            if len(calls) == 1:
                raise PermissionError(13, "held open by another process")
            real(cfg, state)

        with mock.patch.object(ds, "CHECKPOINT_FILES", 2), mock.patch.object(ds, "save_state", held_open):
            res = self.pc_run(self.desk)
        self.assertEqual(res.taken, 4)
        self.assertTrue(all(self.path(self.desk, r).exists() for r in rels))
        self.assertTrue(all(f"Trend/{r}" in load_state(self.desk)["files"] for r in rels))
        self.assertTrue(any("progress save failed" in s for s in res.skipped), res.skipped)

    def test_state_is_on_disk_before_it_replaces_the_old(self) -> None:
        from unittest import mock

        from machine_sync import data_sync as ds

        events = []
        real_fsync, real_replace = os.fsync, os.replace
        with mock.patch.object(ds.os, "fsync", side_effect=lambda fd: (events.append("fsync"), real_fsync(fd))), \
                mock.patch.object(ds.os, "replace", side_effect=lambda a, b: (events.append("replace"),
                                                                              real_replace(a, b))):
            ds.save_state(self.desk, load_state(self.desk))
        self.assertEqual(events, ["fsync", "replace"])

    # ---- _unrecorded_take (review M-3)
    def test_first_run_identical_copy_is_the_peers_version(self) -> None:
        self.write(self.lap, "data/f.csv", "same", age=900)
        self.pc_run(self.lap)
        self.exchange()
        src, dst = self.path(self.lap, "data/f.csv"), self.path(self.desk, "data/f.csv")
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())
        st = src.stat()
        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.pc_run(self.desk)
        e = load_state(self.desk)["files"]["Trend/data/f.csv"]
        self.assertEqual(e["vv"], read_note(self.lap, "laptop")["files"]["Trend/data/f.csv"][3])
        self.assertEqual(self.outbox_files(self.desk), [])

    def test_restored_older_version_is_a_change_made_here(self) -> None:
        """Regression guard: restoring v1 (its bytes and write time) after taking v2 is a change made here."""
        p = self.write(self.lap, "data/r.csv", "v1", age=3000)
        v1 = p.stat().st_mtime_ns
        self.cycle(self.lap, self.desk)
        self.write(self.lap, "data/r.csv", "v2", age=900)
        self.cycle(self.lap, self.desk)
        self.assertEqual(self.read(self.desk, "data/r.csv"), "v2")
        d = self.path(self.desk, "data/r.csv")
        d.write_text("v1")
        os.utime(d, ns=(v1, v1))
        for _ in range(2):
            self.cycle(self.desk, self.lap)
        self.assertEqual(self.read(self.lap, "data/r.csv"), "v1")
        self.assertIn("desktop", load_state(self.desk)["files"]["Trend/data/r.csv"]["vv"])

    def test_unrecorded_take_ignores_unreadable_entries(self) -> None:
        from machine_sync.data_sync import _unrecorded_take

        good = {"h": "abc", "t": 100.0, "m": "laptop", "vv": {"laptop": 100.0}, "del": False}
        bad = {"h": "abc", "t": 100.0, "m": "vps", "vv": {"vps": "not a stamp"}, "del": False}
        self.assertIs(_unrecorded_take(None, "abc", 100.0, [good, bad]), good)
        self.assertIs(_unrecorded_take(None, "abc", 100.0, [bad, good]), good)
