"""The vault's store on a removable drive (design: docs/superpowers/specs/2026-12-13-vault-design.md): finding and
creating it, its one-writer lock, content-addressed objects (small ones in sealed ZIP packs, large ones as plain
files), the pack index cache, dated snapshots, and reading back: verify, restore, check a manifest.

Only a folder named MachineSyncVault whose VAULT.json carries the vault marker is ever a vault, and nothing outside
that folder is written. Nothing a run writes is visible until it is complete: a pack, an object or a snapshot is
written as `<name>.tmp`, flushed to the drive, then renamed into place; a sealed pack is read back and checked before
it counts. A `.tmp` left by a pulled drive is deleted by the next run. A pack or object that turns out unreadable is
renamed `<name>.bad` (kept, never deleted) and its contents count as missing, so the next run stores them again from
the PC. The index (sha256 -> pack) is a cache derived from the packs' own ZIP directories, rebuilt whenever it
disagrees with them. Standard library only."""
from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import os
import random
import shutil
import socket
import struct
import sys
import time
import uuid
import zipfile
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .runlock import _created, pid_alive
from .settings import (PACK_DEFLATE_SAVING, PACK_MAX_OBJECT, PACK_TARGET, VAULT_DIR, VAULT_FORMAT, VAULT_KIND,
                       VAULT_LOCK_STALE_H, VAULT_MIN_FREE)

TMP = ".tmp"
BAD = ".bad"
RESTORE_TMP = ".msync-tmp"  # a restore's partial file: one the sync's data rules already skip
CHUNK = 1 << 20
ZIP_TIME = (1980, 1, 1, 0, 0, 0)  # members carry no date: an object is its content, not when it was packed
# what proves a pack or object damaged (and only this sets it aside): a bad ZIP directory or CRC, a broken deflate
# stream, a member cut short or missing, or content not matching its sha256. Any other OSError (in use, an I/O
# error, the drive gone) is the drive's and stops the run with nothing renamed
DAMAGE = (zipfile.BadZipFile, zlib.error, EOFError, KeyError)
MEDIA_ERRORS = (23, 1392)  # Windows: ERROR_CRC (a bad sector, "data error") and ERROR_FILE_CORRUPT: damage too


MEDIA_RETRY_S = 0.5  # a media error is read again once after this pause: a USB glitch can show as ERROR_CRC too
SECTOR = 4096  # a read that fails for damage is retried sector by sector, so one bad sector costs only itself
SECTOR_BAD_RUN = 16  # this many bad sectors in a row: the rest of that 1 MB chunk is zeroed (bounded time)


def is_damage(err: BaseException) -> bool:
    """`err` is evidence that what was read is damaged (not a passing drive trouble)."""
    return isinstance(err, DAMAGE) or getattr(err, "winerror", None) in MEDIA_ERRORS


def _media_retry(read: Callable[[], object]):
    """read(), once more after a short pause when it fails with a Windows media error: only an error that repeats
    counts as damage."""
    try:
        return read()
    except OSError as err:
        if getattr(err, "winerror", None) not in MEDIA_ERRORS:
            raise
        time.sleep(MEDIA_RETRY_S)
        return read()
LOCK_GRACE_S = 60  # a lock file this young whose content cannot be read is still being written
README = """MachineSync vault: an offline backup of the PCs' data files and Git history (written by machine_sync).

Layout
  VAULT.json                 this vault's id, format and marker
  packs/<id>.zip             small files, one ZIP member per distinct content, named by its sha256
  objects/<ab>/<sha256>      large files, stored as they are
  snapshots/<pc>/<when>Z.json.gz   one per backup run (UTC time): path -> [sha256, size, mtime_ns], and per Git
                             repo its chain of bundles and its refs
  index/packs.json           a cache (sha256 -> pack); safe to delete, it is rebuilt from the packs
  *.bad                      a pack or object found damaged: kept, never used; its contents were stored again
  tmp/                       work files of a run (deleted by the next run)
  lock, log.txt              the one-writer lock and one line per run

Restoring without the tool
  1. Open the snapshot (gzip, then JSON) and find the file's sha256.
  2. Unzip that member from whichever pack holds it (any unzip tool), or copy objects/<first two>/<sha256>.
  3. Rename it to the file's name.
  A Git repo's history is a chain of bundles (the first one full, the rest increments): `git init repo`, then for
  each bundle in order `git -C repo fetch <bundle> "+refs/*:refs/restore/N/*"`, then point each ref of the
  snapshot's "tips" at its object with `git update-ref`.
With the tool: python -m machine_sync vault restore <path prefix> --to <folder>
               python -m machine_sync vault restore-git <repo> --to <folder>
"""


class VaultError(Exception):
    """A problem with the vault itself (missing, unreadable, locked, full, a drive error): the run stops."""


class VaultLocked(VaultError):
    pass


