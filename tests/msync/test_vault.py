"""The vault on temp folders as "drives": dedupe, packs and large objects, a pulled drive, the budget, the hash cache,
the index cache, verify, restore, manifests, Git bundles, the lock, and what never reaches the drive."""
import gzip
import hashlib
import io
import json
import os
import subprocess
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


class MediaError(OSError):
    """What Windows raises for a bad sector (ERROR_CRC)."""
    winerror = 23


class _SectorReader:
    """An open file with one bad 4 KiB sector at `bad`: any read touching it fails with ERROR_CRC, every time."""
    def __init__(self, raw, bad: int) -> None:
        self.raw, self.bad = raw, bad

    def __enter__(self):
        return self

    def __exit__(self, *a) -> None:
        self.raw.close()

    def fileno(self) -> int:
        return self.raw.fileno()

    def seek(self, pos: int) -> None:
        self.raw.seek(pos)

    def read(self, n: int) -> bytes:
        pos = self.raw.tell()
        if pos < self.bad + 4096 and pos + n > self.bad:
            raise MediaError(22, "Data error (cyclic redundancy check)")
        return self.raw.read(n)


def bad_sector_at(bad: int):
    """Path.open hands out files with a bad sector at offset `bad` (what the salvage reads through)."""
    real_open = Path.open
    return mock.patch.object(Path, "open", autospec=True,
                             side_effect=lambda p, *a, **kw: _SectorReader(real_open(p, *a, **kw), bad))


class _BadSector(io.BytesIO):
    """An open file whose reads meet a bad sector."""
    def read(self, *_a) -> bytes:
        raise MediaError(22, "The file or directory is corrupted and unreadable")


def rot_member(pack: Path, member: str) -> None:
    """Flip one byte inside a pack member's data (bit rot, a torn write)."""
    with zipfile.ZipFile(pack) as zf:
        info = zf.getinfo(member)
    raw = bytearray(pack.read_bytes())
    raw[info.header_offset + 30 + len(info.filename.encode()) + len(info.extra)] ^= 0xFF
    pack.write_bytes(bytes(raw))


class VaultCase(TempDirCase):
    def setUp(self) -> None:
        super().setUp()
        pause = mock.patch.object(vault_mod, "MEDIA_RETRY_S", 0)
        pause.start()
        self.addCleanup(pause.stop)
        self.cfg = Settings(home=self.tmp / "pc", machine="desktop", repos=(), plain_roots={"Data": []})
        self.drive = self.tmp / "drive"
        self.drive.mkdir()
        self.vault = init_vault(self.drive, pack_max_object=SMALL, pack_target=TARGET, min_free=0)
        self.now = time.time() + 1000  # every file written below is older than STABLE_S at this time

    def write(self, rel: str, data: bytes | str, age: float = 600) -> Path:
        p = self.cfg.home / "Data" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data if isinstance(data, bytes) else data.encode())
        os.utime(p, (self.now - age, self.now - age))
        return p

    def open_vault(self) -> Vault:
        return Vault(self.vault.path, pack_max_object=SMALL, pack_target=TARGET, min_free=0)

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


