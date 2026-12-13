"""A vault backup run, the sync's automatic start of one, and the `vault` commands (design:
docs/superpowers/specs/2026-12-13-vault-design.md).

A run lists the data set with the sync's own rules (data_files: secrets such as JPMQS.txt and .env never reach the
drive), hashes each file with a PC-side cache keyed by (path, size, mtime_ns) so only new or changed files are read,
stores each content the vault lacks (an SQLite database as a consistent copy made with SQLite's own backup), adds to
each Git repo's chain of bundles what is new since its last bundle, and writes a snapshot last, only when the whole
data set was gone through and something differs from the last snapshot. A run stopped by its time budget keeps the
packs it sealed, so the next run continues where it stopped."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .data_files import data_files, is_sqlite, only_by_also
from .gitops import git
from .settings import (STABLE_S, VAULT_BUDGET_MIN, VAULT_CHAIN_MAX, VAULT_EVERY_H, VAULT_FORMAT, VAULT_FULL_DAYS,
                       VAULT_ALSO, VAULT_RETRY_MIN, VAULT_SECRET_SOURCES, VAULT_VERIFY_DAYS, VAULT_VERIFY_SAMPLE, VAULT_WARN_DAYS, Settings)
from .vault import (CHUNK, SourceChanged, Vault, VaultError, check_manifest, find_vault, human, init_vault,
                    vault_dir)

HASH_CACHE = "vault_hashes.json"  # MachineSync\vault_hashes.json: path -> [size, mtime_ns, sha256(, sqlite side)]
RECORD = "vault.json"  # MachineSync\vault.json: the vault this PC last used, its last backup and verify
CACHE_SAVE_FILES, CACHE_SAVE_S = 5000, 300  # a long first run saves the hash cache this often
# refs never bundled: a stash can hold ignored files (.env, JPMQS.txt: `git stash -a`), filter-branch's backups keep
# what was purged, and remote-tracking refs are GitHub's copy (and move with every fetch)
SKIP_REFS = ("refs/stash", "refs/original/", "refs/remotes/")
# What a file kept only through VAULT_ALSO (logs the sync skips) must not hold: an unredacted key-like parameter, or a
# bearer token. A value that is a redaction marker (REDACTED, xxxx, a placeholder) is fine.
KEY_LIKE = re.compile(rb"""(?i)(?<![a-z0-9])(?:api[_-]?key|apikey|access[_-]?token|client[_-]?secret|token|secret
    |password|passwd|key)["']?\s*[=:]\s*["']?([a-z0-9_\-]{16,})""".replace(b"\n    ", b""))
BEARER = re.compile(rb"""(?i)authorization["']?\s*[=:]\s*["']?bearer\s+([a-z0-9._~+/\-]{20,}=*)""")
REDACTION = re.compile(rb"(?i)redact|mask|hidden|placeholder|^your|^(x+|_+|-+|0+)$")
SCAN_OVERLAP = 4096  # bytes a streamed scan carries over between chunks, so a match across a chunk edge is seen


@dataclass
class BackupResult:
    files: int = 0  # data files in the snapshot
    hashed: int = 0  # files read because the hash cache did not know them
    new_objects: int = 0
    new_bytes: int = 0
    bundles: int = 0  # Git bundles made this run
    unstable: int = 0  # changed in the last STABLE_S, or while being copied: the last snapshot's version kept
    unreadable: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)  # VAULT_ALSO files that may hold a secret: previous version kept
    problems: list[str] = field(default_factory=list)  # damaged packs or snapshots found (quarantined, or skipped)
    complete: bool = False  # the whole data set was gone through (not stopped by the budget or an error)
    snapshot: Path | None = None  # written this run (None: stopped, or nothing changed)
    error: str | None = None
    verify: str | None = None

    def line(self) -> str:
        if self.error:
            head = f"stopped by an error: {self.error}"
        elif not self.complete:
            head = "stopped at its time budget (the next run continues)"
        elif self.snapshot:
            head = f"snapshot {self.snapshot.parent.name}/{self.snapshot.name}"
        else:
            head = "nothing changed since the last snapshot"
        extra = [f"{self.files:,} files", f"{self.new_objects:,} new objects ({human(self.new_bytes)})"]
        if self.bundles:
            extra.append(f"{self.bundles} Git bundles")
        if self.unstable:
            extra.append(f"{self.unstable} being written (previous version kept)")
        if self.unreadable:
            extra.append(f"{len(self.unreadable)} unreadable")
        if self.refused:
            extra.append(f"{len(self.refused)} refused: possible secret in {', '.join(self.refused[:3])}")
        if self.problems:
            extra.append(f"{len(self.problems)} damaged parts of the vault set aside (see log.txt)")
        if self.verify:
            extra.append(self.verify)
        return f"backup: {head}; " + ", ".join(extra)


# ----------------------------------------------------------------- the PC's side: record and hash cache
def _read_json(path: Path) -> dict:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path: Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".msync-tmp")
    with tmp.open("w", encoding="utf-8") as f:
        f.write(json.dumps(doc, separators=(",", ":")))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def record_state(cfg: Settings) -> tuple[dict, str | None]:
    """(this PC's vault record, a problem): {} and None when the PC has no vault; {} and why when the record exists
    but cannot be read."""
    path = cfg.sync_dir / RECORD
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, None
    except OSError as err:
        return {}, f"{path} unreadable ({err.strerror or err})"
    try:
        doc = json.loads(text)
    except ValueError as err:
        return {}, f"{path} unreadable ({err})"
    return (doc, None) if isinstance(doc, dict) else ({}, f"{path} unreadable (not a record)")