class SourceChanged(Exception):
    """The PC's file changed, or could not be read, while it was being copied: left for the next run."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def utc_stamp(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")


def stamp_time(name: str) -> tuple[float, int, str]:
    """Sort key of a snapshot name: its time (UTC names end in Z; older names are local time), then its -N suffix."""
    base = name.removesuffix(".json.gz")
    n = 1
    if "-" in base[17:]:
        base, _, tail = base.rpartition("-")
        n = int(tail) if tail.isdigit() else 1
    try:
        if base.endswith("Z"):
            when = datetime.strptime(base, "%Y-%m-%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp()
        else:
            when = datetime.strptime(base, "%Y-%m-%dT%H%M%S").timestamp()  # local time, as the first version wrote
    except ValueError:
        when = 0.0
    return when, n, name


# ----------------------------------------------------------------- finding and making a vault
def drive_roots() -> list[Path]:
    """This PC's local and removable drive roots (network and CD drives are left out: a disconnected network drive
    can take seconds to answer)."""
    if sys.platform != "win32":
        return []
    import ctypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.SetErrorMode(0x0001 | 0x8000)  # an empty card reader answers "not ready" instead of asking for a disk
    mask = k32.GetLogicalDrives()
    roots = []
    for i in range(26):
        if mask & (1 << i):
            root = f"{chr(65 + i)}:\\"
            if k32.GetDriveTypeW(root) in (2, 3):  # DRIVE_REMOVABLE, DRIVE_FIXED
                roots.append(Path(root))
    return roots


def _is_vault_name(path: Path) -> bool:
    return path.name.lower() == VAULT_DIR.lower()


def _drive_text(path: Path | str) -> Path:
    text = str(path)
    if len(text) == 2 and text[1] == ":":
        text += "\\"  # "D:" alone means the current folder on D:, not its root
    return Path(text)


def vault_dir(path: Path | str) -> Path | None:
    """The vault folder for `path` (a drive, or the vault folder itself): always a folder named MachineSyncVault
    holding VAULT.json, never the drive's root."""
    path = _drive_text(path)
    for cand in ((path,) if _is_vault_name(path) else ()) + (path / VAULT_DIR,):
        try:
            if (cand / "VAULT.json").is_file():
                return cand
        except OSError:
            continue
    return None


def find_vault(roots: list[Path] | None = None, prefer_id: str | None = None, **kw) -> Vault | None:
    """The vault on one of `roots` (default: every drive), the one with id `prefer_id` first. Only
    <root>\\MachineSyncVault is looked at; an unreadable vault, or one without the marker, is skipped."""
    found = []
    for root in drive_roots() if roots is None else roots:
        where = Path(root) / VAULT_DIR
        try:
            if not (where / "VAULT.json").is_file():
                continue
            found.append(Vault(where, **kw))
        except (OSError, VaultError):
            continue
    found.sort(key=lambda v: v.id != prefer_id)
    return found[0] if found else None


def init_vault(root: Path | str, now: float | None = None, **kw) -> Vault:
    """Make <root>\\MachineSyncVault (refuses if a vault is already there; completes one whose making stopped
    before VAULT.json was written)."""
    where = _drive_text(root) / VAULT_DIR
    if (where / "VAULT.json").exists():
        raise VaultError(f"{where} already holds a vault")
    where.mkdir(parents=True, exist_ok=True)
    for sub in ("packs", "objects", "snapshots", "index", "tmp"):
        (where / sub).mkdir(exist_ok=True)
    meta = {"id": uuid.uuid4().hex, "format": VAULT_FORMAT, "kind": VAULT_KIND,
            "created": datetime.fromtimestamp(now or time.time(), timezone.utc).isoformat(timespec="seconds")}
    _write_atomic(where / "README.txt", README.replace("\n", "\r\n").encode())
    _write_atomic(where / "VAULT.json", json.dumps(meta, indent=1).encode())  # last: it makes the folder a vault
    return Vault(where, **kw)


def _fsync_path(path: Path) -> None:
    with path.open("rb+") as f:
        os.fsync(f.fileno())


def _write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + TMP)
    with tmp.open("wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def safe_rel(rel: str) -> bool:
    """A snapshot path that may be written under a restore folder: relative, no '..', no drive."""
    return (bool(rel) and ":" not in rel and "\\" not in rel
            and all(p not in ("", ".", "..") for p in rel.split("/")))


# ----------------------------------------------------------------- reports
@dataclass
class VerifyReport:
    packs: int = 0
    objects: int = 0  # objects read back and checked
    bytes: int = 0
    snapshots: int = 0
    errors: list[str] = field(default_factory=list)
    quarantined: list[str] = field(default_factory=list)
    unread: list[str] = field(default_factory=list)  # could not be read for a drive error (not damage): skipped
    stopped: bool = False  # the time budget ran out before the end

    @property
    def ok(self) -> bool:
        return not self.errors


@dataclass
class RestoreReport:
    written: list[str] = field(default_factory=list)
    same: list[str] = field(default_factory=list)  # already there with the right content
    kept: list[str] = field(default_factory=list)  # there with other content and not replaced (no overwrite)
    saved: list[str] = field(default_factory=list)  # replaced, after their live content was stored in the vault
    refused: list[str] = field(default_factory=list)  # not written: the vault's copy is bad, or the place is not

    @property
    def ok(self) -> bool:
        return not self.refused


@dataclass
class ManifestReport:
    match: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)  # not in the snapshot (content-only: not in the vault)
    mismatch: list[str] = field(default_factory=list)  # in the snapshot with other content

    @property
    def ok(self) -> bool:
        return not self.missing and not self.mismatch


# ----------------------------------------------------------------- an open pack
class _Pack:
    """The pack being written: packs/<id>.zip.tmp, renamed to <id>.zip when sealed."""

    def __init__(self, folder: Path, pack_id: str) -> None:
        self.id = pack_id
        self.tmp = folder / f"{pack_id}.zip{TMP}"
        self.final = folder / f"{pack_id}.zip"
        self.f = self.tmp.open("wb")
        self.zf = zipfile.ZipFile(self.f, "w", allowZip64=True)
        self.shas: list[str] = []
        self.held: set[str] = set()

    def add(self, sha: str, data: bytes) -> None:
        info = zipfile.ZipInfo(sha, ZIP_TIME)
        info.compress_type = zipfile.ZIP_DEFLATED if _deflate_helps(data) else zipfile.ZIP_STORED
        self.zf.writestr(info, data)
        self.shas.append(sha)
        self.held.add(sha)

    def size(self) -> int:
        return self.f.tell()

    def finish(self) -> None:
        """Close the ZIP and flush it to the drive (still under its .tmp name)."""
        self.zf.close()
        self.f.flush()
        os.fsync(self.f.fileno())
        self.f.close()

    def abort(self) -> None:
        for close in (self.zf.close, self.f.close):
            try:
                close()
            except Exception:  # noqa: BLE001 - a pulled drive: the .tmp is deleted by the next run
                pass
        try:
            self.tmp.unlink()
        except OSError:
            pass


