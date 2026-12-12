"""The vault's store on a removable drive (design: docs/superpowers/specs/2026-12-13-vault-design.md): finding and
creating it, its one-writer lock, content-addressed objects (small ones in sealed ZIP packs, large ones as plain
files), the pack index cache, dated snapshots, and reading back: verify, restore, check a manifest.

Nothing a run writes is visible until it is complete: a pack, an object or a snapshot is written as `<name>.tmp`,
flushed to the drive, then renamed into place. A `.tmp` left by a pulled drive is deleted by the next run. The index
(sha256 -> pack) is a cache derived from the packs' own ZIP directories and is rebuilt whenever it disagrees with them.
Standard library only."""
from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import os
import random
import socket
import sys
import time
import uuid
import zipfile
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .runlock import pid_alive
from .settings import (PACK_DEFLATE_SAVING, PACK_MAX_OBJECT, PACK_TARGET, VAULT_DIR, VAULT_FORMAT,
                       VAULT_LOCK_STALE_H)

TMP = ".tmp"
CHUNK = 1 << 20
ZIP_TIME = (1980, 1, 1, 0, 0, 0)  # members carry no date: an object is its content, not when it was packed
LOCK_GRACE_S = 60  # a lock file this young whose content cannot be read is still being written
README = """MachineSync vault: an offline backup of the PCs' data files and Git history (written by machine_sync).

Layout
  VAULT.json                 this vault's id and format
  packs/<id>.zip             small files, one ZIP member per distinct content, named by its sha256
  objects/<ab>/<sha256>      large files, stored as they are
  snapshots/<pc>/<when>.json.gz   one per backup run: path -> [sha256, size, mtime_ns], and git -> bundle
  index/packs.json           a cache (sha256 -> pack); safe to delete, it is rebuilt from the packs
  lock, log.txt              the one-writer lock and one line per run

Restoring without the tool
  1. Open the snapshot (gzip, then JSON) and find the file's sha256.
  2. Unzip that member from whichever pack holds it (any unzip tool), or copy objects/<first two>/<sha256>.
  3. Rename it to the file's name. A Git repo's history is a bundle: save its object as repo.bundle, then
     `git clone repo.bundle repo`.
With the tool: python -m machine_sync vault restore <path prefix> --to <folder>.
"""


class VaultError(Exception):
    """A problem with the vault itself (missing, unreadable, locked, a drive error): the run stops."""


class VaultLocked(VaultError):
    pass