def read_record(cfg: Settings) -> dict:
    return record_state(cfg)[0]


def update_record(cfg: Settings, **changes) -> dict:
    rec = read_record(cfg)
    rec.update(changes)
    _write_json(cfg.sync_dir / RECORD, rec)
    return rec


def _load_cache(cfg: Settings) -> dict:
    doc = _read_json(cfg.sync_dir / HASH_CACHE)
    files = doc.get("files") if isinstance(doc.get("files"), dict) else {}
    bundles = doc.get("bundles") if isinstance(doc.get("bundles"), dict) else {}
    return {"files": files, "bundles": bundles}


def _save_cache(cfg: Settings, cache: dict) -> None:
    try:
        _write_json(cfg.sync_dir / HASH_CACHE, cache)
    except OSError:
        pass  # only a cache: the next run hashes again


def _hash_path(path: Path) -> str:
    """sha256 of a file on the PC (an error reading it: SourceChanged)."""
    h = hashlib.sha256()
    try:
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(CHUNK), b""):
                h.update(chunk)
    except OSError as err:
        raise SourceChanged(f"cannot read ({err.strerror or err})") from err
    return h.hexdigest()


def _read_bytes(path: Path) -> bytes:
    """A small file's bytes, from the PC (an error reading it: SourceChanged)."""
    try:
        return path.read_bytes()
    except OSError as err:
        raise SourceChanged(f"cannot read ({err.strerror or err})") from err


def _stat(path: Path) -> os.stat_result:
    try:
        return path.stat()
    except OSError as err:
        raise SourceChanged(f"cannot read ({err.strerror or err})") from err


# ----------------------------------------------------------------- SQLite
def sqlite_side(path: Path) -> list:
    """The SQLite side files beside a database (its -wal or -journal: [suffix, size, mtime_ns]); with the main
    file's size and time they tell whether the database changed, without reading it."""
    out = []
    for suffix in ("-wal", "-journal"):
        try:
            st = Path(f"{path}{suffix}").stat()
        except OSError:
            continue
        out.append([suffix, st.st_size, st.st_mtime_ns])
    return out


def sqlite_copy(src: Path, dst: Path) -> None:
    """A consistent copy of an SQLite database (its WAL included) made with SQLite's backup API, opened read-only:
    the database and its -wal/-journal are never written. With a -wal or -journal beside it the open is `mode=ro`
    (SQLite may then create or touch the -shm, which is not data); with neither, `immutable=1` (nothing beside it is
    touched), and the copy counts only if the database did not change while it was read. There is no read-write
    fallback: when the read-only copy fails, SourceChanged (the previous snapshot's entry is kept)."""
    side = any(Path(f"{src}{s}").exists() for s in ("-wal", "-journal"))
    try:
        before = src.stat()
        conn = sqlite3.connect(src.resolve().as_uri() + ("?mode=ro" if side else "?mode=ro&immutable=1"),
                               uri=True, timeout=30)
        try:
            out = sqlite3.connect(str(dst))
            try:
                conn.backup(out)
            finally:
                out.close()
        finally:
            conn.close()
        after = src.stat()
        if not side and ((after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns)
                         or any(Path(f"{src}{s}").exists() for s in ("-wal", "-journal"))):
            raise SourceChanged("changed while being copied")
    except (sqlite3.Error, OSError) as err:
        raise SourceChanged(f"SQLite copy failed ({err})") from err
    finally:
        for suffix in ("-wal", "-shm", "-journal"):
            Path(f"{dst}{suffix}").unlink(missing_ok=True)


# ----------------------------------------------------------------- Git repos
def git_repos(cfg: Settings) -> dict[str, Path]:
    """Name -> folder of every local Git repo to bundle: the sync's repos, and the Git repos directly under the plain
    roots (MarcoSynegy/fxmgt)."""
    out: dict[str, Path] = {}
    for repo in cfg.repos:
        if (cfg.repo_path(repo) / ".git").exists():
            out[repo] = cfg.repo_path(repo)
    for top in cfg.plain_roots:
        root = cfg.home / top
        if (root / ".git").exists():
            out[top] = root
        try:
            children = sorted(p for p in root.iterdir() if p.is_dir())
        except OSError:
            continue
        for child in children:
            if (child / ".git").exists():
                out[f"{top}/{child.name}"] = child
    return out


def repo_refs(repo: Path) -> dict[str, str] | None:
    """ref -> object of the refs a bundle carries (not the stash, filter-branch backups or remote-tracking refs);
    None when Git fails."""
    done = git(repo, "for-each-ref", "--format=%(objectname) %(refname)", timeout=120)
    if done.returncode != 0:
        return None
    refs = {}
    for line in done.stdout.splitlines():
        obj, _, ref = line.partition(" ")
        if ref and not ref.startswith(SKIP_REFS):
            refs[ref] = obj
    return refs


def repo_head(repo: Path) -> str | None:
    """What this folder has checked out: its branch ("refs/heads/..."), or the commit sha of a detached HEAD; None
    when Git cannot tell (an unborn branch)."""
    branch = git(repo, "symbolic-ref", "-q", "HEAD", timeout=60).stdout.strip()
    if branch:
        return branch
    done = git(repo, "rev-parse", "-q", "--verify", "HEAD^{commit}", timeout=60)
    return (done.stdout.strip() or None) if done.returncode == 0 else None