def _deflate_helps(data: bytes) -> bool:
    """Deflating saves at least PACK_DEFLATE_SAVING, judged on the first MB (CSV, HTML, JSON yes; PDF, parquet,
    xlsx, zip no)."""
    sample = data[:CHUNK]
    if not sample:
        return False
    return len(zlib.compress(sample, 6)) <= len(sample) * (1 - PACK_DEFLATE_SAVING)


def _member_problems(path: Path, shas: list[str] | None = None,
                     chosen: Callable[[], bool] = lambda: True) -> tuple[list[str], int, int]:
    """(damage found, members checked, bytes) of a pack: each member read back (CRC) and hashed against its name.
    Only evidence of damage (DAMAGE, a sha256 mismatch, a Windows data/corrupt-file error) is reported; any other
    OSError (the drive) is raised."""
    problems, checked, nbytes = [], 0, 0
    try:
        zf = _media_retry(lambda: zipfile.ZipFile(path))
    except (zipfile.BadZipFile, OSError) as err:
        if not is_damage(err):
            raise
        return [f"its ZIP directory is unreadable ({err})"], 0, 0

    def hash_member(name: str) -> tuple[object, int]:
        h, n = hashlib.sha256(), 0
        with zf.open(name) as f:
            for chunk in iter(lambda: f.read(CHUNK), b""):
                h.update(chunk)
                n += len(chunk)
        return h, n

    with zf:
        for sha in shas if shas is not None else zf.namelist():
            if not chosen():
                continue
            try:
                h, n = _media_retry(lambda: hash_member(sha))
            except (*DAMAGE, OSError) as err:
                if not is_damage(err):
                    raise
                problems.append(f"{sha[:12]} unreadable ({type(err).__name__}: {err})")
                continue
            nbytes += n
            checked += 1
            if h.hexdigest() != sha:
                problems.append(f"{sha[:12]} does not match its sha256")
    return problems, checked, nbytes


def _scan_local(raw: bytes) -> Iterator[tuple[str, bytes]]:
    """The members of a pack whose ZIP directory is lost (a torn end), read from their local headers: only those
    whose content hashes to their name."""
    pos = 0
    while (i := raw.find(b"PK\x03\x04", pos)) >= 0 and i + 30 <= len(raw):
        pos = i + 4
        _v, flag, method, _t, _d, _crc, csize, _usize, nlen, xlen = struct.unpack("<HHHHHIIIHH", raw[i + 4:i + 30])
        name = raw[i + 30:i + 30 + nlen].decode("ascii", "replace")
        start = i + 30 + nlen + xlen
        data = raw[start:start + csize]
        if flag & 8 or len(name) != 64 or len(data) < csize or method not in (0, 8):
            continue
        try:
            content = data if method == 0 else zlib.decompress(data, -15)
        except zlib.error:
            continue
        if sha256_bytes(content) == name:
            pos = start + csize
            yield name, content


def _read_around_damage(path: Path) -> bytes:
    """A file's bytes, with any 4 KiB sector that cannot be read for damage (a bad sector, failing twice) filled with
    zeros: only the members on it then fail their sha256 and are not kept."""
    out = bytearray()
    # unbuffered, so a sector read reads that sector only (a buffered 4 KiB read fetches 8 KiB and loses a good
    # neighbour of a bad sector)
    with path.open("rb", buffering=0) as f:
        size = os.fstat(f.fileno()).st_size

        def read_at(pos: int, n: int) -> bytes:
            f.seek(pos)
            return f.read(n)

        while len(out) < size:
            want = min(CHUNK, size - len(out))
            try:
                chunk = _media_retry(lambda: read_at(len(out), want))
            except OSError as err:
                if not is_damage(err):
                    raise
                chunk = bytearray()
                start, bad_run = len(out), 0
                while len(chunk) < want:  # sector by sector: zero only what still fails
                    pos, n = start + len(chunk), min(SECTOR, want - len(chunk))
                    if bad_run >= SECTOR_BAD_RUN:  # a dead stretch: zero the rest of this chunk, don't crawl it
                        chunk += bytes(want - len(chunk))
                        break
                    try:  # no pause here: the whole chunk's read was already retried
                        chunk += read_at(pos, n) or bytes(n)
                        bad_run = 0
                    except OSError as err2:
                        if not is_damage(err2):
                            raise
                        chunk += bytes(n)
                        bad_run += 1
            if not chunk:
                break
            out += chunk
    return bytes(out)


def _intact_members(path: Path) -> Iterator[tuple[str, bytes]]:
    """(sha256, bytes) of every member of a damaged pack that still checks out."""
    try:
        zf = _media_retry(lambda: zipfile.ZipFile(path))
    except (zipfile.BadZipFile, OSError) as err:
        if not is_damage(err):
            raise
        yield from _scan_local(_read_around_damage(path))
        return
    with zf:
        for sha in zf.namelist():
            try:
                data = _media_retry(lambda: zf.read(sha))
            except (*DAMAGE, OSError) as err:
                if not is_damage(err):
                    raise
                continue
            if sha256_bytes(data) == sha:
                yield sha, data