class AlsoTest(VaultCase):
    """VAULT_ALSO: files the vault keeps although the sync skips them."""
    ALSO = {"MarcoSynegy/fxmgt/docs/evidence/": ["*.log", "*"], "MarcoSynegy/data/": ["*.log"]}

    def setUp(self) -> None:
        super().setUp()
        self.cfg = Settings(home=self.cfg.home, machine="desktop", repos=(), plain_roots={"MarcoSynegy": []})

    def put(self, rel: str, text: str = "x\n") -> None:
        p = self.cfg.home / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text.encode())  # exact bytes (no CRLF)

    def test_listed_logs_are_kept_and_nothing_secret_or_skipped_is(self) -> None:
        keep = ["MarcoSynegy/fxmgt/docs/evidence/requests.log", "MarcoSynegy/fxmgt/docs/evidence/sub/FETCH.LOG",
                "MarcoSynegy/data/fx/raw/fetch.log"]
        never = ["MarcoSynegy/fxmgt/docs/evidence/JPMQS.txt", "MarcoSynegy/fxmgt/docs/evidence/.env",
                 "MarcoSynegy/fxmgt/docs/evidence/api.key", "MarcoSynegy/fxmgt/docs/evidence/credentials_x.json",
                 "MarcoSynegy/fxmgt/docs/evidence/run.log.tmp", "MarcoSynegy/fxmgt/docs/evidence/a.db-wal",
                 "MarcoSynegy/fxmgt/docs/evidence/.venv/x.log", "MarcoSynegy/data/logs/run.log",
                 "MarcoSynegy/data/.git/x.log", "MarcoSynegy/other/run.log"]
        for rel in keep + never:
            self.put(rel, f"SECRET {rel}\n" if rel in never else "ok\n")
        from machine_sync.data_files import data_files
        self.assertEqual(sorted(set(data_files(self.cfg, also=self.ALSO)) & set(keep + never)), sorted(keep))
        self.assertEqual(set(data_files(self.cfg)) & set(keep + never), set())  # the sync itself keeps none
        with mock.patch.object(vault_backup, "VAULT_ALSO", self.ALSO):
            self.assertTrue(self.run_backup().complete)
        self.assertEqual(sorted(set(self.latest()["files"]) & set(keep + never)), sorted(keep))
        for p in self.vault.path.rglob("*"):
            if p.is_file():
                raw = p.read_bytes()
                if p.suffix == ".zip":
                    with zipfile.ZipFile(p) as zf:
                        raw += b"".join(zf.read(n) for n in zf.namelist())
                self.assertNotIn(b"SECRET", raw, p)

    def test_a_repos_ignored_files_use_paths_from_home(self) -> None:
        from machine_sync.data_files import skipped
        also = {"R/docs/": ["*.log"]}
        self.assertFalse(skipped("docs/a.log", also, "R/"))
        self.assertTrue(skipped("docs/a.log", also, "S/"))
        self.assertTrue(skipped("docs/a.log"))
        self.assertTrue(skipped("docs/JPMQS.txt", {"R/docs/": ["*"]}, "R/"))
        self.assertTrue(skipped("config/local.yaml", {"R/": ["*.yaml"]}, "R/"))  # the sync's local config stays out
        self.assertFalse(skipped("config/other.yaml", {"R/": ["*.yaml"]}, "R/"))

    def test_one_secret_name_list_serves_the_sync_and_the_vault(self) -> None:
        from machine_sync import data_files as df
        for name in ("JPMQS.txt", ".env", ".env.local", "a.pem", "x.key", "credentials_a.json", "token.json",
                     "secrets.toml"):
            self.assertTrue(df.SECRET_FILE.match(name), name)
            self.assertTrue(df.SKIP_FILE.match(name), name)
        self.assertIn(df.SECRET_NAMES, df.SKIP_FILE.pattern)

    LOG = "MarcoSynegy/data/fx/requests.log"

    def also_backup(self):
        with mock.patch.object(vault_backup, "VAULT_ALSO", {"MarcoSynegy/data/": ["*.log"]}):
            return self.run_backup()

    def rewrite(self, rel: str, text: str) -> None:
        self.put(rel, text)
        self.now += 3 * vault_backup.STABLE_S
        os.utime(self.cfg.home / rel, (self.now - 2 * vault_backup.STABLE_S,) * 2)

    def assert_refused(self, res, clean: str, secret: bytes) -> None:
        self.assertEqual(res.refused, [self.LOG])
        self.assertIn(f"refused: possible secret in {self.LOG}", res.line())
        self.assertNotIn(secret.decode(), res.line())
        self.assertEqual(self.latest()["files"][self.LOG][0], sha(clean.encode()))  # the previous version kept
        for p in self.vault.path.rglob("*"):
            if p.is_file():
                raw = p.read_bytes()
                if p.suffix == ".zip":
                    with zipfile.ZipFile(p) as zf:
                        raw += b"".join(zf.read(n) for n in zf.namelist())
                self.assertNotIn(secret, raw, p)

    def test_a_log_with_an_unredacted_key_is_refused_and_its_last_version_kept(self) -> None:
        clean = "GET /series?api_key=REDACTED&id=1\nGET /x?api_key=xxxxxxxxxxxxxxxxxxxx\n"
        self.put(self.LOG, clean)
        res = self.also_backup()
        self.assertEqual(res.refused, [])
        self.assertIn(self.LOG, self.latest()["files"])
        for line, secret in (("GET /series?api_key=FAKEkey0123456789abcdef&id=1\n", b"FAKEkey0123456789abcdef"),
                             ("Authorization: Bearer FAKEtokenFAKEtoken0123456789\n", b"FAKEtokenFAKEtoken0123456789"),
                             ('{"client_secret": "FAKE_secret_0123456789"}\n', b"FAKE_secret_0123456789")):
            self.rewrite(self.LOG, clean + line)
            self.assert_refused(self.also_backup(), clean, secret)

    def test_a_log_holding_a_value_from_jpmqs_is_refused(self) -> None:
        self.put("MarcoSynegy/JPMQS.txt", "[FRED]\napi_key: fakefred0123456789\n\n[DataQuery]\n"
                                          "client_secret = Zz-fake.secret/value!\nurl: https://example.invalid/x\n")
        clean = "fetched FRED ok\n"
        self.put(self.LOG, clean)
        self.also_backup()
        self.rewrite(self.LOG, clean + "debug: secret was Zz-fake.secret/value! oops\n")
        res = self.also_backup()
        self.assert_refused(res, clean, b"Zz-fake.secret/value!")
        self.assertNotIn("MarcoSynegy/JPMQS.txt", self.latest()["files"])

    def test_a_missing_or_unreadable_jpmqs_never_stops_the_run(self) -> None:
        self.put(self.LOG, "fetched ok\n")
        self.assertTrue(self.also_backup().complete)  # no JPMQS.txt
        (self.cfg.home / "MarcoSynegy" / "JPMQS.txt").mkdir()  # a folder: reading it fails
        self.rewrite(self.LOG, "fetched ok again\n")
        res = self.also_backup()
        self.assertTrue(res.complete, res.error)
        self.assertEqual(res.refused, [])
        self.assertEqual(self.latest()["files"][self.LOG][0], sha(b"fetched ok again\n"))

    def test_a_large_log_is_scanned_across_its_chunk_edges(self) -> None:
        clean = "x" * (SMALL * 3) + "\n"
        self.put(self.LOG, clean)
        with mock.patch.object(vault_backup, "CHUNK", 64):
            self.also_backup()
            leak = b"api_key=FAKEkey0123456789abcdef"
            body = clean[:SMALL] + "z" * (64 - SMALL % 64 - 5) + leak.decode() + clean[SMALL:]  # across an edge
            self.rewrite(self.LOG, body)
            self.assert_refused(self.also_backup(), clean, leak)

    def test_the_sync_skipped_files_of_normal_data_are_not_scanned(self) -> None:
        self.put("MarcoSynegy/data/a.csv", "note,api_key=FAKEkey0123456789abcdef\n")  # data the sync carries anyway
        with mock.patch.object(vault_backup, "possible_secret", side_effect=AssertionError("scanned")):
            res = self.also_backup()
        self.assertTrue(res.complete, res.error)
        self.assertIn("MarcoSynegy/data/a.csv", self.latest()["files"])

    def test_the_shipped_list_keeps_the_benchmark_evidence_logs(self) -> None:
        from machine_sync.settings import VAULT_ALSO
        self.put("MarcoSynegy/fxmgt/docs/theme1/benchmark_evidence/x/requests.log")
        self.put("MarcoSynegy/fxmgt/docs/theme1/benchmark_evidence/JPMQS.txt", "SECRET\n")
        self.assertTrue(self.run_backup().complete)
        self.assertIn("MarcoSynegy/fxmgt/docs/theme1/benchmark_evidence/x/requests.log", self.latest()["files"])
        self.assertNotIn("MarcoSynegy/fxmgt/docs/theme1/benchmark_evidence/JPMQS.txt", self.latest()["files"])
        self.assertIn("MarcoSynegy/data_staging/", VAULT_ALSO)