def refs_signature(refs: dict[str, str]) -> str:
    return hashlib.sha256("\n".join(f"{o} {r}" for r, o in sorted(refs.items())).encode()).hexdigest()


def common_dir(repo: Path) -> str:
    """The Git folder a repo shares with its worktrees (Trend and Trend_v1 have one): bundles are kept per this."""
    done = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir", timeout=60)
    text = done.stdout.strip() if done.returncode == 0 else ""
    return os.path.normcase(os.path.abspath(text or str(repo)))


def _present(repo: Path, objs: list[str]) -> list[str]:
    """The objects of `objs` this repo still has."""
    if not objs:
        return []
    done = git(repo, "cat-file", "--batch-check", input="\n".join(objs) + "\n", timeout=120)
    return [line.split()[0] for line in done.stdout.splitlines() if line and not line.endswith(" missing")]


def _has_new(repo: Path, refs: dict[str, str], old: list[str]) -> bool:
    """The refs reach an object the old tips do not."""
    args = "\n".join(sorted(set(refs.values())) + (["--not"] + old if old else [])) + "\n"
    done = git(repo, "rev-list", "--objects", "--stdin", input=args, timeout=600)
    if done.returncode != 0:
        raise RuntimeError(done.stderr.strip()[:300] or "git rev-list failed")
    return bool(done.stdout.strip())


def make_bundle(repo: Path, dst: Path, refs: list[str], not_tips: list[str] | None = None) -> None:
    """A bundle of `refs` (all of their history, or with `not_tips` only what those lack)."""
    args = "\n".join(refs + (["--not"] + not_tips if not_tips else [])) + "\n"
    done = git(repo, "bundle", "create", str(dst), "--stdin", input=args, timeout=3600)
    if done.returncode != 0 or not dst.is_file():
        raise RuntimeError(done.stderr.strip()[:300] or "git bundle failed")


def _chain_ok(entry, vault: Vault) -> bool:
    return (isinstance(entry, dict) and isinstance(entry.get("chain"), list) and entry["chain"]
            and isinstance(entry.get("tips"), dict) and all(vault.has(b[0]) for b in entry["chain"]))