# ----------------------------------------------------------------- the store
class Vault:
    def __init__(self, path: Path, pack_max_object: int = PACK_MAX_OBJECT, pack_target: int = PACK_TARGET,
                 min_free: int = VAULT_MIN_FREE) -> None:
        self.path = Path(path)
        if not _is_vault_name(self.path):
            raise VaultError(f"{self.path}: a vault is always a folder named {VAULT_DIR}")
        try:
            self.meta = json.loads((self.path / "VAULT.json").read_text(encoding="utf-8"))
            self.id = str(self.meta["id"])
        except (OSError, ValueError, KeyError, TypeError) as err:
            raise VaultError(f"{self.path}: VAULT.json unreadable ({err})") from err
        if self.meta.get("kind") != VAULT_KIND:
            raise VaultError(f"{self.path}: VAULT.json is not a MachineSync vault's")
        if int(self.meta.get("format") or 0) > VAULT_FORMAT:
            raise VaultError(f"{self.path}: written by a newer tool (format {self.meta.get('format')})")
        self.pack_max_object, self.pack_target, self.min_free = pack_max_object, pack_target, min_free
        self.packed: dict[str, str] = {}  # sha256 -> pack id
        self.large: set[str] = set()
        self.problems: list[str] = []  # damaged packs or snapshots met (and, with the lock held, quarantined)
        self._index_packs: dict[str, dict] = {}
        self._aside: set[str] = set()  # packs set aside whose rename to .bad has not happened yet
        self._index_loaded = False
        self._index_dirty = False
        self._pack: _Pack | None = None
        self._lock_text: str | None = None

    def __repr__(self) -> str:
        return f"Vault({self.path})"

    # ---- lock
    @property
    def lock_path(self) -> Path:
        return self.path / "lock"

    @property
    def locked(self) -> bool:
        """This object holds the lock."""
        return self._lock_text is not None

    def _read_lock(self, now: float, machine: str | None) -> tuple[str | None, dict | None]:
        """(the lock file's text, its holder when the lock is fresh; None when free or stale). Stale: held by a
        process of this PC that no longer runs; or, held from another PC, older than VAULT_LOCK_STALE_H; or
        unreadable and older than a minute. A live process of this PC holds it however old."""
        try:
            text = self.lock_path.read_text(encoding="utf-8")
            age_file = now - self.lock_path.stat().st_mtime
        except FileNotFoundError:
            return None, None
        except OSError:
            return None, {"machine": "?", "pid": 0, "started": now}  # cannot tell: treat as held
        try:
            held = json.loads(text)
            started = float(held["started"])
        except (ValueError, KeyError, TypeError):
            return text, (None if age_file > LOCK_GRACE_S else {"machine": "?", "pid": 0, "started": now})
        if machine and held.get("machine") == machine and held.get("host") in (None, socket.gethostname()):
            pid = int(held.get("pid") or 0)
            alive = pid_alive(pid)
            born = _created(pid) if alive else None
            alive = alive and (born is None or born <= started + 5)  # not a later process given the same pid
            return text, (held if alive else None)
        return text, (None if now - started > VAULT_LOCK_STALE_H * 3600 else held)

    def lock_holder(self, now: float | None = None, machine: str | None = None) -> dict | None:
        return self._read_lock(time.time() if now is None else now, machine)[1]

    def lock(self, machine: str, now: float | None = None) -> None:
        """Take the lock: an exclusive create, so two starters never both hold it. A stale lock is removed only
        while it still holds the text judged stale."""
        now = time.time() if now is None else now
        text = json.dumps({"machine": machine, "host": socket.gethostname(), "pid": os.getpid(), "started": now})
        for _ in range(3):
            try:
                fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                old, held = self._read_lock(now, machine)
                if held is not None:
                    when = datetime.fromtimestamp(float(held.get("started") or now)).strftime("%d %b %H:%M")
                    raise VaultLocked(f"the vault is in use by the {held.get('machine')} (pid {held.get('pid')}, "
                                      f"since {when})") from None
                try:
                    if old is not None and self.lock_path.read_text(encoding="utf-8") == old:
                        self.lock_path.unlink()
                except FileNotFoundError:
                    pass
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            self._lock_text = text
            return
        raise VaultLocked("the vault was locked by another run just now")

    def unlock(self) -> None:
        if self._lock_text is None:
            return
        try:
            if self.lock_path.read_text(encoding="utf-8") == self._lock_text:
                self.lock_path.unlink()
        except OSError:
            pass
        self._lock_text = None

    @contextmanager
    def holding_lock(self, machine: str) -> Iterator[None]:
        """The lock for the block (already held: kept as it is)."""
        if self.locked:
            yield
            return
        self.lock(machine)
        try:
            yield
        finally:
            self.unlock()

    # ---- housekeeping
    @property
    def tmp_dir(self) -> Path:
        """The vault's own work folder (staged Git bundles, SQLite copies): emptied by every run."""
        folder = self.path / "tmp"
        folder.mkdir(exist_ok=True)
        return folder

    def clean_tmp(self) -> int:
        """Delete what a stopped run (a pulled drive) left behind: .tmp files under the vault's own folders and
        everything in its tmp folder. Only inside this vault folder, and only with the lock held."""
        gone = 0
        for sub in ("packs", "objects", "snapshots", "index", "tmp"):
            for dirpath, _dirs, names in os.walk(self.path / sub):
                for name in names:
                    if name.endswith(TMP) or sub == "tmp":
                        try:
                            os.unlink(os.path.join(dirpath, name))
                            gone += 1
                        except OSError:
                            pass
        return gone

    def log(self, line: str, now: float | None = None) -> None:
        stamp = datetime.fromtimestamp(time.time() if now is None else now).strftime("%Y-%m-%d %H:%M:%S")
        with (self.path / "log.txt").open("a", encoding="utf-8") as f:
            f.write(f"{stamp} {line}\n")

    def _quarantine(self, path: Path, why: str, name: str | None = None) -> None:
        """Rename a damaged pack or object to <name>.bad (kept, never deleted). Only with the lock held."""
        bad = path.with_name((name or path.name) + BAD)
        n = 1
        while bad.exists():
            n += 1
            bad = path.with_name(f"{name or path.name}.{n}{BAD}")
        os.replace(path, bad)
        line = f"quarantined {path.parent.name}/{path.name} as {bad.name}: {why}"
        self.problems.append(line)
        try:
            self.log(line)
        except OSError:
            pass

    def _check_space(self, need: int) -> None:
        free = shutil.disk_usage(self.path).free
        if free < need + self.min_free:
            raise VaultError(f"the vault's drive is nearly full ({human(free)} free): the run stopped")

    # ---- index
    @property
    def index_path(self) -> Path:
        return self.path / "index" / "packs.json"

    def pack_files(self) -> dict[str, Path]:
        folder = self.path / "packs"
        if not folder.is_dir():
            return {}
        return {p.name[:-4]: p for p in folder.iterdir() if p.name.endswith(".zip") and p.is_file()}

    def load_index(self) -> None:
        """Which pack holds each small object, from the index cache; a pack the cache lacks, or lists at another size,
        is read from its ZIP directory, and a pack gone from the drive is dropped. A pack that cannot be read is
        left out (its objects count as missing) and, with the lock held, quarantined. Large objects are listed from
        objects/."""
        try:
            doc = json.loads(self.index_path.read_text(encoding="utf-8"))
            cached = {k: v for k, v in doc["packs"].items() if isinstance(v, dict)}
            aside = {str(a) for a in doc.get("aside") or []}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            cached, aside = {}, set()
            self._index_dirty = True
        packs: dict[str, dict] = {}
        damaged: list[tuple[str, Path, str]] = []
        pending: list[tuple[str, Path]] = []
        files = self.pack_files()
        self._aside = {a for a in aside if a in files}  # set aside, its rename to .bad cut short (a pulled drive)
        for pack_id, path in sorted(files.items()):
            if pack_id in self._aside:
                pending.append((pack_id, path))
                continue
            size = path.stat().st_size
            entry = cached.get(pack_id)
            if entry and entry.get("size") == size and isinstance(entry.get("objects"), list):
                packs[pack_id] = entry
                continue
            self._index_dirty = True
            try:
                with _media_retry(lambda: zipfile.ZipFile(path)) as zf:
                    packs[pack_id] = {"size": size, "objects": zf.namelist()}
            except (zipfile.BadZipFile, OSError) as err:  # a plain OSError is the drive's: raised, nothing renamed
                if not is_damage(err):
                    raise
                damaged.append((pack_id, path, f"its ZIP directory is unreadable ({err})"))
        if set(cached) - set(packs) or aside != self._aside:
            self._index_dirty = True
        self._index_packs = packs
        # an object two packs claim (a salvage cut short): the newest pack (ids start with their UTC time), which
        # was checked when it was sealed
        self.packed = {sha: pack_id for pack_id, e in sorted(packs.items()) for sha in e["objects"]}
        self.large = set()
        objects = self.path / "objects"
        if objects.is_dir():
            for sub in objects.iterdir():
                if sub.is_dir():
                    self.large.update(p.name for p in sub.iterdir() if len(p.name) == 64)
        self._index_loaded = True
        for pack_id, path in pending:
            if self.locked:
                self._quarantine(path, "set aside by an earlier run whose rename was cut short")
                self._aside.discard(pack_id)
                self._index_dirty = True
            else:
                self.problems.append(f"pack {pack_id}: set aside, not yet renamed .bad")
        for pack_id, path, why in damaged:
            if self.locked:
                self.set_aside_pack(pack_id, path, why)
            else:
                self.problems.append(f"pack {pack_id}: {why}")

    def set_aside_pack(self, pack_id: str, path: Path, why: str) -> int:
        """A damaged pack (lock held): every member that still checks out is copied into a new pack, sealed and
        checked, and only then is the old pack renamed <id>.zip.bad (kept, never deleted). Only the truly damaged
        objects go missing; the next run stores them again if the PC still has them. Returns how many were kept."""
        self._index_packs.pop(pack_id, None)
        self.packed = {sha: pid for sha, pid in self.packed.items() if pid != pack_id}
        self._index_dirty = True
        kept = 0
        for sha, data in _intact_members(path):
            if self.put_bytes(sha, data):
                kept += 1
        self.seal()
        # the index (the new pack in, the old one out and listed as set aside) is on the drive before the rename,
        # so a run stopped between the two never counts the damaged objects as held again
        self._aside.add(pack_id)
        self.save_index()
        self._quarantine(path, f"{why}; {kept} intact objects moved to a new pack")
        self._aside.discard(pack_id)
        self._index_dirty = True
        self.save_index()
        return kept

    def save_index(self) -> None:
        if not self._index_dirty:
            return
        self.index_path.parent.mkdir(exist_ok=True)
        doc = {"format": VAULT_FORMAT, "packs": self._index_packs, "aside": sorted(self._aside)}
        _write_atomic(self.index_path, json.dumps(doc, separators=(",", ":")).encode())
        self._index_dirty = False

    def _ensure_index(self) -> None:
        if not self._index_loaded:
            self.load_index()

    def has(self, sha: str) -> bool:
        self._ensure_index()
        return sha in self.packed or sha in self.large or (self._pack is not None and sha in self._pack.held)

    def object_path(self, sha: str) -> Path:
        return self.path / "objects" / sha[:2] / sha

    # ---- writing (lock held)
    def put_bytes(self, sha: str, data: bytes) -> bool:
        """Store `data` under its sha256 (checked). False when the vault already holds it."""
        if sha256_bytes(data) != sha:
            raise SourceChanged(f"content does not hash to {sha[:12]}")
        if self.has(sha):
            return False
        if len(data) >= self.pack_max_object:
            self._check_space(len(data))
            dst = self.object_path(sha)
            dst.parent.mkdir(exist_ok=True)
            _write_atomic(dst, data)
            self.large.add(sha)
            return True
        if self._pack is None:
            self._check_space(self.pack_target)
            self._pack = _Pack(self.path / "packs", f"{utc_stamp(time.time())}-{uuid.uuid4().hex[:8]}")
        self._pack.add(sha, data)
        if self._pack.size() >= self.pack_target:
            self.seal()
        return True

    def put_file(self, sha: str, src: Path) -> bool:
        """Store a file under its sha256, streamed: small ones into the open pack, large ones to objects/. Raises
        SourceChanged when the PC's file cannot be read or no longer hashes to `sha`; an OSError is the drive's."""
        if self.has(sha):
            return False
        try:
            size = src.stat().st_size
        except OSError as err:
            raise SourceChanged(f"cannot read ({err.strerror or err})") from err
        if size < self.pack_max_object:
            return self.put_bytes(sha, _read_source(src))
        self._check_space(size)
        dst = self.object_path(sha)
        dst.parent.mkdir(exist_ok=True)
        tmp = dst.with_name(dst.name + TMP)
        h = hashlib.sha256()
        try:
            src_f = src.open("rb")
        except OSError as err:
            raise SourceChanged(f"cannot read ({err.strerror or err})") from err
        with src_f, tmp.open("wb") as out:
            while True:
                try:
                    chunk = src_f.read(CHUNK)
                except OSError as err:
                    out.close()
                    tmp.unlink(missing_ok=True)
                    raise SourceChanged(f"cannot read ({err.strerror or err})") from err
                if not chunk:
                    break
                h.update(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        if h.hexdigest() != sha:
            tmp.unlink(missing_ok=True)
            raise SourceChanged(f"changed while being copied (now {h.hexdigest()[:12]})")
        os.replace(tmp, dst)
        self.large.add(sha)
        return True

    def adopt(self, path: Path) -> tuple[str, int, bool]:
        """Store a work file already on the vault's drive (in tmp/), then delete it: (sha256, size, newly stored).
        A large one is renamed into objects/ (no second copy)."""
        h, size = hashlib.sha256(), 0
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(CHUNK), b""):
                h.update(chunk)
                size += len(chunk)
        sha = h.hexdigest()
        if self.has(sha):
            path.unlink()
            return sha, size, False
        if size >= self.pack_max_object:
            _fsync_path(path)
            dst = self.object_path(sha)
            dst.parent.mkdir(exist_ok=True)
            os.replace(path, dst)
            self.large.add(sha)
            return sha, size, True
        self.put_bytes(sha, path.read_bytes())
        path.unlink()
        return sha, size, True

    def seal(self) -> None:
        """Close the open pack, read every member back against its sha256 while it is still a .tmp, and only then
        rename it into place and index its objects (so only checked packs ever appear as .zip). A pack that fails is
        kept as <id>.zip.bad and the run stops (raises VaultError); the next run stores those objects again. The
        read-back proves the write path; it may be served from Windows' cache, so it is not a media test."""
        pack, self._pack = self._pack, None
        if pack is None:
            return
        if not pack.shas:
            pack.abort()
            return
        pack.finish()
        problems, _n, _b = _member_problems(pack.tmp, pack.shas)
        if problems:
            self._quarantine(pack.tmp, f"failed its check after writing ({'; '.join(problems[:3])})",
                             name=pack.final.name)
            raise VaultError(f"pack {pack.id} failed its check after writing: quarantined; the next run stores its "
                             "objects again")
        os.replace(pack.tmp, pack.final)
        self._index_packs[pack.id] = {"size": pack.final.stat().st_size, "objects": list(pack.shas)}
        self.packed.update((sha, pack.id) for sha in pack.shas)
        self._index_dirty = True

    def abort(self) -> None:
        """Drop the open pack (a run that failed): none of its objects count as stored."""
        pack, self._pack = self._pack, None
        if pack is not None:
            pack.abort()

    # ---- snapshots
    def snapshots(self, machine: str | None = None) -> list[Path]:
        """Snapshot files, oldest first (by the time in their names), of one machine or all."""
        base = self.path / "snapshots"
        folders = [base / machine] if machine else (sorted(p for p in base.iterdir() if p.is_dir())
                                                    if base.is_dir() else [])
        out: list[Path] = []
        for folder in folders:
            if folder.is_dir():
                out += sorted((p for p in folder.iterdir() if p.name.endswith(".json.gz")),
                              key=lambda p: stamp_time(p.name))
        return out

    @staticmethod
    def read_snapshot(path: Path) -> dict:
        try:
            with gzip.open(path, "rb") as f:
                doc = json.loads(f.read().decode("utf-8"))
            if not isinstance(doc, dict):
                raise ValueError("not a snapshot")
        except (OSError, ValueError, EOFError, zlib.error) as err:
            raise VaultError(f"snapshot {path.parent.name}/{path.name} unreadable ({err})") from err
        doc.setdefault("files", {})
        doc.setdefault("git", {})
        return doc

    def latest_readable(self, machine: str) -> tuple[Path, dict] | None:
        """The newest snapshot of `machine` that can be read; a damaged newer one is noted in `problems`."""
        for snap in reversed(self.snapshots(machine)):
            try:
                return snap, self.read_snapshot(snap)
            except VaultError as err:
                self.problems.append(str(err))
                if self.locked:
                    try:
                        self.log(f"{err}: the snapshot before it is used")
                    except OSError:
                        pass
        return None

    def latest(self, machine: str) -> dict | None:
        found = self.latest_readable(machine)
        return found[1] if found else None

    def find_snapshot(self, name: str | None, machine: str) -> Path:
        """A snapshot by name: None (the newest readable of `machine`), "<stamp>", "<machine>/<stamp>" or a path."""
        if name is None:
            found = self.latest_readable(machine)
            if not found:
                raise VaultError(f"no readable snapshot of the {machine} in the vault")
            return found[0]
        if Path(name).is_file():
            return Path(name)
        want = name.replace("\\", "/").removesuffix(".json.gz")
        for snap in self.snapshots(machine) + self.snapshots():
            if want in (snap.name.removesuffix(".json.gz"), f"{snap.parent.name}/{snap.name.removesuffix('.json.gz')}"):
                return snap
        raise VaultError(f"no snapshot {name!r}")

    def write_snapshot(self, machine: str, doc: dict, now: float) -> Path:
        folder = self.path / "snapshots" / machine
        folder.mkdir(parents=True, exist_ok=True)
        stamp = utc_stamp(now)
        path, n = folder / f"{stamp}.json.gz", 1
        while path.exists():
            n += 1
            path = folder / f"{stamp}-{n}.json.gz"
        raw = json.dumps(doc, separators=(",", ":"), sort_keys=True).encode("utf-8")
        buf = io.BytesIO()
        with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz:
            gz.write(raw)
        _write_atomic(path, buf.getvalue())
        return path

    # ---- reading back
    @contextmanager
    def open_object(self, sha: str) -> Iterator:
        """A binary stream of an object's bytes (a pack member's CRC is checked by zipfile as it is read)."""
        self._ensure_index()
        if sha in self.large:
            with self.object_path(sha).open("rb") as f:
                yield f
            return
        pack_id = self.packed.get(sha)
        if pack_id is None:
            raise VaultError(f"object {sha[:12]} is not in the vault")
        with zipfile.ZipFile(self.path / "packs" / f"{pack_id}.zip") as zf, zf.open(sha) as f:
            yield f

    def _hash_object(self, sha: str) -> tuple[str, int]:
        """The object's sha256 and size; "" for the sha when a read fails for damage (a bad sector)."""
        def read() -> tuple[str, int]:
            h, n = hashlib.sha256(), 0
            with self.open_object(sha) as f:
                for chunk in iter(lambda: f.read(CHUNK), b""):
                    h.update(chunk)
                    n += len(chunk)
            return h.hexdigest(), n

        try:
            return _media_retry(read)
        except OSError as err:
            if not is_damage(err):
                raise
            return "", 0

    def verify(self, sample_pct: float | None = None, seed: int | None = None, deadline: float | None = None,
               clock: Callable[[], float] = time.monotonic, since: float | None = None) -> VerifyReport:
        """Read packs and objects back and check each against its sha256 (all, or a random `sample_pct` %), and that
        every object the snapshots name is in the vault: every snapshot, or with `since` only each machine's
        newest and those written after `since`. With the lock held, a damaged pack keeps its intact members in a new
        pack and is set aside, and a damaged large object is set aside; the next backup stores what was lost again.
        Only evidence of damage counts (a bad ZIP, a wrong sha256, or a Windows data/corrupt-file error): a pack or
        object that cannot be read for another drive error is left as it is, listed in report.unread, and the check
        goes on with the rest. Stops at `deadline` (report.stopped)."""
        self.load_index()
        rng = random.Random(seed)
        rep = VerifyReport()
        rep.errors += self.problems  # packs found unreadable just now (quarantined when the lock is held)

        def chosen() -> bool:
            return sample_pct is None or rng.random() * 100 < sample_pct

        def out_of_time() -> bool:
            rep.stopped = rep.stopped or (deadline is not None and clock() > deadline)
            return rep.stopped

        for pack_id, path in sorted(self.pack_files().items()):
            if out_of_time():
                return rep
            rep.packs += 1
            try:
                problems, checked, nbytes = _member_problems(path, chosen=chosen)
            except OSError as err:  # the drive's, not damage: left as is, the rest is still checked
                rep.unread.append(f"pack {pack_id}: {err}")
                continue
            rep.objects += checked
            rep.bytes += nbytes
            if problems:
                rep.errors += [f"pack {pack_id}: {p}" for p in problems]
                if self.locked:
                    self.set_aside_pack(pack_id, path, "; ".join(problems[:3]))
                    rep.quarantined.append(f"pack {pack_id}")
        for sha in sorted(self.large):
            if not chosen():
                continue
            if out_of_time():
                return rep
            try:
                got, n = self._hash_object(sha)
            except OSError as err:  # the drive's, not damage: left as is
                rep.unread.append(f"object {sha[:12]}: {err}")
                continue
            rep.objects += 1
            rep.bytes += n
            if got != sha:
                rep.errors.append(f"object {sha[:12]}: does not match its sha256")
                if self.locked:
                    self._quarantine(self.object_path(sha), "does not match its sha256")
                    rep.quarantined.append(f"object {sha[:12]}")
        if rep.quarantined:
            self.load_index()
        snaps = self.snapshots()
        if since is not None:
            newest = {}
            for snap in snaps:
                newest[snap.parent.name] = snap
            snaps = [s for s in snaps if s in newest.values() or stamp_time(s.name)[0] > since]
        for snap in snaps:
            if out_of_time():
                return rep
            rep.snapshots += 1
            try:
                doc = self.read_snapshot(snap)
            except VaultError as err:
                rep.errors.append(str(err))
                continue
            shas = [e[0] for e in doc["files"].values()]
            for entry in doc["git"].values():
                if isinstance(entry, dict):
                    shas += [b[0] for b in entry.get("chain") or []]
            lost = sum(1 for s in shas if not self.has(s))
            if lost:
                rep.errors.append(f"snapshot {snap.parent.name}/{snap.name}: {lost} objects missing from the vault")
        return rep

    def restore(self, doc: dict, prefix: str, to_dir: Path, overwrite: bool = False,
                machine: str = "restore") -> RestoreReport:
        """Write the snapshot's files under `prefix` into to_dir/<path>, each checked against its sha256 before it is
        renamed into place. A file already there with the right content is left; one with other content is kept,
        or with `overwrite` replaced only after its current content is stored in the vault (under the vault's lock;
        logged) - if that store fails, it is not replaced."""
        rep = RestoreReport()
        prefix = prefix.replace("\\", "/").strip("/")
        to_dir = Path(to_dir)
        todo: list[tuple[str, str]] = []
        replace: dict[str, Path] = {}
        for rel, entry in sorted(doc["files"].items()):
            if prefix and rel != prefix and not rel.startswith(prefix + "/"):
                continue
            if not safe_rel(rel):
                rep.refused.append(f"{rel}: not a safe path")
                continue
            dst = to_dir / rel
            try:
                if dst.exists() and not dst.is_file():
                    rep.refused.append(f"{rel}: a folder is in its place")
                    continue
                if dst.is_file():
                    if _file_sha(dst) == entry[0]:
                        rep.same.append(rel)
                        continue
                    if not overwrite:
                        rep.kept.append(rel)
                        continue
                    replace[rel] = dst
            except OSError as err:
                rep.refused.append(f"{rel}: cannot read what is there ({err.strerror or err})")
                continue
            todo.append((rel, entry[0]))
        if replace:
            self._save_live(replace, rep, machine)
            todo = [(rel, sha) for rel, sha in todo if rel not in replace or rel in rep.saved]
        for rel, sha in todo:
            dst = to_dir / rel
            tmp = dst.with_name(dst.name + RESTORE_TMP)
            h = hashlib.sha256()
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                with self.open_object(sha) as src, tmp.open("wb") as out:
                    for chunk in iter(lambda: src.read(CHUNK), b""):
                        h.update(chunk)
                        out.write(chunk)
            except (OSError, KeyError, zipfile.BadZipFile, zlib.error, EOFError, VaultError) as err:
                _unlink_quietly(tmp)
                rep.refused.append(f"{rel}: not written ({err})")
                continue
            if h.hexdigest() != sha:
                _unlink_quietly(tmp)
                rep.refused.append(f"{rel}: the vault's copy does not match its sha256")
                continue
            try:
                os.replace(tmp, dst)
            except OSError as err:
                _unlink_quietly(tmp)
                rep.refused.append(f"{rel}: cannot be put in place ({err.strerror or err})")
                continue
            rep.written.append(rel)
        return rep

    def _save_live(self, replace: dict[str, Path], rep: RestoreReport, machine: str) -> None:
        """Store the live files a restore is about to replace; those stored go to rep.saved, the rest to refused."""
        failed: set[str] = set()
        try:
            with self.holding_lock(machine):
                self.load_index()
                stored: dict[str, str] = {}
                for rel, dst in replace.items():
                    try:
                        sha = _file_sha(dst)
                    except OSError as err:
                        failed.add(rel)
                        rep.refused.append(f"{rel}: its live copy could not be read, so not replaced ({err})")
                        continue
                    try:
                        self.put_file(sha, dst)
                    except SourceChanged as err:
                        failed.add(rel)
                        rep.refused.append(f"{rel}: its live copy could not be stored first, so not replaced ({err})")
                        continue
                    stored[rel] = sha
                self.seal()
                self.save_index()
                for rel, sha in stored.items():
                    self.log(f"restore on the {machine}: stored the live {rel} ({sha[:12]}) before replacing it")
                    rep.saved.append(rel)
        except (OSError, VaultError) as err:
            self.abort()
            rep.refused += [f"{rel}: its live copy could not be stored first, so not replaced ({err})"
                            for rel in replace if rel not in failed]
            rep.saved.clear()

    def save_object(self, sha: str, dst: Path) -> None:
        """Copy one object (a Git bundle) to dst, checked against its sha256."""
        tmp = dst.with_name(dst.name + RESTORE_TMP)
        h = hashlib.sha256()
        with self.open_object(sha) as src, tmp.open("wb") as out:
            for chunk in iter(lambda: src.read(CHUNK), b""):
                h.update(chunk)
                out.write(chunk)
        if h.hexdigest() != sha:
            tmp.unlink(missing_ok=True)
            raise VaultError(f"object {sha[:12]} does not match its sha256")
        os.replace(tmp, dst)

    def usage(self) -> dict:
        self.load_index()
        packs = self.pack_files()
        pack_bytes = sum(p.stat().st_size for p in packs.values())
        large_bytes = sum(self.object_path(s).stat().st_size for s in self.large)
        per_machine = {}
        for snap in self.snapshots():
            n, _last = per_machine.get(snap.parent.name, (0, ""))
            per_machine[snap.parent.name] = (n + 1, snap.name.removesuffix(".json.gz"))  # oldest first
        bad = sorted(p.name for p in self.path.rglob(f"*{BAD}"))
        return {"packs": len(packs), "pack_bytes": pack_bytes, "packed_objects": len(self.packed),
                "large_objects": len(self.large), "large_bytes": large_bytes, "snapshots": per_machine,
                "bad": bad, "free": shutil.disk_usage(self.path).free}


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _read_source(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as err:
        raise SourceChanged(f"cannot read ({err.strerror or err})") from err


def _file_sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def check_manifest(doc: dict, manifest: Path, prefix: str, fold: bool | None = None,
                   vault: Vault | None = None) -> ManifestReport:
    """Compare a manifest's (path, sha256) rows with a snapshot: each row's file is <prefix>/<path>; on Windows
    (`fold`) paths match whatever their case. With `vault` (content only), each row's sha256 need only be somewhere
    in the vault, whatever the path."""
    rep = ManifestReport()
    prefix = prefix.replace("\\", "/").strip("/")
    fold = sys.platform == "win32" if fold is None else fold
    files = {k.casefold(): v for k, v in doc["files"].items()} if fold else doc["files"]
    with Path(manifest).open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        fields = {k.lower(): k for k in reader.fieldnames or []}
        if "path" not in fields or "sha256" not in fields:
            raise VaultError(f"{manifest}: needs 'path' and 'sha256' columns")
        for row in reader:
            path = (row[fields["path"]] or "").replace("\\", "/").strip("/")
            want = (row[fields["sha256"]] or "").strip().lower()
            rel = f"{prefix}/{path}" if prefix else path
            if vault is not None:
                (rep.match if vault.has(want) else rep.missing).append(rel)
                continue
            entry = files.get(rel.casefold() if fold else rel)
            if entry is None:
                rep.missing.append(rel)
            elif entry[0] != want:
                rep.mismatch.append(rel)
            else:
                rep.match.append(rel)
    return rep


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"
