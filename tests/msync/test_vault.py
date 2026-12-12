"""The vault on temp folders as "drives": dedupe, packs and large objects, a pulled drive, the budget, the hash cache,
the index cache, verify, restore, manifests, Git bundles, the lock, and what never reaches the drive."""
import gzip
import hashlib
import json
import os
import time
import zipfile
from pathlib import Path
from unittest import mock

from machine_sync import vault as vault_mod
from machine_sync import vault_backup
from machine_sync.settings import Settings
from machine_sync.vault import Vault, VaultError, VaultLocked, check_manifest, find_vault, init_vault
from machine_sync.vault_backup import backup
from msync.helpers import TempDirCase, _identity, run

SMALL, TARGET = 1000, 4000  # objects of 1000 bytes or more are "large"; a pack is sealed at about 4000 bytes


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class VaultCase(TempDirCase):
    def setUp(self) -> None:
        super().setUp()
        self.cfg = Settings(home=self.tmp / "pc", machine="desktop", repos=(), plain_roots={"Data": []})
        self.drive = self.tmp / "drive"
        self.drive.mkdir()
        self.vault = init_vault(self.drive, pack_max_object=SMALL, pack_target=TARGET)
        self.now = time.time() + 1000  # every file written below is older than STABLE_S at this time

    def write(self, rel: str, data: bytes | str, age: float = 600) -> Path:
        p = self.cfg.home / "Data" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data if isinstance(data, bytes) else data.encode())
        os.utime(p, (self.now - age, self.now - age))
        return p

    def open_vault(self) -> Vault:
        return Vault(self.vault.path, pack_max_object=SMALL, pack_target=TARGET)

    def run_backup(self, **kw):
        self.now += 61
        return backup(self.cfg, self.open_vault(), now=self.now, **kw)

    def snapshots(self) -> list[Path]:
        return self.open_vault().snapshots("desktop")

    def latest(self) -> dict:
        return self.open_vault().latest("desktop")

    def members(self) -> list[zipfile.ZipInfo]:
        out = []
        for p in sorted((self.vault.path / "packs").glob("*.zip")):
            with zipfile.ZipFile(p) as zf:
                out += zf.infolist()
        return out