def restore_git(vault: Vault, entry: dict, to_dir: Path) -> None:
    """Rebuild a repo from its chain of bundles: a new repo at to_dir, each bundle fetched in order, every ref set to
    the snapshot's tips, and what the folder had checked out: its branch, or its detached commit (`checkout --detach`;
    the first branch when the bundles lack that commit, as in a snapshot made before detached commits were bundled).
    No ref of the vault's own is left in the restored repo."""
    to_dir = Path(to_dir)
    if not isinstance(entry, dict) or not entry.get("chain"):
        raise VaultError("this snapshot holds no bundle chain for that repo (made by an older tool?)")
    if to_dir.exists() and any(to_dir.iterdir()):
        raise VaultError(f"{to_dir} is not empty")
    to_dir.mkdir(parents=True, exist_ok=True)
    git(to_dir, "init", "-q", check=True)
    work = to_dir / ".git" / "vault-restore"
    work.mkdir()
    try:
        for i, (sha, _size) in enumerate(entry["chain"]):
            bundle = work / f"{i}.bundle"
            vault.save_object(sha, bundle)
            specs = [f"+refs/*:refs/vault-restore/{i}/*"]
            heads = git(to_dir, "bundle", "list-heads", str(bundle), check=True).stdout.split()
            if "HEAD" in heads:  # a bundle whose only new commit is a detached HEAD names it HEAD
                specs.append(f"+HEAD:refs/vault-restore/{i}/HEAD")
            git(to_dir, "fetch", "-q", str(bundle), *specs, check=True)
            for j, commit in enumerate(entry.get("detached") or []):  # bundled as objects: kept reachable meanwhile
                if git(to_dir, "cat-file", "-e", f"{commit}^{{commit}}").returncode == 0:
                    git(to_dir, "update-ref", f"refs/vault-restore/detached/{j}", commit, check=True)
        for ref, obj in sorted(entry["tips"].items()):
            git(to_dir, "update-ref", ref, obj, check=True)
        for ref in git(to_dir, "for-each-ref", "--format=%(refname)", "refs/vault-restore").stdout.split():
            git(to_dir, "update-ref", "-d", ref, check=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    head = entry.get("head")
    if (isinstance(head, str) and not head.startswith("refs/")
            and git(to_dir, "cat-file", "-e", f"{head}^{{commit}}").returncode == 0):
        # a detached HEAD (recorded as its commit), when the bundles hold that commit
        git(to_dir, "-c", "advice.detachedHead=false", "checkout", "-q", "--detach", head, check=True)
        return
    heads = sorted(r for r in entry["tips"] if r.startswith("refs/heads/"))
    head = head if head in entry["tips"] else (heads[0] if heads else None)
    if head:
        git(to_dir, "symbolic-ref", "HEAD", head, check=True)
        git(to_dir, "reset", "--hard", "-q", check=True)


# ----------------------------------------------------------------- one run
def backup(cfg: Settings, vault: Vault, now: float | None = None, budget_s: float | None = None,
           clock: Callable[[], float] = time.monotonic, rehash: bool = False) -> BackupResult:
    """One backup run into `vault` (see the module's text). Never raises for a drive error: the run stops, nothing
    of it becomes visible but the packs it sealed, and the result says why. `rehash`: ignore the hash cache and read
    every file (a rewrite that kept both size and mtime_ns is otherwise missed)."""
    now = time.time() if now is None else now
    deadline = clock() + budget_s if budget_s is not None else None
    res = BackupResult()
    try:
        vault.lock(cfg.machine, now)
    except (OSError, VaultError) as err:
        res.error = str(err)
        try:
            update_record(cfg, last_run=now, last_error=res.error)
        except OSError:
            pass
        return res
    cache = _load_cache(cfg)
    try:
        vault.clean_tmp()
        vault.load_index()  # a damaged pack is quarantined here: its objects are stored again below
        found = vault.latest_readable(cfg.machine)  # a damaged newest snapshot: the one before it
        prev = found[1] if found else {"files": {}, "git": {}}
        if rehash:
            cache["files"] = {}
        files = _backup_files(cfg, vault, now, deadline, clock, cache, prev, res)
        gits = _backup_git(cfg, vault, now, deadline, clock, cache, prev, res) if files is not None else None
        vault.seal()
        if files is not None and gits is not None:
            if files != prev["files"] or gits != prev["git"]:  # written last, after every object it names
                doc = {"format": VAULT_FORMAT, "machine": cfg.machine, "vault": vault.id,
                       "written": datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"),
                       "files": files, "git": gits}
                res.snapshot = vault.write_snapshot(cfg.machine, doc, now)
            res.complete, res.files = True, len(files)
        vault.save_index()
    except (OSError, VaultError, RuntimeError) as err:
        vault.abort()
        res.error = f"{type(err).__name__}: {err}"
    except BaseException:
        vault.abort()
        vault.unlock()
        _save_cache(cfg, cache)
        raise
    if res.complete and not res.error:
        try:
            _maybe_verify(cfg, vault, now, res, deadline, clock)
        except (OSError, VaultError) as err:
            res.verify = f"sample check could not run ({err})"
            try:
                update_record(cfg, last_verify_error=str(err) or type(err).__name__)
            except OSError:
                pass
    res.problems = list(vault.problems)
    _save_cache(cfg, cache)
    try:
        vault.log(f"{cfg.machine}: {res.line()}", now)
    except OSError:
        pass
    vault.unlock()
    changes: dict = {"id": vault.id, "last_run": now, "last_error": res.error,
                     "set_up": read_record(cfg).get("set_up") or now}
    if res.complete:
        changes.update(last_backup=now, last_files=res.files, last_new_objects=res.new_objects,
                       last_new_bytes=res.new_bytes)
    try:
        update_record(cfg, **changes)
    except OSError:
        pass
    return res


def secret_values(cfg: Settings) -> list[bytes]:
    """The values in this PC's secret files (VAULT_SECRET_SOURCES, e.g. JPMQS.txt's labelled blocks), for the content
    check of VAULT_ALSO files: kept in memory only, never logged, printed or stored. A missing or unreadable file
    gives nothing (that part of the check is skipped). Values: what follows `=` or `:` on a line, or a bare line;
    12+ characters, no spaces, not a URL."""
    out: set[bytes] = set()
    for rel in VAULT_SECRET_SOURCES:
        try:
            text = (cfg.home / rel).read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "://" in line:
                continue
            cut = min((i for i in (line.find("="), line.find(":")) if i >= 0), default=-1)
            value = line[cut + 1:].strip().strip("\"'").strip() if cut >= 0 else line
            if len(value) >= 12 and not any(ch.isspace() for ch in value):
                out.add(value.encode("utf-8"))
    return sorted(out)


def possible_secret(data: bytes, values: list[bytes]) -> bool:
    """`data` holds one of `values`, an unredacted key-like parameter, or a bearer token."""
    if any(v in data for v in values):
        return True
    return any(not REDACTION.search(m.group(1)) for rx in (KEY_LIKE, BEARER) for m in rx.finditer(data))


def _scan_file(path: Path, values: list[bytes]) -> tuple[bool, str]:
    """(possible secret, sha256) of a file, streamed; the sha lets put_file check it stores exactly what was read."""
    h, tail, hit = hashlib.sha256(), b"", False
    overlap = max([SCAN_OVERLAP] + [len(v) for v in values])
    try:
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(CHUNK), b""):
                h.update(chunk)
                window = tail + chunk
                hit = hit or possible_secret(window, values)
                tail = window[-overlap:]
    except OSError as err:
        raise SourceChanged(f"cannot read ({err.strerror or err})") from err
    return hit, h.hexdigest()


class _Refused(Exception):
    """A VAULT_ALSO file that may hold a secret."""