class GitBundleTest(VaultCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = self.cfg.home / "R"
        self.repo.mkdir(parents=True)
        run(self.repo, "init", "-b", "main")
        _identity(self.repo)
        (self.repo / ".gitignore").write_text(".env\nJPMQS.txt\ndata/\n")
        self.commit("code.py", "x = 1\n", "first local commit")
        self.cfg = Settings(home=self.cfg.home, machine="desktop", repos=("R",), plain_roots={"Data": []})
        self.write("a.csv", "1\n")

    def commit(self, name: str, text: str, message: str) -> None:
        (self.repo / name).write_text(text)
        run(self.repo, "add", ".")
        run(self.repo, "commit", "-m", message)

    def chain(self, name: str = "R") -> list:
        return self.latest()["git"][name]["chain"]

    def restored(self, name: str = "R") -> Path:
        out = self.tmp / f"restored-{name}-{len(list(self.tmp.glob('restored-*')))}"
        vault_backup.restore_git(self.open_vault(), self.latest()["git"][name], out)
        return out

    def test_bundles_are_incremental_and_restore_git_rebuilds_the_repo(self) -> None:
        res = self.run_backup()
        self.assertEqual(res.bundles, 1, res.unreadable)
        self.assertEqual(len(self.chain()), 1)
        res = self.run_backup()
        self.assertEqual((res.bundles, res.new_objects), (0, 0))
        self.assertIsNone(res.snapshot)
        self.commit("code.py", "x = 2\n", "second local commit")
        res = self.run_backup()
        self.assertEqual(res.bundles, 1)
        chain = self.chain()
        self.assertEqual(len(chain), 2)
        inc = self.tmp / "inc.bundle"
        self.open_vault().save_object(chain[1][0], inc)
        header = inc.read_bytes().split(b"\n\n")[0]
        self.assertIn(b"\n-", header)  # an increment: it names the commit it builds on (a prerequisite)
        out = self.restored()
        log = run(out, "log", "--oneline", "main")
        self.assertIn("second local commit", log)
        self.assertIn("first local commit", log)
        self.assertEqual((out / "code.py").read_text(), "x = 2\n")
        self.assertEqual(run(out, "symbolic-ref", "HEAD"), "refs/heads/main")
        self.assertEqual(run(out, "for-each-ref", "refs/vault-restore"), "")

    def test_a_ref_moved_to_known_history_needs_no_bundle_but_its_tip_is_kept(self) -> None:
        self.commit("code.py", "x = 2\n", "second")
        self.run_backup()
        run(self.repo, "branch", "old", "HEAD~1")
        res = self.run_backup()
        self.assertEqual(res.bundles, 0)
        self.assertIsNotNone(res.snapshot)
        self.assertIn("refs/heads/old", self.latest()["git"]["R"]["tips"])
        out = self.restored()
        self.assertEqual(run(out, "rev-parse", "old"), run(self.repo, "rev-parse", "old"))

    def test_a_full_bundle_restarts_the_chain_after_its_limit_or_a_month(self) -> None:
        with mock.patch.object(vault_backup, "VAULT_CHAIN_MAX", 2):
            self.run_backup()
            self.commit("a.py", "1\n", "c2")
            self.run_backup()
            self.assertEqual(len(self.chain()), 2)
            self.commit("a.py", "2\n", "c3")
            self.run_backup()
            self.assertEqual(len(self.chain()), 1)  # a new full bundle
        self.commit("a.py", "3\n", "c4")
        self.run_backup()
        self.assertEqual(len(self.chain()), 2)
        self.now += 31 * 86400
        self.commit("a.py", "4\n", "c5")
        self.run_backup()
        self.assertEqual(len(self.chain()), 1)
        self.assertIn("c5", run(self.restored(), "log", "--oneline"))

    def test_a_stash_or_filter_branch_backup_with_secrets_never_reaches_the_vault(self) -> None:
        (self.repo / ".env").write_text("TOKEN=STASHSECRET\n")
        (self.repo / "JPMQS.txt").write_text("client_secret=STASHSECRET2\n")
        run(self.repo, "stash", "push", "-a", "-m", "wip")  # the stash holds the ignored files
        run(self.repo, "update-ref", "refs/original/refs/heads/main", "refs/stash")
        res = self.run_backup()
        self.assertEqual(res.bundles, 1)
        self.assertNotIn("refs/stash", self.latest()["git"]["R"]["tips"])
        bundle = self.tmp / "b.bundle"
        self.open_vault().save_object(self.chain()[0][0], bundle)
        heads = run(self.tmp, "bundle", "list-heads", str(bundle))
        self.assertNotIn("refs/stash", heads)
        self.assertNotIn("refs/original", heads)
        out = self.restored()
        everything = subprocess.run(["git", "-C", str(out), "cat-file", "--batch-all-objects", "--batch"],
                                    capture_output=True).stdout
        self.assertNotIn(b"STASHSECRET", everything)
        run(self.repo, "stash", "push", "-a", "-m", "again")  # a stash alone is no reason for a new bundle
        self.assertEqual(self.run_backup().bundles, 0)

    def test_a_worktree_shares_its_repos_chain(self) -> None:
        run(self.repo, "worktree", "add", str(self.cfg.home / "R_wt"), "-b", "wt")
        self.cfg = Settings(home=self.cfg.home, machine="desktop", repos=("R", "R_wt"), plain_roots={"Data": []})
        res = self.run_backup()
        self.assertEqual(res.bundles, 1)
        git = self.latest()["git"]
        self.assertEqual(git["R"]["chain"], git["R_wt"]["chain"])

    def test_each_worktree_keeps_its_own_checked_out_branch(self) -> None:
        run(self.repo, "worktree", "add", str(self.cfg.home / "R_wt"), "-b", "feat")
        self.cfg = Settings(home=self.cfg.home, machine="desktop", repos=("R", "R_wt"), plain_roots={"Data": []})
        for _ in range(2):  # the first run bundles; the second finds the refs unchanged
            self.run_backup()
            git = self.latest()["git"]
            self.assertEqual(git["R"]["head"], "refs/heads/main")
            self.assertEqual(git["R_wt"]["head"], "refs/heads/feat")
        self.assertEqual(run(self.restored("R_wt"), "symbolic-ref", "HEAD"), "refs/heads/feat")
        self.assertEqual(run(self.restored("R"), "symbolic-ref", "HEAD"), "refs/heads/main")

    def test_a_detached_head_is_recorded_as_its_commit_and_restored_detached(self) -> None:
        first = run(self.repo, "rev-parse", "HEAD")
        self.commit("code.py", "x = 2\n", "second")
        run(self.repo, "checkout", "-q", "--detach", first)
        self.run_backup()
        self.assertEqual(self.latest()["git"]["R"]["head"], first)
        out = self.restored()
        self.assertEqual(run(out, "rev-parse", "HEAD"), first)
        self.assertNotEqual(subprocess.run(["git", "-C", str(out), "symbolic-ref", "-q", "HEAD"]).returncode, 0)
        self.assertEqual((out / "code.py").read_text(), "x = 1\n")

    def test_a_commit_only_a_detached_head_reaches_is_bundled_and_restored(self) -> None:
        refs_before = run(self.repo, "for-each-ref")
        run(self.repo, "checkout", "-q", "--detach")
        self.commit("code.py", "x = 3\n", "made on a detached HEAD")
        det = run(self.repo, "rev-parse", "HEAD")
        self.assertEqual(run(self.repo, "for-each-ref", "--contains", det), "")  # no ref reaches it
        self.run_backup()
        entry = self.latest()["git"]["R"]
        self.assertEqual((entry["head"], entry["detached"]), (det, [det]))
        self.assertNotIn(det, entry["tips"].values())
        out = self.restored()
        self.assertEqual(run(out, "rev-parse", "HEAD"), det)
        self.assertEqual((out / "code.py").read_text(), "x = 3\n")
        self.assertNotIn("vault", run(out, "for-each-ref"))  # no ref of the vault's own left behind
        self.commit("code.py", "x = 4\n", "a second detached commit")  # an increment on top of the detached one
        det2 = run(self.repo, "rev-parse", "HEAD")
        res = self.run_backup()
        self.assertEqual(len(self.chain()), 2, (res.line(), self.latest()["git"]["R"]))
        out = self.restored()
        self.assertEqual(run(out, "rev-parse", "HEAD"), det2)
        self.assertEqual((out / "code.py").read_text(), "x = 4\n")
        self.assertEqual(run(self.repo, "for-each-ref"), refs_before)  # the PC's repo gets no ref from the vault
        self.assertEqual(self.run_backup().bundles, 0)  # nothing new: no bundle

    def test_bundles_are_staged_inside_the_vaults_tmp_folder(self) -> None:
        seen = []
        real = vault_backup.make_bundle

        def record(repo, dst, *a, **k):
            seen.append(dst)
            return real(repo, dst, *a, **k)

        with mock.patch.object(vault_backup, "make_bundle", record):
            self.run_backup()
        self.assertEqual([p.parent for p in seen], [self.vault.path / "tmp"])
        self.assertEqual(list((self.vault.path / "tmp").iterdir()), [])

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

    def test_a_repo_git_cannot_list_stops_the_run_without_a_snapshot(self) -> None:
        from machine_sync import data_files as df

        failing = subprocess.CompletedProcess([], 128, "", "fatal: index file corrupt")
        with mock.patch.object(df, "git", return_value=failing):
            res = self.run_backup()
        self.assertIn("could not list", res.error)
        self.assertEqual(self.snapshots(), [])


class LockTest(VaultCase):
    def test_a_second_writer_is_refused(self) -> None:
        self.open_vault().lock("desktop")
        with self.assertRaises(VaultLocked):
            self.open_vault().lock("laptop")
        res = self.run_backup()
        self.assertIn("in use", res.error)
        self.assertTrue((self.vault.path / "lock").exists())  # the holder's lock is left alone

    def test_another_pcs_lock_expires_after_six_hours(self) -> None:
        old = time.time() - 7 * 3600
        (self.vault.path / "lock").write_text(json.dumps({"machine": "laptop", "pid": 1, "started": old}))
        v = self.open_vault()
        v.lock("desktop")
        self.assertIn('"desktop"', (self.vault.path / "lock").read_text())
        v.unlock()
        self.assertFalse((self.vault.path / "lock").exists())

    def test_a_lock_of_this_pc_whose_process_ended_expires(self) -> None:
        import socket

        (self.vault.path / "lock").write_text(json.dumps({"machine": "desktop", "host": socket.gethostname(),
                                                          "pid": 99999999, "started": time.time()}))
        v = self.open_vault()
        v.lock("desktop")
        v.unlock()

    def test_a_live_process_of_this_pc_keeps_its_lock_however_old(self) -> None:
        self.open_vault().lock("desktop")  # held by this (live) process
        with self.assertRaises(VaultLocked):
            self.open_vault().lock("desktop", now=time.time() + 8 * 3600)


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

    def test_init_refuses_an_existing_vault_but_completes_an_interrupted_one(self) -> None:
        with self.assertRaises(VaultError):
            init_vault(self.drive)
        half = self.tmp / "half"
        (half / "MachineSyncVault" / "packs").mkdir(parents=True)  # stopped before VAULT.json
        self.assertTrue(init_vault(half).id)

    def test_a_broken_or_unmarked_vault_is_skipped(self) -> None:
        (self.vault.path / "VAULT.json").write_text("{not json")
        self.assertIsNone(find_vault([self.drive]))
        (self.vault.path / "VAULT.json").write_text(json.dumps({"id": "x", "format": 1}))  # no marker
        self.assertIsNone(find_vault([self.drive]))

    def test_a_drive_root_is_never_the_vault(self) -> None:
        root = self.tmp / "otherdrive"
        (root / "packs").mkdir(parents=True)
        (root / "VAULT.json").write_text(json.dumps({"id": "x", "format": 1, "kind": "machine_sync_vault"}))
        (root / "packs" / "owner_file.tmp").write_text("the owner's")
        self.assertIsNone(find_vault([root]))
        self.assertIsNone(vault_mod.vault_dir(root))
        with self.assertRaises(VaultError):
            Vault(root)
        self.assertTrue((root / "packs" / "owner_file.tmp").exists())


class RepairTest(VaultCase):
    def two_files_one_deleted(self) -> Path:
        """a.csv and b.csv in one pack; a.csv then deleted on the PC (the vault holds its only copy)."""
        self.write("a.csv", "a" * 100)
        self.write("b.csv", "b" * 100)
        self.run_backup()
        (self.cfg.home / "Data" / "a.csv").unlink()
        self.run_backup()
        packs = list((self.vault.path / "packs").glob("*.zip"))
        self.assertEqual(len(packs), 1)
        return packs[0]

    def old_a_restores(self) -> None:
        out = self.tmp / f"old{len(list(self.tmp.glob('old*')))}"
        rep = self.open_vault().restore(Vault.read_snapshot(self.snapshots()[0]), "Data/a.csv", out)
        self.assertEqual(rep.written, ["Data/a.csv"], rep.refused)
        self.assertEqual((out / "Data" / "a.csv").read_bytes(), b"a" * 100)

    def test_a_torn_pack_keeps_its_intact_members_and_the_lost_one_is_stored_again(self) -> None:
        pack = self.two_files_one_deleted()
        with zipfile.ZipFile(pack) as zf:
            cut = zf.getinfo(sha(b"b" * 100)).header_offset + 96  # b cut short, the ZIP directory gone
        pack.write_bytes(pack.read_bytes()[:cut])
        (self.vault.path / "index" / "packs.json").unlink()
        res = self.run_backup()
        self.assertTrue(res.complete, res.error)
        self.assertEqual(res.new_objects, 1)  # b, stored again from the PC; a was kept from the torn pack
        self.assertTrue(res.problems)
        self.assertTrue(pack.with_name(pack.name + ".bad").exists())  # kept, never deleted
        self.assertIn("1 intact objects moved", (self.vault.path / "log.txt").read_text())
        self.old_a_restores()
        self.assertTrue(self.open_vault().verify().ok)

    def test_a_damaged_member_never_costs_its_pack_mates(self) -> None:
        pack = self.two_files_one_deleted()
        rot_member(pack, sha(b"b" * 100))
        v = self.open_vault()
        with v.holding_lock("desktop"):
            rep = v.verify()
        self.assertEqual(rep.quarantined, [f"pack {pack.name[:-4]}"])
        self.old_a_restores()  # the only copy of the deleted file is still reachable
        self.assertEqual(self.run_backup().new_objects, 1)  # b again, from the PC
        self.assertTrue(self.open_vault().verify().ok)

    def test_a_drive_error_opening_a_pack_stops_the_run_and_sets_nothing_aside(self) -> None:
        self.write("a.csv", "a" * 100)
        self.run_backup()
        (self.vault.path / "index" / "packs.json").unlink()
        self.write("b.csv", "b" * 100)
        with mock.patch.object(vault_mod.zipfile, "ZipFile", side_effect=PermissionError(13, "in use")):
            res = self.run_backup()
        self.assertIn("in use", res.error)
        self.assertEqual(len(self.snapshots()), 1)
        self.assertEqual(list(self.vault.path.rglob("*.bad")), [])
        self.assertEqual(len(list((self.vault.path / "packs").glob("*.zip"))), 1)

    def test_a_drive_error_reading_a_member_or_large_object_sets_nothing_aside(self) -> None:
        self.write("a.csv", "a" * 100)
        self.write("big.bin", os.urandom(SMALL * 2))
        self.run_backup()
        v = self.open_vault()
        with v.holding_lock("desktop"):
            with mock.patch.object(zipfile.ZipFile, "open", side_effect=OSError(5, "I/O error")):
                rep = v.verify()
            self.assertEqual(len(rep.unread), 1)  # the pack, left as is; the large object was still checked
            self.assertEqual(rep.objects, 1)
            with mock.patch.object(Vault, "_hash_object", side_effect=OSError(5, "I/O error")):
                rep = v.verify()
            self.assertEqual(len(rep.unread), 1)
            self.assertTrue(rep.ok)  # not damage
        self.assertEqual(list(self.vault.path.rglob("*.bad")), [])
        self.assertTrue(self.open_vault().verify().ok)

    def test_a_bad_sector_in_a_member_is_damage_and_its_pack_mates_are_kept(self) -> None:
        pack = self.two_files_one_deleted()
        bad = sha(b"b" * 100)
        real_open = zipfile.ZipFile.open

        def open_(zf, name, *args, **kw):
            if getattr(name, "filename", name) == bad and Path(str(zf.filename)) == pack:
                raise MediaError(22, "Data error (cyclic redundancy check)")
            return real_open(zf, name, *args, **kw)

        v = self.open_vault()
        with mock.patch.object(zipfile.ZipFile, "open", autospec=True, side_effect=open_):
            with v.holding_lock("desktop"):
                rep = v.verify()
        self.assertFalse(rep.ok)
        self.assertEqual(rep.quarantined, [f"pack {pack.name[:-4]}"])
        self.assertTrue(pack.with_name(pack.name + ".bad").exists())
        self.old_a_restores()
        self.assertEqual(self.run_backup().new_objects, 1)  # b again, from the PC
        self.assertTrue(self.open_vault().verify().ok)

    def test_a_bad_sector_in_a_large_object_is_damage(self) -> None:
        self.write("big.bin", os.urandom(SMALL * 2))
        self.run_backup()
        v = self.open_vault()
        v.load_index()
        (obj,) = v.large

        with mock.patch.object(Vault, "open_object", side_effect=lambda _sha: _BadSector()):
            with v.holding_lock("desktop"):
                rep = v.verify()
        self.assertEqual(rep.quarantined, [f"object {obj[:12]}"])
        self.assertEqual(self.run_backup().new_objects, 1)
        self.assertTrue(self.open_vault().verify().ok)

    def test_the_sample_check_goes_past_an_unreadable_pack_and_the_status_says_so(self) -> None:
        self.write("a.csv", "a" * 100)
        self.run_backup()
        (first,) = (self.vault.path / "packs").glob("*.zip")
        self.write("b.csv", "b" * 100)
        self.run_backup()
        self.assertEqual(len(list((self.vault.path / "packs").glob("*.zip"))), 2)
        real = vault_mod._member_problems

        def problems(path, *a, **kw):
            if path == first:
                raise PermissionError(13, "in use")
            return real(path, *a, **kw)

        vault_backup.update_record(self.cfg, last_verify=None)
        self.write("c.csv", "c" * 100)
        with mock.patch.object(vault_mod, "_member_problems", side_effect=problems):
            res = self.run_backup()
        self.assertTrue(res.complete, res.error)
        self.assertIn("skipped 1 item(s)", res.verify)
        rec = vault_backup.read_record(self.cfg)
        self.assertTrue(rec["last_verify_ok"])
        self.assertIn("in use", rec["last_verify_skipped"])
        line = vault_backup.status_line(self.cfg, self.now)
        self.assertIn("sample check skipped 1 item(s): pack ", line)
        self.assertNotIn("could not run", line)
        self.assertEqual(list(self.vault.path.rglob("*.bad")), [])
        vault_backup.update_record(self.cfg, last_verify=None)
        self.run_backup()  # a clean check clears it
        self.assertIsNone(vault_backup.read_record(self.cfg)["last_verify_skipped"])
        self.assertNotIn("sample check", vault_backup.status_line(self.cfg, self.now))

    def test_a_sample_check_that_cannot_start_is_recorded(self) -> None:
        self.write("a.csv", "a" * 100)
        self.run_backup()
        vault_backup.update_record(self.cfg, last_verify=None)
        self.write("b.csv", "b" * 100)
        with mock.patch.object(Vault, "verify", side_effect=OSError(21, "The device is not ready")):
            res = self.run_backup()
        self.assertTrue(res.complete, res.error)
        self.assertIn("could not run", res.verify)
        self.assertIn("sample check could not run: ", vault_backup.status_line(self.cfg, self.now))
        self.assertIn("not ready", vault_backup.status_line(self.cfg, self.now))

    def test_the_index_drops_a_set_aside_pack_before_its_rename(self) -> None:
        pack = self.two_files_one_deleted()
        rot_member(pack, sha(b"b" * 100))
        v = self.open_vault()
        with mock.patch.object(Vault, "_quarantine", side_effect=OSError(21, "The device is not ready")):
            with v.holding_lock("desktop"):
                with self.assertRaises(OSError):
                    v.verify()
        self.assertTrue(pack.exists())  # the rename never happened (the drive pulled)
        doc = json.loads((self.vault.path / "index" / "packs.json").read_text())
        self.assertNotIn(pack.name[:-4], doc["packs"])
        self.assertEqual(doc["aside"], [pack.name[:-4]])
        self.assertEqual(len(doc["packs"]), 1)  # the salvage pack
        r = self.open_vault()
        self.assertFalse(r.has(sha(b"b" * 100)))  # the damaged member does not count as held again
        self.assertTrue(r.has(sha(b"a" * 100)))
        self.assertTrue(any("set aside" in p for p in r.problems))
        self.old_a_restores()
        res = self.run_backup()  # with the lock: the rename is finished, b stored again
        self.assertEqual(res.new_objects, 1)
        self.assertTrue(pack.with_name(pack.name + ".bad").exists())
        self.assertEqual(json.loads((self.vault.path / "index" / "packs.json").read_text())["aside"], [])
        self.assertTrue(self.open_vault().verify().ok)

    def test_two_packs_holding_one_object_use_the_newer(self) -> None:
        pack = self.two_files_one_deleted()
        newer = pack.with_name("z" + pack.name)
        newer.write_bytes(pack.read_bytes())
        rot_member(pack, sha(b"a" * 100))  # the older copy is damaged; the newer one is good
        (self.vault.path / "index" / "packs.json").unlink()
        v = self.open_vault()
        v.load_index()
        self.assertEqual(v.packed[sha(b"a" * 100)], newer.name[:-4])
        self.old_a_restores()

    def test_a_media_error_that_passes_on_the_retry_is_not_damage(self) -> None:
        pack = self.two_files_one_deleted()
        real_open = zipfile.ZipFile.open
        failed = []

        def open_(zf, name, *args, **kw):
            if not failed:  # one USB glitch, then the read works
                failed.append(name)
                raise MediaError(22, "Data error (cyclic redundancy check)")
            return real_open(zf, name, *args, **kw)

        v = self.open_vault()
        with mock.patch.object(zipfile.ZipFile, "open", autospec=True, side_effect=open_):
            with v.holding_lock("desktop"):
                rep = v.verify()
        self.assertTrue(failed)
        self.assertTrue(rep.ok, rep.errors)
        self.assertEqual(rep.quarantined, [])
        self.assertTrue(pack.exists())

    def test_a_bad_sector_costs_only_its_own_4k(self) -> None:
        bad = 20 * 1024  # a bad sector 20 KB into the pack
        f = self.tmp / "pack.bin"
        f.write_bytes(bytes(range(256)) * 400)  # 102,400 bytes, under one MB read
        with bad_sector_at(bad):
            got = vault_mod._read_around_damage(f)
        want = bytearray(f.read_bytes())
        want[bad:bad + 4096] = bytes(4096)
        self.assertEqual(got, bytes(want))

    def test_a_dead_stretch_is_not_crawled_sector_by_sector(self) -> None:
        f = self.tmp / "pack.bin"
        f.write_bytes(bytes(range(256)) * 4096)  # 1 MiB: one chunk
        real_open, opened, reads = Path.open, [], []

        class Dead(_SectorReader):  # everything from 64 KiB on is unreadable
            def read(self, n: int) -> bytes:
                reads.append(n)
                if self.raw.tell() + n > 64 * 1024:
                    raise MediaError(22, "Data error (cyclic redundancy check)")
                return self.raw.read(n)

        def open_(p, *a, **kw):
            opened.append(kw.get("buffering", a[1] if len(a) > 1 else -1))
            return Dead(real_open(p, *a, **kw), 0)

        with mock.patch.object(Path, "open", autospec=True, side_effect=open_):
            got = vault_mod._read_around_damage(f)
        self.assertEqual(opened, [0])  # unbuffered: a sector read reads that sector only
        self.assertEqual(got[:64 * 1024], f.read_bytes()[:64 * 1024])
        self.assertEqual(got[64 * 1024:], bytes(len(got) - 64 * 1024))
        # 2 chunk reads (one retry), 16 good + 16 bad sector reads, then the rest of the chunk is zeroed
        self.assertEqual(len(reads), 2 + 16 + vault_mod.SECTOR_BAD_RUN)

    def test_a_bad_sector_in_a_torn_pack_spares_members_outside_it(self) -> None:
        v = Vault(self.vault.path, pack_max_object=SMALL, pack_target=1 << 20, min_free=0)
        with v.holding_lock("desktop"):
            for _ in range(16):  # sixteen small objects that do not compress: about four sectors, one pack
                data = os.urandom(990)
                v.put_bytes(sha(data), data)
            v.seal()
        (pack,) = (self.vault.path / "packs").glob("*.zip")
        with zipfile.ZipFile(pack) as zf:
            infos = sorted(zf.infolist(), key=lambda i: i.header_offset)
        raw = pack.read_bytes()
        pack.write_bytes(raw[:infos[-1].header_offset + 40])  # the directory torn off, the last member cut
        bad = 4096  # the second sector goes bad
        with bad_sector_at(bad):
            kept = dict(vault_mod._intact_members(pack))
        ends = [i.header_offset for i in infos[1:]] + [len(raw)]
        lost = {i.filename for i, end in zip(infos, ends) if i.header_offset < bad + 4096 and end > bad}
        lost.add(infos[-1].filename)
        self.assertEqual(set(kept), {i.filename for i in infos} - lost)
        self.assertGreaterEqual(len(kept), 10)  # the 1 MB read would have lost all sixteen

    def test_a_damaged_newest_snapshot_falls_back_to_the_one_before(self) -> None:
        self.write("a.csv", "1\n")
        self.run_backup()
        self.write("a.csv", "2\n", age=300)
        self.run_backup()
        newest = self.snapshots()[-1]
        newest.write_bytes(newest.read_bytes()[:10])
        self.write("b.csv", "3\n")
        res = self.run_backup()
        self.assertTrue(res.complete, res.error)
        self.assertIsNotNone(res.snapshot)
        self.assertTrue(any("unreadable" in p for p in res.problems))
        self.assertEqual(set(self.latest()["files"]), {"Data/a.csv", "Data/b.csv"})

    def test_a_pack_that_fails_its_check_is_never_placed_and_is_stored_again(self) -> None:
        self.write("a.csv", "a" * 100)
        real = vault_mod._Pack.finish

        def finish_then_rot(pack):
            real(pack)
            rot_member(pack.tmp, pack.shas[0])

        with mock.patch.object(vault_mod._Pack, "finish", finish_then_rot):
            res = self.run_backup()
        self.assertIn("failed its check", res.error)
        self.assertEqual(self.snapshots(), [])
        self.assertEqual(list((self.vault.path / "packs").glob("*.zip")), [])  # checked as .tmp, never placed
        self.assertEqual(len(list((self.vault.path / "packs").glob("*.zip.bad"))), 1)
        res = self.run_backup()
        self.assertTrue(res.complete, res.error)
        self.assertEqual(res.new_objects, 1)
        self.assertTrue(self.open_vault().verify().ok)

    def test_verify_with_the_lock_sets_a_damaged_pack_aside_for_the_next_run(self) -> None:
        self.write("a.csv", "a" * 100)
        self.run_backup()
        pack = next((self.vault.path / "packs").glob("*.zip"))
        raw = bytearray(pack.read_bytes())
        raw[40] ^= 0xFF
        pack.write_bytes(bytes(raw))
        self.assertEqual(self.run_backup().new_objects, 0)  # a damaged member is not seen without a check
        v = self.open_vault()
        with v.holding_lock("desktop"):
            rep = v.verify()
        self.assertFalse(rep.ok)
        self.assertEqual(rep.quarantined, [f"pack {pack.name[:-4]}"])
        self.assertEqual(self.run_backup().new_objects, 1)
        self.assertTrue(self.open_vault().verify().ok)

    def test_verify_stops_at_its_budget(self) -> None:
        for i in range(5):
            self.write(f"f{i}.bin", os.urandom(SMALL + 10))
        self.run_backup()
        ticks = iter(range(1000))
        rep = self.open_vault().verify(deadline=2, clock=lambda: float(next(ticks)))
        self.assertTrue(rep.stopped)
        self.assertLess(rep.objects, 5)

    def test_a_nearly_full_drive_stops_the_run_cleanly(self) -> None:
        self.write("a.csv", "1\n")
        res = backup(self.cfg, Vault(self.vault.path, min_free=1 << 60), now=self.now)
        self.assertIn("nearly full", res.error)
        self.assertEqual(self.snapshots(), [])


class SqliteTest(VaultCase):
    def setUp(self) -> None:
        super().setUp()
        import sqlite3

        self.db = self.cfg.home / "Data" / "curve.db"
        self.db.parent.mkdir(parents=True)
        self.conn = sqlite3.connect(self.db)
        self.conn.execute("pragma journal_mode=wal")
        self.conn.execute("pragma wal_autocheckpoint=0")  # the rows stay in the WAL, as on the real PC
        self.conn.execute("create table t (x)")
        self.add_rows(3)

    def tearDown(self) -> None:
        self.conn.close()
        super().tearDown()

    def add_rows(self, n: int) -> None:
        self.conn.executemany("insert into t values (?)", [(i,) for i in range(n)])
        self.conn.commit()
        old = self.now - 600
        for p in (self.db, Path(f"{self.db}-wal")):
            os.utime(p, (old, old))

    def restored_rows(self) -> int:
        import sqlite3

        out = self.tmp / f"out{len(list(self.tmp.glob('out*')))}"
        rep = self.open_vault().restore(self.latest(), "Data/curve.db", out)
        self.assertEqual(rep.written, ["Data/curve.db"])
        conn = sqlite3.connect(out / "Data" / "curve.db")
        try:
            return conn.execute("select count(*) from t").fetchone()[0]
        finally:
            conn.close()

    def test_a_database_with_its_wal_is_stored_as_a_consistent_copy(self) -> None:
        self.assertTrue(Path(f"{self.db}-wal").stat().st_size > 0)
        res = self.run_backup()
        self.assertTrue(res.complete, res.error)
        self.assertEqual(list(self.latest()["files"]), ["Data/curve.db"])  # the -wal is not data
        self.assertEqual(self.restored_rows(), 3)

    def test_an_unchanged_database_is_not_copied_and_a_wal_change_is(self) -> None:
        self.run_backup()
        with mock.patch.object(vault_backup, "sqlite_copy", side_effect=AssertionError("copied")):
            self.assertIsNone(self.run_backup().snapshot)
        self.add_rows(2)  # only the WAL changes
        self.assertIsNotNone(self.run_backup().snapshot)
        self.assertEqual(self.restored_rows(), 5)

    def test_the_copy_never_opens_the_source_read_write(self) -> None:
        import sqlite3

        calls = []

        def refuse(target, *a, **k):
            calls.append(str(target))
            raise sqlite3.OperationalError("unable to open database file")

        with mock.patch.object(vault_backup.sqlite3, "connect", refuse):
            res = self.run_backup()
        self.assertEqual(res.unstable, 1)
        self.assertEqual(len(calls), 1)  # one read-only try, no read-write fallback
        self.assertIn("mode=ro", calls[0])

    def test_a_closed_database_without_a_wal_is_read_with_nothing_written_beside_it(self) -> None:
        import sqlite3

        plain = self.cfg.home / "Data" / "plain" / "p.db"
        plain.parent.mkdir()
        conn = sqlite3.connect(plain)
        conn.execute("create table t (x)")
        conn.execute("insert into t values (1)")
        conn.commit()
        conn.close()
        os.utime(plain, (self.now - 600, self.now - 600))
        before = {p.name: p.stat().st_mtime_ns for p in plain.parent.iterdir()}
        self.assertTrue(self.run_backup().complete)
        self.assertEqual({p.name: p.stat().st_mtime_ns for p in plain.parent.iterdir()}, before)
        self.assertIn("Data/plain/p.db", self.latest()["files"])

    def test_a_failed_copy_keeps_the_previous_version(self) -> None:
        self.run_backup()
        before = self.latest()["files"]["Data/curve.db"]
        self.add_rows(2)
        with mock.patch.object(vault_backup, "sqlite_copy", side_effect=vault_mod.SourceChanged("locked")):
            res = self.run_backup()
        self.assertEqual(res.unstable, 1)
        self.assertEqual(self.latest()["files"]["Data/curve.db"], before)


class StampTest(VaultCase):
    def test_snapshot_names_are_utc_and_sort_with_older_local_names(self) -> None:
        from datetime import datetime

        v = self.open_vault()
        t = time.time()
        new = v.write_snapshot("desktop", {"files": {"new": ["0", 0, 0]}}, t)
        self.assertTrue(new.name.endswith("Z.json.gz"))
        folder = new.parent
        for when, tag in ((t - 3600, "older"), (t + 3600, "newer")):  # names the first version wrote (local time)
            doc = {"files": {tag: ["0", 0, 0]}}
            name = datetime.fromtimestamp(when).strftime("%Y-%m-%dT%H%M%S") + ".json.gz"
            (folder / name).write_bytes(gzip.compress(json.dumps(doc).encode()))
        order = [list(Vault.read_snapshot(p)["files"])[0] for p in v.snapshots("desktop")]
        self.assertEqual(order, ["older", "new", "newer"])


class RestoreSafetyTest(ReadBackTest):
    def test_overwrite_stores_the_live_file_first_and_logs_it(self) -> None:
        out = self.tmp / "out"
        (out / "Data").mkdir(parents=True)
        (out / "Data" / "s.csv").write_bytes(b"newer live content")
        rep = self.open_vault().restore(self.latest(), "Data/s.csv", out, overwrite=True, machine="desktop")
        self.assertEqual((rep.saved, rep.written), (["Data/s.csv"], ["Data/s.csv"]))
        self.assertEqual((out / "Data" / "s.csv").read_bytes(), self.small)
        self.assertTrue(self.open_vault().has(sha(b"newer live content")))
        self.assertIn("before replacing it", (self.vault.path / "log.txt").read_text())
        self.assertFalse((self.vault.path / "lock").exists())

    def test_overwrite_refuses_when_the_live_file_cannot_be_stored(self) -> None:
        out = self.tmp / "out"
        (out / "Data").mkdir(parents=True)
        (out / "Data" / "s.csv").write_bytes(b"mine")
        with mock.patch.object(Vault, "put_file", side_effect=vault_mod.SourceChanged("locked")):
            rep = self.open_vault().restore(self.latest(), "Data/s.csv", out, overwrite=True)
        self.assertEqual(rep.written, [])
        self.assertEqual(len(rep.refused), 1)
        self.assertEqual((out / "Data" / "s.csv").read_bytes(), b"mine")

    def test_restore_uses_a_temp_name_the_sync_skips_and_reports_bad_places(self) -> None:
        from machine_sync.data_files import skipped

        self.assertTrue(skipped("Data/s.csv" + vault_mod.RESTORE_TMP))
        out = self.tmp / "out"
        (out / "Data" / "s.csv").mkdir(parents=True)  # a folder where the file goes
        rep = self.open_vault().restore(self.latest(), "Data", out)
        self.assertEqual(rep.written, ["Data/deep/big.bin"])
        self.assertEqual(len(rep.refused), 1)

    def test_check_manifest_ignores_case_on_windows_and_has_a_content_only_mode(self) -> None:
        manifest = self.tmp / "M.csv"
        manifest.write_text(f"path,sha256\nS.CSV,{sha(self.small)}\nelsewhere/copy.csv,{sha(self.big)}\n",
                            encoding="utf-8")
        rep = check_manifest(self.latest(), manifest, "data", fold=True)
        self.assertEqual((rep.match, rep.missing), (["data/S.CSV"], ["data/elsewhere/copy.csv"]))
        rep = check_manifest({"files": {}}, manifest, "x", vault=self.open_vault())
        self.assertTrue(rep.ok)
        self.assertEqual(len(rep.match), 2)


class HashCacheTest(VaultCase):
    def test_rehash_finds_a_rewrite_that_kept_size_and_mtime(self) -> None:
        f = self.write("a.csv", "AAAA")
        self.run_backup()
        st = f.stat()
        f.write_bytes(b"BBBB")
        os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertIsNone(self.run_backup().snapshot)  # missed: the known limit of the hash cache
        res = self.run_backup(rehash=True)
        self.assertIsNotNone(res.snapshot)
        self.assertEqual(self.latest()["files"]["Data/a.csv"][0], sha(b"BBBB"))

    def test_a_stale_cached_sha_is_dropped_so_the_next_run_stores_the_new_content(self) -> None:
        f = self.write("big.bin", b"A" * (SMALL * 2))
        self.run_backup()
        st = f.stat()
        f.write_bytes(b"B" * (SMALL * 2))  # same size, and the old time put back (a fetcher's Last-Modified)
        os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))
        other = self.tmp / "drive2"
        other.mkdir()
        fresh = init_vault(other, pack_max_object=SMALL, pack_target=TARGET, min_free=0)  # lacks the cached sha
        res = backup(self.cfg, fresh, now=self.now + 61)
        self.assertEqual(res.unstable, 1)  # the copy did not hash to the cached sha
        res = backup(self.cfg, Vault(fresh.path, pack_max_object=SMALL, min_free=0), now=self.now + 122)
        self.assertEqual(Vault(fresh.path).latest("desktop")["files"]["Data/big.bin"][0], sha(b"B" * (SMALL * 2)))