class StoreTest(VaultCase):
    def test_same_content_at_two_paths_is_stored_once(self) -> None:
        self.write("a/x.csv", "1,2,3\n")
        self.write("b/copy.csv", "1,2,3\n")
        res = self.run_backup()
        self.assertTrue(res.complete, res.error)
        files = self.latest()["files"]
        self.assertEqual(files["Data/a/x.csv"][0], files["Data/b/copy.csv"][0])
        self.assertEqual(res.new_objects, 1)
        self.assertEqual([m.filename for m in self.members()], [sha(b"1,2,3\n")])

    def test_small_objects_go_to_packs_compressed_when_it_helps_large_ones_to_objects(self) -> None:
        text = ("date,value\n" + "2026-12-13,1.2345\n" * 40).encode()[:900]
        noise = os.urandom(600)
        big = os.urandom(SMALL + 500)
        self.write("t.csv", text)
        self.write("n.bin", noise)
        self.write("big.parquet", big)
        self.assertTrue(self.run_backup().complete)
        kinds = {m.filename: m.compress_type for m in self.members()}
        self.assertEqual(kinds, {sha(text): zipfile.ZIP_DEFLATED, sha(noise): zipfile.ZIP_STORED})
        self.assertEqual((self.vault.path / "objects" / sha(big)[:2] / sha(big)).read_bytes(), big)
        self.assertEqual(list((self.vault.path / "packs").glob("*.tmp")), [])

    def test_a_pack_is_sealed_at_its_target_size(self) -> None:
        for i in range(12):
            self.write(f"f{i}.bin", os.urandom(900))
        self.assertTrue(self.run_backup().complete)
        packs = list((self.vault.path / "packs").glob("*.zip"))
        self.assertGreaterEqual(len(packs), 2)
        self.assertEqual(len(self.members()), 12)

    def test_a_pulled_drive_leaves_no_pack_or_snapshot_and_the_next_run_completes(self) -> None:
        for i in range(5):
            self.write(f"f{i}.csv", f"row {i}\n")
        real_add, calls = vault_mod._Pack.add, []

        def add_then_fail(pack, sha_, data):
            calls.append(sha_)
            if len(calls) == 3:
                raise OSError(5, "The device is not ready")  # the drive pulled mid-pack
            return real_add(pack, sha_, data)

        with mock.patch.object(vault_mod._Pack, "add", add_then_fail):
            res = self.run_backup()
        self.assertFalse(res.complete)
        self.assertIn("not ready", res.error)
        self.assertEqual(list((self.vault.path / "packs").glob("*.zip")), [])
        self.assertEqual(self.snapshots(), [])
        self.assertFalse((self.vault.path / "lock").exists())
        (self.vault.path / "packs" / "left-by-a-pulled-drive.zip.tmp").write_bytes(b"PK half")  # as a real pull would
        res = self.run_backup()
        self.assertTrue(res.complete, res.error)
        self.assertEqual(len(self.latest()["files"]), 5)
        self.assertEqual(list((self.vault.path / "packs").glob("*.tmp")), [])
        self.assertTrue(self.open_vault().verify().ok)

    def test_a_budget_stop_keeps_sealed_packs_and_only_a_complete_run_writes_a_snapshot(self) -> None:
        for i in range(10):
            self.write(f"f{i}.bin", os.urandom(300))
        ticks = iter(range(10_000))
        res = self.run_backup(budget_s=8, clock=lambda: float(next(ticks)))
        self.assertFalse(res.complete)
        self.assertIsNone(res.error)
        self.assertEqual(self.snapshots(), [])
        first = res.new_objects
        self.assertGreater(first, 0)
        self.assertLess(first, 10)
        self.assertEqual(len(self.members()), first)  # what it stored is sealed, not lost
        res = self.run_backup()
        self.assertTrue(res.complete)
        self.assertEqual(res.new_objects, 10 - first)  # continued where it stopped
        self.assertEqual(len(self.snapshots()), 1)
        self.assertEqual(len(self.latest()["files"]), 10)

    def test_an_unchanged_second_run_reads_no_file_and_writes_no_snapshot(self) -> None:
        self.write("a.csv", "a\n")
        self.write("big.bin", os.urandom(SMALL * 2))
        self.assertIsNotNone(self.run_backup().snapshot)

        def no_reading(*_a, **_k):
            raise AssertionError("a file's content was read")

        with mock.patch.object(vault_backup, "_read_bytes", no_reading), \
                mock.patch.object(vault_backup, "_hash_path", no_reading), \
                mock.patch.object(vault_mod, "_read_source", no_reading):
            res = self.run_backup()
        self.assertTrue(res.complete, res.error)
        self.assertIsNone(res.snapshot)
        self.assertEqual((res.hashed, res.new_objects), (0, 0))
        self.assertEqual(len(self.snapshots()), 1)

    def test_a_change_makes_a_new_snapshot_and_the_old_version_stays(self) -> None:
        self.write("a.csv", "old\n")
        self.run_backup()
        self.write("a.csv", "new\n", age=300)
        self.assertIsNotNone(self.run_backup().snapshot)
        snaps = self.snapshots()
        self.assertEqual(len(snaps), 2)
        out = self.tmp / "old"
        rep = self.open_vault().restore(Vault.read_snapshot(snaps[0]), "Data/a.csv", out)
        self.assertEqual(rep.written, ["Data/a.csv"])
        self.assertEqual((out / "Data" / "a.csv").read_bytes(), b"old\n")

    def test_a_file_being_written_keeps_the_last_snapshots_version(self) -> None:
        self.write("a.csv", "v1\n")
        self.run_backup()
        self.write("a.csv", "v2 half\n", age=-5000)  # changed just now (as the run sees it)
        res = self.run_backup()
        self.assertEqual(res.unstable, 1)
        self.assertEqual(self.latest()["files"]["Data/a.csv"][0], sha(b"v1\n"))

    def test_the_index_cache_is_rebuilt_when_deleted_or_stale(self) -> None:
        self.write("a.csv", "a\n")
        self.write("b.csv", "b\n")
        self.run_backup()
        index = self.vault.path / "index" / "packs.json"
        self.assertTrue(index.is_file())
        index.unlink()
        v = self.open_vault()
        self.assertTrue(v.has(sha(b"a\n")))
        index.write_text(json.dumps({"packs": {"gone": {"size": 1, "objects": ["0" * 64]}}}))
        v = self.open_vault()
        self.assertTrue(v.has(sha(b"b\n")))
        self.assertFalse(v.has("0" * 64))
        self.write("c.csv", "c\n")
        res = self.run_backup()
        self.assertEqual(res.new_objects, 1)  # a and b were found in the rebuilt index, not stored again
        doc = json.loads(index.read_text())
        self.assertNotIn("gone", doc["packs"])
        self.assertEqual(sum(len(e["objects"]) for e in doc["packs"].values()), 3)