def _backup_files(cfg: Settings, vault: Vault, now: float, deadline: float | None, clock: Callable[[], float],
                  cache: dict, prev: dict, res: BackupResult) -> dict[str, list] | None:
    """path -> [sha256, size, mtime_ns] for the whole data set, with every content stored; None when the budget ran
    out first. A file being written, or unreadable, keeps the last snapshot's entry (or is left out). An SQLite
    database is stored as a consistent copy (its entry's size is the copy's)."""
    known: dict = cache["files"]
    out: dict[str, list] = {}
    loaded: list[list[bytes]] = []

    def values() -> list[bytes]:  # read once, and only when a VAULT_ALSO file is read
        if not loaded:
            loaded.append(secret_values(cfg))
        return loaded[0]

    since_save, saved_at = 0, clock()
    for rel, path in sorted(data_files(cfg, strict=True, also=VAULT_ALSO).items()):
        if deadline is not None and clock() > deadline:
            return None
        since_save += 1
        if since_save >= CACHE_SAVE_FILES or clock() - saved_at > CACHE_SAVE_S:
            _save_cache(cfg, cache)
            since_save, saved_at = 0, clock()

        def keep_previous() -> None:
            if rel in prev["files"] and vault.has(prev["files"][rel][0]):
                out[rel] = prev["files"][rel]

        try:
            st = path.stat()
        except OSError as err:
            res.unreadable.append(f"{rel} ({err.strerror or err})")
            keep_previous()
            continue
        if now - st.st_mtime < STABLE_S:
            res.unstable += 1
            keep_previous()
            continue
        c = known.get(rel)
        sha = size = None
        if isinstance(c, list) and len(c) in (3, 5) and c[0] == st.st_size and c[1] == st.st_mtime_ns:
            if len(c) == 3:
                sha, size = c[2], st.st_size
            elif c[3] == sqlite_side(path):  # an SQLite database: unchanged only if its WAL is too
                sha, size = c[2], c[4]
        guard = only_by_also(rel)  # kept only through VAULT_ALSO: its content is checked before it is stored
        if sha is None or not vault.has(sha):
            try:  # only the PC's side is caught here: an error writing to the drive stops the run
                if is_sqlite(path) and not guard:
                    side = sqlite_side(path)
                    copy = vault.tmp_dir / f"{uuid.uuid4().hex}.sqlite"
                    sqlite_copy(path, copy)
                    sha, size, new = vault.adopt(copy)
                    res.hashed += 1
                    if new:
                        res.new_objects += 1
                        res.new_bytes += size
                    known[rel] = [st.st_size, st.st_mtime_ns, sha, side, size]
                elif st.st_size < vault.pack_max_object:
                    data = _read_bytes(path)
                    sha, size = hashlib.sha256(data).hexdigest(), len(data)
                    res.hashed += 1
                    if guard and possible_secret(data, values()):
                        raise _Refused
                    after = _stat(path)
                    if (after.st_size, after.st_mtime_ns) != (st.st_size, st.st_mtime_ns):
                        raise SourceChanged("changed while being read")
                    if vault.put_bytes(sha, data):
                        res.new_objects += 1
                        res.new_bytes += len(data)
                    known[rel] = [st.st_size, st.st_mtime_ns, sha]
                else:
                    if guard:
                        hit, sha = _scan_file(path, values())
                        res.hashed += 1
                        if hit:
                            raise _Refused
                    elif sha is None:
                        sha = _hash_path(path)
                        res.hashed += 1
                    size = st.st_size
                    if vault.put_file(sha, path):
                        res.new_objects += 1
                        res.new_bytes += st.st_size
                    known[rel] = [st.st_size, st.st_mtime_ns, sha]
            except _Refused:
                known.pop(rel, None)  # checked again next run
                res.refused.append(rel)
                keep_previous()
                continue
            except SourceChanged as err:
                known.pop(rel, None)  # a stale cached sha must not be tried again next run
                res.unstable += 1
                res.unreadable.append(f"{rel} ({err})")
                keep_previous()
                continue
        out[rel] = [sha, size, st.st_mtime_ns]
    for rel in [r for r in known if r not in out and not (cfg.home / r).exists()]:
        del known[rel]  # gone from the PC: no longer cached
    return out


def _backup_git(cfg: Settings, vault: Vault, now: float, deadline: float | None, clock: Callable[[], float],
                cache: dict, prev: dict, res: BackupResult) -> dict[str, dict] | None:
    """repo -> {"chain": [[bundle sha256, size], ...], "tips": {ref: object}, "detached": [commit, ...], "sig",
    "head", "full_at"}. A new bundle is made only when the refs (or a detached HEAD) changed: a full one when there is
    no chain yet, it would pass VAULT_CHAIN_MAX links, or the last full one is VAULT_FULL_DAYS old; otherwise an
    increment holding only what the previous tips lack. A repo and its worktrees (one Git folder) share one chain;
    each keeps its own checked-out branch or detached commit ("head"). The commits detached HEADs are on go into the
    bundles too (as objects, not as refs), so a commit no branch reaches is kept. None when the budget ran out first."""
    groups: dict[str, list[tuple[str, Path, str | None]]] = {}
    for name, path in git_repos(cfg).items():
        if deadline is not None and clock() > deadline:
            return None
        groups.setdefault(common_dir(path), []).append((name, path, repo_head(path)))
    out: dict[str, dict] = {}
    for key, members in groups.items():
        if deadline is not None and clock() > deadline:
            return None
        entry = _bundle_group(key, members, vault, now, cache, prev, res)
        if entry is not None:
            for name, _path, head in members:
                out[name] = {**entry, "head": head}
    return out