class SourceChanged(Exception):
    """The PC's file changed while it was being copied: left for the next run."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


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


def vault_dir(path: Path) -> Path | None:
    """The vault folder for `path`: the folder itself when it holds VAULT.json, else its MachineSyncVault folder."""
    path = Path(path)
    for cand in (path, path / VAULT_DIR):
        try:
            if (cand / "VAULT.json").is_file():
                return cand
        except OSError:
            continue
    return None


def find_vault(roots: list[Path] | None = None, prefer_id: str | None = None, **kw) -> Vault | None:
    """The vault on one of `roots` (default: every drive), the one with id `prefer_id` first. An unreadable vault
    is skipped."""
    found = []
    for root in drive_roots() if roots is None else roots:
        where = vault_dir(root)
        if where is None:
            continue
        try:
            found.append(Vault(where, **kw))
        except VaultError:
            continue
    found.sort(key=lambda v: v.id != prefer_id)
    return found[0] if found else None


def init_vault(root: Path, now: float | None = None, **kw) -> Vault:
    """Make <root>\\MachineSyncVault (refuses if a vault is already there)."""
    where = Path(root) / VAULT_DIR
    if where.exists():
        raise VaultError(f"{where} already exists")
    where.mkdir(parents=True)
    for sub in ("packs", "objects", "snapshots", "index"):
        (where / sub).mkdir()
    meta = {"id": uuid.uuid4().hex, "format": VAULT_FORMAT,
            "created": datetime.fromtimestamp(now or time.time()).isoformat(timespec="seconds")}
    _write_atomic(where / "VAULT.json", json.dumps(meta, indent=1).encode())
    _write_atomic(where / "README.txt", README.replace("\n", "\r\n").encode())
    return Vault(where, **kw)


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

    @property
    def ok(self) -> bool:
        return not self.errors


@dataclass
class RestoreReport:
    written: list[str] = field(default_factory=list)
    same: list[str] = field(default_factory=list)  # already there with the right content
    kept: list[str] = field(default_factory=list)  # there with other content and not replaced (no overwrite)
    refused: list[str] = field(default_factory=list)  # the vault's copy did not match its sha256: not written

    @property
    def ok(self) -> bool:
        return not self.refused


@dataclass
class ManifestReport:
    match: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)  # not in the snapshot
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

    def seal(self) -> None:
        self.zf.close()
        self.f.flush()
        os.fsync(self.f.fileno())
        self.f.close()
        os.replace(self.tmp, self.final)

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


# ----------------------------------------------------------------- the store
class Vault:
    def __init__(self, path: Path, pack_max_object: int = PACK_MAX_OBJECT, pack_target: int = PACK_TARGET) -> None:
        self.path = Path(path)
        try:
            self.meta = json.loads((self.path / "VAULT.json").read_text(encoding="utf-8"))
            self.id = str(self.meta["id"])
        except (OSError, ValueError, KeyError, TypeError) as err:
            raise VaultError(f"{self.path}: VAULT.json unreadable ({err})") from err
        if int(self.meta.get("format") or 0) > VAULT_FORMAT:
            raise VaultError(f"{self.path}: written by a newer tool (format {self.meta.get('format')})")
        self.pack_max_object, self.pack_target = pack_max_object, pack_target
        self.packed: dict[str, str] = {}  # sha256 -> pack id
        self.large: set[str] = set()
        self._index_packs: dict[str, dict] = {}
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

    def lock_holder(self, now: float | None = None, machine: str | None = None) -> dict | None:
        """Who holds a fresh lock (None: free, or stale). Stale: older than VAULT_LOCK_STALE_H, or held by a process
        on `machine` (this PC) that no longer runs, or unreadable and older than a minute."""
        now = time.time() if now is None else now
        try:
            text = self.lock_path.read_text(encoding="utf-8")
            age_file = now - self.lock_path.stat().st_mtime
        except FileNotFoundError:
            return None
        except OSError:
            return {"machine": "?", "pid": 0, "started": now}  # cannot tell: treat as held
        try:
            held = json.loads(text)
            started = float(held["started"])
        except (ValueError, KeyError, TypeError):
            return None if age_file > LOCK_GRACE_S else {"machine": "?", "pid": 0, "started": now}
        if now - started > VAULT_LOCK_STALE_H * 3600:
            return None
        if machine and held.get("machine") == machine and held.get("host") in (None, socket.gethostname()) \
                and not pid_alive(int(held.get("pid") or 0)):
            return None
        return held

    def lock(self, machine: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        held = self.lock_holder(now, machine)
        if held is not None:
            when = datetime.fromtimestamp(float(held.get("started") or now)).strftime("%d %b %H:%M")
            raise VaultLocked(f"the vault is in use by the {held.get('machine')} (pid {held.get('pid')}, since {when})")
        try:
            self.lock_path.unlink()  # stale (or none)
        except FileNotFoundError:
            pass
        text = json.dumps({"machine": machine, "host": socket.gethostname(), "pid": os.getpid(), "started": now})
        try:
            fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError as err:
            raise VaultLocked("the vault was locked by another run just now") from err
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        self._lock_text = text

    def unlock(self) -> None:
        if self._lock_text is None:
            return
        try:
            if self.lock_path.read_text(encoding="utf-8") == self._lock_text:
                self.lock_path.unlink()
        except OSError:
            pass
        self._lock_text = None

    # ---- housekeeping
    def clean_tmp(self) -> int:
        """Delete the .tmp files a stopped run (a pulled drive) left behind. Only call with the lock held."""
        gone = 0
        for sub in ("packs", "objects", "snapshots", "index"):
            for dirpath, _dirs, names in os.walk(self.path / sub):
                for name in names:
                    if name.endswith(TMP):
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
        is read from its ZIP directory, and a pack gone from the drive is dropped. Large objects are listed from
        objects/."""
        try:
            doc = json.loads(self.index_path.read_text(encoding="utf-8"))
            cached = {k: v for k, v in doc["packs"].items() if isinstance(v, dict)}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            cached = {}
            self._index_dirty = True
        packs: dict[str, dict] = {}
        for pack_id, path in sorted(self.pack_files().items()):
            size = path.stat().st_size
            entry = cached.get(pack_id)
            if entry and entry.get("size") == size and isinstance(entry.get("objects"), list):
                packs[pack_id] = entry
                continue
            self._index_dirty = True
            try:
                with zipfile.ZipFile(path) as zf:
                    packs[pack_id] = {"size": size, "objects": zf.namelist()}
            except (OSError, zipfile.BadZipFile) as err:
                raise VaultError(f"pack {path.name} unreadable ({err})") from err
        if set(cached) - set(packs):
            self._index_dirty = True
        self._index_packs = packs
        self.packed = {sha: pack_id for pack_id, e in packs.items() for sha in e["objects"]}
        self.large = set()
        objects = self.path / "objects"
        if objects.is_dir():
            for sub in objects.iterdir():
                if sub.is_dir():
                    self.large.update(p.name for p in sub.iterdir() if len(p.name) == 64)
        self._index_loaded = True

    def save_index(self) -> None:
        if not self._index_dirty:
            return
        self.index_path.parent.mkdir(exist_ok=True)
        doc = {"format": VAULT_FORMAT, "packs": self._index_packs}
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
            dst = self.object_path(sha)
            dst.parent.mkdir(exist_ok=True)
            _write_atomic(dst, data)
            self.large.add(sha)
            return True
        if self._pack is None:
            stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
            self._pack = _Pack(self.path / "packs", f"{stamp}-{uuid.uuid4().hex[:8]}")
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

    def seal(self) -> None:
        """Close the open pack and rename it into place; its objects join the index."""
        pack, self._pack = self._pack, None
        if pack is None:
            return
        if not pack.shas:
            pack.abort()
            return
        pack.seal()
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
        """Snapshot files, oldest first (by name), of one machine or all."""
        base = self.path / "snapshots"
        folders = [base / machine] if machine else (sorted(p for p in base.iterdir() if p.is_dir())
                                                    if base.is_dir() else [])
        out: list[Path] = []
        for folder in folders:
            if folder.is_dir():
                out += sorted(p for p in folder.iterdir() if p.name.endswith(".json.gz"))
        return out

    @staticmethod
    def read_snapshot(path: Path) -> dict:
        try:
            with gzip.open(path, "rb") as f:
                doc = json.loads(f.read().decode("utf-8"))
        except (OSError, ValueError, EOFError) as err:
            raise VaultError(f"snapshot {path.name} unreadable ({err})") from err
        doc.setdefault("files", {})
        doc.setdefault("git", {})
        return doc

    def latest(self, machine: str) -> dict | None:
        snaps = self.snapshots(machine)
        return self.read_snapshot(snaps[-1]) if snaps else None

    def find_snapshot(self, name: str | None, machine: str) -> Path:
        """A snapshot by name: None (the latest of `machine`), "<stamp>", "<machine>/<stamp>" or a path."""
        if name is None:
            snaps = self.snapshots(machine)
            if not snaps:
                raise VaultError(f"no snapshot of the {machine} in the vault yet")
            return snaps[-1]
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
        stamp = datetime.fromtimestamp(now).strftime("%Y-%m-%dT%H%M%S")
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
        h, n = hashlib.sha256(), 0
        with self.open_object(sha) as f:
            for chunk in iter(lambda: f.read(CHUNK), b""):
                h.update(chunk)
                n += len(chunk)
        return h.hexdigest(), n

    def verify(self, sample_pct: float | None = None, seed: int | None = None) -> VerifyReport:
        """Read packs and objects back and check each against its sha256 (all, or a random `sample_pct` %), and that
        every object any snapshot names is in the vault."""
        self.load_index()
        rng = random.Random(seed)
        rep = VerifyReport()

        def chosen() -> bool:
            return sample_pct is None or rng.random() * 100 < sample_pct

        for pack_id, path in sorted(self.pack_files().items()):
            rep.packs += 1
            try:
                with zipfile.ZipFile(path) as zf:
                    for sha in zf.namelist():
                        if not chosen():
                            continue
                        try:
                            h, n = hashlib.sha256(), 0
                            with zf.open(sha) as f:
                                for chunk in iter(lambda: f.read(CHUNK), b""):
                                    h.update(chunk)
                                    n += len(chunk)
                        except (OSError, zipfile.BadZipFile, zlib.error, EOFError) as err:
                            rep.errors.append(f"pack {pack_id}: {sha[:12]} unreadable ({err})")
                            continue
                        rep.objects += 1
                        rep.bytes += n
                        if h.hexdigest() != sha:
                            rep.errors.append(f"pack {pack_id}: {sha[:12]} does not match its sha256")
            except (OSError, zipfile.BadZipFile) as err:
                rep.errors.append(f"pack {pack_id}: unreadable ({err})")
        for sha in sorted(self.large):
            if not chosen():
                continue
            try:
                got, n = self._hash_object(sha)
            except OSError as err:
                rep.errors.append(f"object {sha[:12]}: unreadable ({err})")
                continue
            rep.objects += 1
            rep.bytes += n
            if got != sha:
                rep.errors.append(f"object {sha[:12]}: does not match its sha256")
        for snap in self.snapshots():
            rep.snapshots += 1
            try:
                doc = self.read_snapshot(snap)
            except VaultError as err:
                rep.errors.append(str(err))
                continue
            entries = list(doc["files"].values()) + list(doc["git"].values())
            lost = sum(1 for e in entries if not self.has(e[0]))
            if lost:
                rep.errors.append(f"snapshot {snap.parent.name}/{snap.name}: {lost} objects missing from the vault")
        return rep

    def restore(self, doc: dict, prefix: str, to_dir: Path, overwrite: bool = False) -> RestoreReport:
        """Write the snapshot's files under `prefix` into to_dir/<path>, each checked against its sha256 before it is
        renamed into place. A file already there with the right content is left; one with other content is kept
        unless `overwrite`."""
        rep = RestoreReport()
        prefix = prefix.replace("\\", "/").strip("/")
        to_dir = Path(to_dir)
        for rel, entry in sorted(doc["files"].items()):
            if prefix and rel != prefix and not rel.startswith(prefix + "/"):
                continue
            sha = entry[0]
            if not safe_rel(rel):
                rep.refused.append(f"{rel}: not a safe path")
                continue
            dst = to_dir / rel
            if dst.is_file():
                if _file_sha(dst) == sha:
                    rep.same.append(rel)
                    continue
                if not overwrite:
                    rep.kept.append(rel)
                    continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(dst.name + ".vault-tmp")
            h = hashlib.sha256()
            try:
                with self.open_object(sha) as src, tmp.open("wb") as out:
                    for chunk in iter(lambda: src.read(CHUNK), b""):
                        h.update(chunk)
                        out.write(chunk)
            except (OSError, zipfile.BadZipFile, zlib.error, EOFError, VaultError) as err:
                tmp.unlink(missing_ok=True)
                rep.refused.append(f"{rel}: unreadable in the vault ({err})")
                continue
            if h.hexdigest() != sha:
                tmp.unlink(missing_ok=True)
                rep.refused.append(f"{rel}: the vault's copy does not match its sha256")
                continue
            os.replace(tmp, dst)
            rep.written.append(rel)
        return rep

    def save_object(self, sha: str, dst: Path) -> None:
        """Copy one object (a Git bundle) to dst, checked against its sha256."""
        tmp = dst.with_name(dst.name + ".vault-tmp")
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
            n, last = per_machine.get(snap.parent.name, (0, ""))
            per_machine[snap.parent.name] = (n + 1, max(last, snap.name.removesuffix(".json.gz")))
        return {"packs": len(packs), "pack_bytes": pack_bytes, "packed_objects": len(self.packed),
                "large_objects": len(self.large), "large_bytes": large_bytes, "snapshots": per_machine}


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


def check_manifest(doc: dict, manifest: Path, prefix: str) -> ManifestReport:
    """Compare a manifest's (path, sha256) rows with a snapshot: each row's file is <prefix>/<path>."""
    rep = ManifestReport()
    prefix = prefix.replace("\\", "/").strip("/")
    with Path(manifest).open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        fields = {k.lower(): k for k in reader.fieldnames or []}
        if "path" not in fields or "sha256" not in fields:
            raise VaultError(f"{manifest}: needs 'path' and 'sha256' columns")
        for row in reader:
            path = (row[fields["path"]] or "").replace("\\", "/").strip("/")
            want = (row[fields["sha256"]] or "").strip().lower()
            rel = f"{prefix}/{path}" if prefix else path
            entry = doc["files"].get(rel)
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