class ReadBackTest(VaultCase):
    def setUp(self) -> None:
        super().setUp()
        self.small = b"a,b\n1,2\n"
        self.big = os.urandom(SMALL * 3)
        self.write("s.csv", self.small)
        self.write("deep/big.bin", self.big)
        self.run_backup()

    def corrupt_member(self, member_sha: str) -> None:
        for p in (self.vault.path / "packs").glob("*.zip"):
            with zipfile.ZipFile(p) as zf:
                names = {i.filename: i for i in zf.infolist()}
            if member_sha in names:
                info = names[member_sha]
                raw = bytearray(p.read_bytes())
                start = info.header_offset + 30 + len(info.filename.encode()) + len(info.extra)
                raw[start] ^= 0xFF
                p.write_bytes(bytes(raw))
                return
        raise AssertionError("member not found")

    def corrupt_object(self, obj_sha: str) -> None:
        p = self.vault.path / "objects" / obj_sha[:2] / obj_sha
        raw = bytearray(p.read_bytes())
        raw[10] ^= 0xFF
        p.write_bytes(bytes(raw))

    def test_verify_passes_on_a_good_vault(self) -> None:
        rep = self.open_vault().verify()
        self.assertTrue(rep.ok, rep.errors)
        self.assertEqual(rep.objects, 2)

    def test_verify_finds_a_corrupted_pack_member(self) -> None:
        self.corrupt_member(sha(self.small))
        rep = self.open_vault().verify()
        self.assertFalse(rep.ok)
        self.assertIn(sha(self.small)[:12], " ".join(rep.errors))

    def test_verify_finds_a_corrupted_large_object(self) -> None:
        self.corrupt_object(sha(self.big))
        rep = self.open_vault().verify()
        self.assertEqual(len(rep.errors), 1)
        self.assertIn(sha(self.big)[:12], rep.errors[0])

    def test_verify_finds_a_snapshot_naming_a_missing_object(self) -> None:
        p = self.vault.path / "objects" / sha(self.big)[:2] / sha(self.big)
        p.unlink()
        rep = self.open_vault().verify()
        self.assertTrue(any("missing" in e for e in rep.errors), rep.errors)

    def test_restore_writes_the_exact_bytes(self) -> None:
        out = self.tmp / "out"
        rep = self.open_vault().restore(self.latest(), "Data", out)
        self.assertEqual(sorted(rep.written), ["Data/deep/big.bin", "Data/s.csv"])
        self.assertEqual((out / "Data" / "s.csv").read_bytes(), self.small)
        self.assertEqual((out / "Data" / "deep" / "big.bin").read_bytes(), self.big)
        again = self.open_vault().restore(self.latest(), "Data", out)
        self.assertEqual(len(again.same), 2)

    def test_restore_refuses_content_that_does_not_match_its_sha(self) -> None:
        self.corrupt_object(sha(self.big))
        self.corrupt_member(sha(self.small))
        out = self.tmp / "out"
        rep = self.open_vault().restore(self.latest(), "", out)
        self.assertEqual(rep.written, [])
        self.assertEqual(len(rep.refused), 2)
        self.assertFalse((out / "Data" / "deep" / "big.bin").exists())
        self.assertFalse((out / "Data" / "s.csv").exists())
        self.assertEqual([p for p in out.rglob("*") if p.is_file()], [])

    def test_restore_keeps_a_different_file_unless_told_to_overwrite(self) -> None:
        out = self.tmp / "out"
        (out / "Data").mkdir(parents=True)
        (out / "Data" / "s.csv").write_bytes(b"mine")
        rep = self.open_vault().restore(self.latest(), "Data/s.csv", out)
        self.assertEqual(rep.kept, ["Data/s.csv"])
        self.assertEqual((out / "Data" / "s.csv").read_bytes(), b"mine")
        self.open_vault().restore(self.latest(), "Data/s.csv", out, overwrite=True)
        self.assertEqual((out / "Data" / "s.csv").read_bytes(), self.small)

    def test_check_manifest_reports_match_missing_and_mismatch(self) -> None:
        manifest = self.tmp / "MANIFEST.csv"
        manifest.write_text("path,source,bytes,sha256,how\n"
                            f"s.csv,x,8,{sha(self.small)},copy\n"
                            f"deep/big.bin,x,1,{'0' * 64},copy\n"
                            f"nowhere.csv,x,1,{sha(self.small)},copy\n", encoding="utf-8")
        rep = check_manifest(self.latest(), manifest, "Data")
        self.assertEqual(rep.match, ["Data/s.csv"])
        self.assertEqual(rep.mismatch, ["Data/deep/big.bin"])
        self.assertEqual(rep.missing, ["Data/nowhere.csv"])
        self.assertFalse(rep.ok)

    def test_snapshot_is_gzipped_json_listing_sha_size_and_mtime(self) -> None:
        snap = self.snapshots()[0]
        doc = json.loads(gzip.decompress(snap.read_bytes()))
        st = (self.cfg.home / "Data" / "s.csv").stat()
        self.assertEqual(doc["files"]["Data/s.csv"], [sha(self.small), st.st_size, st.st_mtime_ns])
        self.assertEqual(doc["machine"], "desktop")