def _bundle_group(key: str, members: list[tuple[str, Path, str | None]], vault: Vault, now: float, cache: dict,
                  prev: dict, res: BackupResult) -> dict | None:
    """One Git folder's chain entry (without "head"), a bundle added when its refs or detached commits changed."""
    name, path, _head = members[0]
    old = next((prev["git"].get(n) for n, _p, _h in members if _chain_ok(prev["git"].get(n), vault)), None)
    if not _chain_ok(old, vault):
        old = cache["bundles"].get(key)
    if not _chain_ok(old, vault):
        old = None
    refs = repo_refs(path)
    if not refs:
        return old
    detached = sorted({h for _n, _p, h in members if h and not h.startswith("refs/")})
    sig = refs_signature({**refs, **{f"detached/{d}": d for d in detached}})  # unchanged when nothing is detached
    if old is not None and old.get("sig") == sig:
        return old
    full = (old is None or len(old["chain"]) >= VAULT_CHAIN_MAX
            or now - float(old.get("full_at") or 0) > VAULT_FULL_DAYS * 86400)
    try:
        if full:
            chain, full_at = [], now
            not_tips = None
        else:
            chain, full_at = list(old["chain"]), float(old["full_at"])
            not_tips = _present(path, sorted(set(old["tips"].values()) | set(old.get("detached") or [])))
        wanted = {**refs, **{f"detached/{d}": d for d in detached}}
        if full or _has_new(path, wanted, not_tips or []):
            bundle = vault.tmp_dir / f"{uuid.uuid4().hex}.bundle"
            # a bundle needs a named ref: when only a detached commit is new, it is named HEAD, from the worktree
            # that has it checked out (the other detached commits go in as plain objects)
            seen = set(old.get("detached") or []) if old else set()
            at, names = path, sorted(refs) + detached
            for _n, p, h in sorted(members, key=lambda m: (m[2] in seen, m[0])):
                if h in detached:
                    at, names = p, ["HEAD"] + names
                    break
            make_bundle(at, bundle, names, not_tips)
            sha, size, new = vault.adopt(bundle)
            if new:
                res.new_objects += 1
                res.new_bytes += size
            res.bundles += 1
            chain.append([sha, size])
    except RuntimeError as err:
        res.unreadable.append(f"git {name} ({err})")
        return old
    entry = {"chain": chain, "tips": refs, "detached": detached, "sig": sig, "full_at": full_at}
    cache["bundles"][key] = entry
    return entry


def _maybe_verify(cfg: Settings, vault: Vault, now: float, res: BackupResult, deadline: float | None,
                  clock: Callable[[], float]) -> None:
    """Once a week a completed run re-reads a small sample of the vault (within what is left of its budget; a
    damaged pack or object it finds is quarantined, so the next run stores it again)."""
    last = float(read_record(cfg).get("last_verify") or 0)
    if now - last < VAULT_VERIFY_DAYS * 86400 or (deadline is not None and clock() > deadline):
        return
    rep = vault.verify(sample_pct=VAULT_VERIFY_SAMPLE, deadline=deadline, clock=clock, since=last or None)
    if rep.stopped and rep.ok:
        res.verify = "sample check left for the next run (budget)"
        return
    res.verify = (f"sample check: {rep.objects} objects ok" if rep.ok
                  else f"sample check FAILED: {'; '.join(rep.errors[:3])}")
    skipped = _skipped(rep)  # left as is for a drive error: shown, and read again by the next check
    if skipped:
        res.verify += f"; skipped {skipped}"
    update_record(cfg, last_verify=now, last_verify_ok=rep.ok, last_verify_errors=rep.errors[:20],
                  last_verify_skipped=skipped, last_verify_error=None)


def _skipped(rep) -> str | None:
    """"N item(s): <first reasons>" for what a check could not read, or None."""
    if not rep.unread:
        return None
    return f"{len(rep.unread)} item(s): {'; '.join(rep.unread[:3])}"


# ----------------------------------------------------------------- the sync's automatic start
DETACHED_FLAGS = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
BREAKAWAY = 0x01000000  # CREATE_BREAKAWAY_FROM_JOB: outlive the scheduled task's job
BELOW_NORMAL = 0x00004000  # BELOW_NORMAL_PRIORITY_CLASS


def _spawn(cmd: list[str], cwd: str) -> None:
    """Start the backup on its own: detached, below normal priority, out of the scheduled task's job when Windows
    allows it (else inside it)."""
    flags = DETACHED_FLAGS | BELOW_NORMAL if sys.platform == "win32" else 0
    kw = dict(cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    if sys.platform == "win32":
        try:
            subprocess.Popen(cmd, creationflags=flags | BREAKAWAY, **kw)
            return
        except OSError:
            pass  # the job does not allow breaking away
    subprocess.Popen(cmd, creationflags=flags, **kw)


def backup_command() -> list[str]:
    """The command that runs an automatic `vault backup` with this copy of the tool, whatever started it (the code
    is found through its own folder, never through the working folder)."""
    package_parent = str(Path(__file__).resolve().parent.parent)
    code = ("import sys; sys.path.insert(0, sys.argv[1]); del sys.argv[1]; "
            "from machine_sync.__main__ import main; sys.exit(main())")
    return [sys.executable, "-I", "-c", code, package_parent, "vault", "backup",
            "--budget-min", str(VAULT_BUDGET_MIN), "--quiet", "--background"]


def maybe_start(cfg: Settings, now: float | None = None,
                spawn: Callable[[list[str], str], None] | None = None) -> str | None:
    """At the end of a sync run, from this PC's record alone (no drive is touched in the sync run): when this PC
    uses a vault, its last complete backup is older than VAULT_EVERY_H and none was started in the last
    VAULT_RETRY_MIN, start `vault backup` as a separate process. That process looks for the drive and the lock and
    simply ends when there is none or it is in use. Its working folder is MachineSync, never the tool's folder (the
    self-update renames that). Returns a line for the log, or None. Never raises."""
    try:
        now = time.time() if now is None else now
        rec, _problem = record_state(cfg)  # an unreadable record shows in the status line
        if not rec:
            return None
        if now - float(rec.get("last_backup") or 0) < VAULT_EVERY_H * 3600:
            return None
        if now - float(rec.get("last_started") or 0) < VAULT_RETRY_MIN * 60:
            return None
        update_record(cfg, last_started=now)
        (spawn or _spawn)(backup_command(), str(cfg.sync_dir))
        return "vault: started a backup (it runs if the vault's drive is attached)"
    except Exception as err:  # noqa: BLE001 - the sync run must never fail or wait because of the vault
        return f"vault: could not start a backup ({type(err).__name__}: {err})"


def _background_mode() -> None:
    """Lower this process's CPU and disk priority (Windows background mode), best effort."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        k32.SetPriorityClass(ctypes.c_void_p(k32.GetCurrentProcess()), 0x00100000)  # PROCESS_MODE_BACKGROUND_BEGIN
    except Exception:  # noqa: BLE001 - only a nicety
        pass


def status_line(cfg: Settings, now: float) -> str | None:
    """One line for the sync status: the last backup, and a warning when none completed for VAULT_WARN_DAYS. None
    on a PC with no vault."""
    rec, problem = record_state(cfg)
    if problem:
        return f"Vault: WARNING: {problem}: automatic backups are off until a `vault backup` rewrites it"
    if not rec:
        return None
    last = float(rec.get("last_backup") or 0)
    if not last:
        line = "Vault: no complete backup yet"
    else:
        line = (f"Vault: last backup {datetime.fromtimestamp(last):%d %b %H:%M} ({int(rec.get('last_files') or 0):,} "
                f"files, {int(rec.get('last_new_objects') or 0):,} new objects, "
                f"{human(float(rec.get('last_new_bytes') or 0))} new)")
    if now - (last or float(rec.get("set_up") or now)) > VAULT_WARN_DAYS * 86400:
        line += f"; WARNING: no backup for over {VAULT_WARN_DAYS} days: attach the vault drive"
    if rec.get("last_error"):
        line += f"; last run: {rec['last_error']}"
    if rec.get("last_verify_ok") is False:
        line += "; the last sample check FAILED (run: vault verify)"
    if rec.get("last_verify_error"):
        line += f"; sample check could not run: {rec['last_verify_error']}"
    elif rec.get("last_verify_skipped"):
        line += f"; sample check skipped {rec['last_verify_skipped']}"
    return line


# ----------------------------------------------------------------- the `vault` commands
def add_parser(sub) -> None:
    v = sub.add_parser("vault", help="the offline backup on a removable drive")
    v.add_argument("--vault", help="the vault's drive or its MachineSyncVault folder (default: look on every drive)")
    vs = v.add_subparsers(dest="vcmd", required=True)
    i = vs.add_parser("init", help="make a vault on a drive")
    i.add_argument("drive")
    vs.add_parser("status")
    b = vs.add_parser("backup")
    b.add_argument("--budget-min", type=float, default=None)
    b.add_argument("--quiet", action="store_true")
    b.add_argument("--background", action="store_true", help="low CPU and disk priority (the automatic start)")
    b.add_argument("--rehash", action="store_true", help="read every file again, ignoring the hash cache")
    ver = vs.add_parser("verify")
    ver.add_argument("--sample", type=float, default=None, help="check only this percentage of the objects")
    ver.add_argument("--repair", action="store_true", help="set damaged packs and objects aside (as .bad) so the "
                                                           "next backup stores their content again")
    ls = vs.add_parser("list")
    ls.add_argument("snapshot", nargs="?")
    ls.add_argument("--prefix", default="")
    r = vs.add_parser("restore")
    r.add_argument("prefix")
    r.add_argument("--to", required=True)
    r.add_argument("--snapshot")
    r.add_argument("--overwrite", action="store_true",
                   help="replace files there with other content (their current content is stored in the vault first)")
    g = vs.add_parser("restore-git", help="rebuild a Git repo from its bundles")
    g.add_argument("repo")
    g.add_argument("--to", required=True)
    g.add_argument("--snapshot")
    m = vs.add_parser("check-manifest")
    m.add_argument("manifest")
    m.add_argument("--prefix", default="")
    m.add_argument("--snapshot")
    m.add_argument("--content-only", action="store_true",
                   help="each sha256 need only be somewhere in the vault, whatever the path or snapshot")


def _open(cfg: Settings, where: str | None, roots: list[Path] | None) -> Vault:
    if where:
        found = vault_dir(where)
        if found is None:
            raise VaultError(f"no vault at {where}")
        return Vault(found)
    vault = find_vault(roots, prefer_id=read_record(cfg).get("id"))
    if vault is None:
        raise VaultError("no vault drive attached")
    return vault


def vault_main(a, cfg: Settings, say: Callable[[str], None], roots: list[Path] | None = None) -> int:
    """Run one `vault` command (argparse namespace `a`); the exit code."""
    try:
        if a.vcmd == "init":
            vault = init_vault(a.drive)
            _write_json(cfg.sync_dir / RECORD, {"id": vault.id, "set_up": time.time()})  # a new vault: a new record
            say(f"made the vault {vault.path} (id {vault.id})")
            return 0
        if a.vcmd == "status":
            return _status(cfg, a, say, roots)
        if a.vcmd == "backup" and a.background:
            _background_mode()
        try:
            vault = _open(cfg, a.vault, roots)
        except VaultError as err:
            if a.vcmd == "backup":
                update_record(cfg, last_run=time.time(), last_error=str(err))
            raise
        if a.vcmd == "backup":
            budget = a.budget_min * 60 if a.budget_min else None
            res = backup(cfg, vault, budget_s=budget, rehash=a.rehash)
            if not a.quiet or res.error:
                say(res.line())
            return 0 if not res.error else 1
        if a.vcmd == "verify":
            if a.repair:
                with vault.holding_lock(cfg.machine):
                    rep = vault.verify(sample_pct=a.sample)
            else:
                rep = vault.verify(sample_pct=a.sample)
            say(f"checked {rep.packs} packs, {rep.objects:,} objects ({human(rep.bytes)}), {rep.snapshots} snapshots: "
                + ("all good" if rep.ok else f"{len(rep.errors)} problems"))
            for e in rep.errors[:50]:
                say(f"  {e}")
            for q in rep.quarantined:
                say(f"  set aside: {q} (the next backup stores its content again)")
            for u in rep.unread[:50]:
                say(f"  could not read (a drive error, left as is): {u}")
            if a.sample is None or not rep.ok:
                update_record(cfg, last_verify=time.time(), last_verify_ok=rep.ok, last_verify_errors=rep.errors[:20],
                              last_verify_skipped=_skipped(rep), last_verify_error=None)
            return 0 if rep.ok and not rep.unread else 1
        if a.vcmd == "list":
            snap = vault.find_snapshot(a.snapshot, cfg.machine)
            doc = vault.read_snapshot(snap)
            prefix = a.prefix.replace("\\", "/").strip("/")
            say(f"{snap.parent.name}/{snap.name}")
            for rel, (sha, size, _mt) in sorted(doc["files"].items()):
                if not prefix or rel == prefix or rel.startswith(prefix + "/"):
                    say(f"  {sha[:12]} {size:>12,} {rel}")
            for name, entry in sorted(doc["git"].items()):
                if isinstance(entry, dict):
                    size = sum(b[1] for b in entry.get("chain") or [])
                    say(f"  {'git':<12} {size:>12,} {name} ({len(entry.get('chain') or [])} bundles)")
            return 0
        if a.vcmd == "restore":
            doc = vault.read_snapshot(vault.find_snapshot(a.snapshot, cfg.machine))
            rep = vault.restore(doc, a.prefix, Path(a.to), overwrite=a.overwrite, machine=cfg.machine)
            say(f"restored {len(rep.written)} files to {a.to} ({len(rep.saved)} replaced, their old content stored "
                f"in the vault first); {len(rep.same)} already there; {len(rep.kept)} there with other content, kept "
                f"(--overwrite replaces them); {len(rep.refused)} refused")
            for line in rep.refused[:50]:
                say(f"  refused: {line}")
            return 0 if rep.ok else 1
        if a.vcmd == "restore-git":
            doc = vault.read_snapshot(vault.find_snapshot(a.snapshot, cfg.machine))
            entry = doc["git"].get(a.repo.replace("\\", "/"))
            if entry is None:
                raise VaultError(f"no repo {a.repo!r} in that snapshot (it has: {', '.join(sorted(doc['git']))})")
            try:
                restore_git(vault, entry, Path(a.to))
            except RuntimeError as err:
                raise VaultError(f"restore-git failed: {err}") from err
            say(f"rebuilt {a.repo} at {a.to} from {len(entry['chain'])} bundles ({len(entry['tips'])} refs)")
            return 0
        if a.vcmd == "check-manifest":
            if a.content_only:
                rep = check_manifest({"files": {}}, Path(a.manifest), a.prefix, vault=vault)
            else:
                doc = vault.read_snapshot(vault.find_snapshot(a.snapshot, cfg.machine))
                rep = check_manifest(doc, Path(a.manifest), a.prefix)
            say(f"{len(rep.match)} match, {len(rep.missing)} missing, {len(rep.mismatch)} different")
            for rel in rep.missing[:50]:
                say(f"  missing: {rel}")
            for rel in rep.mismatch[:50]:
                say(f"  different: {rel}")
            return 0 if rep.ok else 1
    except VaultError as err:
        if not (a.vcmd == "backup" and getattr(a, "quiet", False)):
            say(f"vault: {err}")
        return 1
    except OSError as err:  # the drive (in use, an I/O error, pulled): nothing was set aside or renamed
        say(f"vault: a drive error stopped the command ({err})")
        return 1
    raise ValueError(a.vcmd)


def _status(cfg: Settings, a, say: Callable[[str], None], roots: list[Path] | None) -> int:
    if line := status_line(cfg, time.time()):
        say(line)
    try:
        vault = _open(cfg, a.vault, roots)
    except VaultError as err:
        say(f"vault: {err}")
        return 1
    u = vault.usage()
    say(f"vault {vault.path} (id {vault.id}), {human(u['free'])} free")
    say(f"  {u['packs']} packs ({human(u['pack_bytes'])}, {u['packed_objects']:,} objects); "
        f"{u['large_objects']:,} large objects ({human(u['large_bytes'])})")
    for machine, (n, last) in sorted(u["snapshots"].items()):
        say(f"  {machine}: {n} snapshots, latest {last}")
    if u["bad"]:
        say(f"  set aside as damaged: {', '.join(u['bad'][:10])}")
    rec = read_record(cfg)
    if rec.get("last_verify"):
        say(f"  last verify {datetime.fromtimestamp(float(rec['last_verify'])):%d %b %H:%M}: "
            + ("ok" if rec.get("last_verify_ok") else "FAILED"))
    return 0