class SecretsTest(VaultCase):
    def test_credentials_and_env_files_never_reach_the_vault(self) -> None:
        self.write("JPMQS.txt", "client_id=SECRET\n")
        self.write("sub/.env", "TOKEN=SECRET\n")
        self.write("a.csv", "1\n")
        self.assertTrue(self.run_backup().complete)
        self.assertEqual(list(self.latest()["files"]), ["Data/a.csv"])
        v = self.open_vault()
        self.assertFalse(v.has(sha(b"client_id=SECRET\n")))
        self.assertFalse(v.has(sha(b"TOKEN=SECRET\n")))
        for p in self.vault.path.rglob("*"):
            if p.is_file():
                raw = p.read_bytes()
                if p.suffix == ".zip":
                    with zipfile.ZipFile(p) as zf:
                        raw += b"".join(zf.read(n) for n in zf.namelist())
                self.assertNotIn(b"SECRET", raw, p)


class GitBundleTest(VaultCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = self.cfg.home / "R"
        self.repo.mkdir(parents=True)
        run(self.repo, "init", "-b", "main")
        _identity(self.repo)
        (self.repo / "code.py").write_text("x = 1\n")
        run(self.repo, "add", ".")
        run(self.repo, "commit", "-m", "local only commit")
        self.cfg = Settings(home=self.cfg.home, machine="desktop", repos=("R",), plain_roots={"Data": []})
        self.write("a.csv", "1\n")

    def test_a_bundle_is_made_once_per_refs_change_and_restores_with_git_clone(self) -> None:
        res = self.run_backup()
        self.assertEqual(res.bundles, 1, res.unreadable)
        first = self.latest()["git"]["R"]
        res = self.run_backup()
        self.assertEqual((res.bundles, res.new_objects), (0, 0))
        self.assertIsNone(res.snapshot)
        (self.repo / "code.py").write_text("x = 2\n")
        run(self.repo, "commit", "-am", "second local commit")
        res = self.run_backup()
        self.assertEqual(res.bundles, 1)
        self.assertNotEqual(self.latest()["git"]["R"][0], first[0])
        bundle = self.tmp / "R.bundle"
        self.open_vault().save_object(self.latest()["git"]["R"][0], bundle)
        run(self.tmp, "clone", str(bundle), "restored")
        self.assertIn("second local commit", run(self.tmp / "restored", "log", "--oneline"))
        self.assertEqual((self.tmp / "restored" / "code.py").read_text(), "x = 2\n")

    def test_a_repo_directly_under_a_plain_root_is_bundled(self) -> None:
        nested = self.cfg.home / "Data" / "fxmgt"
        nested.mkdir(parents=True)
        run(nested, "init", "-b", "main")
        _identity(nested)
        (nested / "n.txt").write_text("n\n")
        run(nested, "add", ".")
        run(nested, "commit", "-m", "nested")
        self.run_backup()
        self.assertEqual(sorted(self.latest()["git"]), ["Data/fxmgt", "R"])


class LockTest(VaultCase):
    def test_a_second_writer_is_refused(self) -> None:
        self.open_vault().lock("desktop")
        with self.assertRaises(VaultLocked):
            self.open_vault().lock("laptop")
        res = self.run_backup()
        self.assertIn("in use", res.error)
        self.assertTrue((self.vault.path / "lock").exists())  # the holder's lock is left alone

    def test_a_stale_lock_expires(self) -> None:
        old = time.time() - 7 * 3600
        (self.vault.path / "lock").write_text(json.dumps({"machine": "laptop", "pid": 1, "started": old}))
        v = self.open_vault()
        v.lock("desktop")
        v.unlock()
        self.assertFalse((self.vault.path / "lock").exists())

    def test_a_lock_of_this_pc_whose_process_ended_expires(self) -> None:
        import socket

        (self.vault.path / "lock").write_text(json.dumps({"machine": "desktop", "host": socket.gethostname(),
                                                          "pid": 99999999, "started": time.time()}))
        v = self.open_vault()
        v.lock("desktop")
        v.unlock()


class FindTest(VaultCase):
    def test_found_on_a_listed_root_preferring_the_remembered_id(self) -> None:
        other = self.tmp / "other"
        other.mkdir()
        second = init_vault(other)
        empty = self.tmp / "empty"
        empty.mkdir()
        self.assertEqual(find_vault([empty, self.drive, other], prefer_id=second.id).id, second.id)
        self.assertEqual(find_vault([empty, self.drive, other]).id, self.vault.id)
        self.assertIsNone(find_vault([empty]))

    def test_init_refuses_an_existing_vault(self) -> None:
        with self.assertRaises(VaultError):
            init_vault(self.drive)

    def test_a_broken_vault_is_skipped(self) -> None:
        (self.vault.path / "VAULT.json").write_text("{not json")
        self.assertIsNone(find_vault([self.drive]))
