"""A vault backup run, the sync's automatic start of one, and the `vault` commands (design:
docs/superpowers/specs/2026-12-13-vault-design.md).

A run lists the data set with the sync's own rules (data_files: secrets such as JPMQS.txt and .env never reach the
drive), hashes each file with a PC-side cache keyed by (path, size, mtime_ns) so only new or changed files are read,
stores each content the vault lacks, bundles every Git repo whose refs changed, and writes a snapshot last, only when
the whole data set was gone through and something differs from the last snapshot. A run stopped by its time budget
keeps the packs it sealed, so the next run continues where it stopped."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .data_files import data_files
from .gitops import git
from .settings import (STABLE_S, VAULT_BUDGET_MIN, VAULT_EVERY_H, VAULT_RETRY_MIN, VAULT_VERIFY_DAYS,
                       VAULT_VERIFY_SAMPLE, VAULT_WARN_DAYS, Settings)
from .vault import (CHUNK, SourceChanged, Vault, VaultError, check_manifest, find_vault, human, init_vault,
                    vault_dir)

HASH_CACHE = "vault_hashes.json"  # MachineSync\vault_hashes.json: path -> [size, mtime_ns, sha256]; bundles
RECORD = "vault.json"  # MachineSync\vault.json: the vault this PC last used, its last backup and verify
CACHE_SAVE_FILES, CACHE_SAVE_S = 5000, 300  # a long first run saves the hash cache this often


@dataclass
class BackupResult:
    files: int = 0  # data files in the snapshot
    hashed: int = 0  # files read because the hash cache did not know them
    new_objects: int = 0
    new_bytes: int = 0
    bundles: int = 0  # Git bundles made this run
    unstable: int = 0  # changed in the last STABLE_S: the last snapshot's version kept
    unreadable: list[str] = field(default_factory=list)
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
    tmp.write_text(json.dumps(doc, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


def read_record(cfg: Settings) -> dict:
    return _read_json(cfg.sync_dir / RECORD)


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


def refs_signature(repo: Path) -> str | None:
    """sha256 of `git show-ref --head` (every ref and what it points at); None when the repo has no refs or Git
    fails."""
    done = git(repo, "show-ref", "--head", timeout=120)
    if done.returncode != 0 or not done.stdout.strip():
        return None
    return hashlib.sha256(done.stdout.encode()).hexdigest()


def make_bundle(repo: Path, dst: Path) -> None:
    done = git(repo, "bundle", "create", str(dst), "--all", timeout=3600)
    if done.returncode != 0 or not dst.is_file():
        raise RuntimeError(done.stderr.strip()[:300] or "git bundle failed")


# ----------------------------------------------------------------- one run
def backup(cfg: Settings, vault: Vault, now: float | None = None, budget_s: float | None = None,
           clock: Callable[[], float] = time.monotonic) -> BackupResult:
    """One backup run into `vault` (see the module's text). Never raises for a drive error: the run stops, nothing
    of it becomes visible but the packs it sealed, and the result says why."""
    now = time.time() if now is None else now
    deadline = clock() + budget_s if budget_s is not None else None
    res = BackupResult()
    try:
        vault.lock(cfg.machine, now)
    except VaultError as err:
        res.error = str(err)
        return res
    cache = _load_cache(cfg)
    try:
        vault.clean_tmp()
        vault.load_index()
        prev = vault.latest(cfg.machine) or {"files": {}, "git": {}}
        files = _backup_files(cfg, vault, now, deadline, clock, cache, prev, res)
        gits = _backup_git(cfg, vault, deadline, clock, cache, prev, res) if files is not None else None
        vault.seal()
        if files is not None and gits is not None:
            if files != prev["files"] or gits != prev["git"]:  # written last, after every object it names
                doc = {"format": 1, "machine": cfg.machine, "vault": vault.id,
                       "written": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
                       "files": files, "git": gits}
                res.snapshot = vault.write_snapshot(cfg.machine, doc, now)
            res.complete, res.files = True, len(files)
        vault.save_index()
    except (OSError, VaultError) as err:
        vault.abort()
        res.error = f"{type(err).__name__}: {err}"
    except BaseException:
        vault.abort()
        vault.unlock()
        _save_cache(cfg, cache)
        raise
    if res.complete and not res.error:
        try:
            _maybe_verify(cfg, vault, now, res)
        except (OSError, VaultError) as err:
            res.verify = f"sample check could not run ({err})"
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


def _backup_files(cfg: Settings, vault: Vault, now: float, deadline: float | None, clock: Callable[[], float],
                  cache: dict, prev: dict, res: BackupResult) -> dict[str, list] | None:
    """path -> [sha256, size, mtime_ns] for the whole data set, with every content stored; None when the budget ran
    out first. A file being written, or unreadable, keeps the last snapshot's entry (or is left out)."""
    known: dict = cache["files"]
    out: dict[str, list] = {}
    since_save, saved_at = 0, clock()
    for rel, path in sorted(data_files(cfg).items()):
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
        sha = c[2] if isinstance(c, list) and len(c) == 3 and c[0] == st.st_size and c[1] == st.st_mtime_ns else None
        if sha is None or not vault.has(sha):
            try:  # only the PC's side is caught here: an error writing to the drive stops the run
                if st.st_size < vault.pack_max_object:
                    data = _read_bytes(path)
                    sha = hashlib.sha256(data).hexdigest()
                    res.hashed += 1
                    after = _stat(path)
                    if (after.st_size, after.st_mtime_ns) != (st.st_size, st.st_mtime_ns):
                        raise SourceChanged("changed while being read")
                    if vault.put_bytes(sha, data):
                        res.new_objects += 1
                        res.new_bytes += len(data)
                else:
                    if sha is None:
                        sha = _hash_path(path)
                        res.hashed += 1
                    if vault.put_file(sha, path):
                        res.new_objects += 1
                        res.new_bytes += st.st_size
            except SourceChanged as err:
                res.unstable += 1
                res.unreadable.append(f"{rel} ({err})")
                keep_previous()
                continue
            known[rel] = [st.st_size, st.st_mtime_ns, sha]
        out[rel] = [sha, st.st_size, st.st_mtime_ns]
    for rel in [r for r in known if r not in out and not (cfg.home / r).exists()]:
        del known[rel]  # gone from the PC: no longer cached
    return out


def _backup_git(cfg: Settings, vault: Vault, deadline: float | None, clock: Callable[[], float], cache: dict,
                prev: dict, res: BackupResult) -> dict[str, list] | None:
    """repo -> [bundle sha256, size, refs signature]; a bundle is made only when the refs changed since the last
    one (a worktree shares its repo's refs, and so its bundle). None when the budget ran out first."""
    made: dict[str, list] = {}  # refs signature -> entry, this run
    out: dict[str, list] = {}
    for name, path in git_repos(cfg).items():
        if deadline is not None and clock() > deadline:
            return None
        sig = refs_signature(path)
        if sig is None:
            if name in prev["git"]:
                out[name] = prev["git"][name]
            continue
        old = [e for e in (prev["git"].get(name), cache["bundles"].get(name), made.get(sig))
               if isinstance(e, list) and len(e) == 3 and e[2] == sig and vault.has(e[0])]
        if old:
            out[name] = made[sig] = old[0]
            continue
        with tempfile.TemporaryDirectory(prefix="msync-bundle-") as tmp:
            bundle = Path(tmp) / "repo.bundle"
            try:
                make_bundle(path, bundle)
            except (RuntimeError, OSError) as err:
                res.unreadable.append(f"git {name} ({err})")
                if name in prev["git"]:
                    out[name] = prev["git"][name]
                continue
            sha, size = _hash_path(bundle), bundle.stat().st_size
            if vault.put_file(sha, bundle):
                res.new_objects += 1
                res.new_bytes += size
            res.bundles += 1
        out[name] = made[sig] = cache["bundles"][name] = [sha, size, sig]
    return out


def _maybe_verify(cfg: Settings, vault: Vault, now: float, res: BackupResult) -> None:
    """Once a week a completed run re-reads a small sample of the vault."""
    last = float(read_record(cfg).get("last_verify") or 0)
    if now - last < VAULT_VERIFY_DAYS * 86400:
        return
    rep = vault.verify(sample_pct=VAULT_VERIFY_SAMPLE)
    res.verify = (f"sample check: {rep.objects} objects ok" if rep.ok
                  else f"sample check FAILED: {'; '.join(rep.errors[:3])}")
    update_record(cfg, last_verify=now, last_verify_ok=rep.ok, last_verify_errors=rep.errors[:20])


# ----------------------------------------------------------------- the sync's automatic start
def _spawn(cmd: list[str], cwd: str) -> None:
    flags = 0
    if sys.platform == "win32":
        flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                 | getattr(subprocess, "CREATE_NO_WINDOW", 0))
    subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     close_fds=True, creationflags=flags)


def backup_command() -> tuple[list[str], str]:
    """The command (and folder) that runs `vault backup` with this copy of the tool, whatever started it."""
    package_parent = str(Path(__file__).resolve().parent.parent)
    code = ("import sys; sys.path.insert(0, sys.argv[1]); del sys.argv[1]; "
            "from machine_sync.__main__ import main; sys.exit(main())")
    return ([sys.executable, "-I", "-c", code, package_parent, "vault", "backup",
             "--budget-min", str(VAULT_BUDGET_MIN), "--quiet"], package_parent)


def maybe_start(cfg: Settings, now: float | None = None, roots: list[Path] | None = None,
                spawn: Callable[[list[str], str], None] | None = None) -> str | None:
    """At the end of a sync run: start a backup as a separate process when this PC uses a vault (it has a vault
    record), the vault's drive is attached and free, the last complete backup is older than VAULT_EVERY_H and none
    was started in the last VAULT_RETRY_MIN. Returns a line for the log, or None. Never raises."""
    try:
        now = time.time() if now is None else now
        rec = read_record(cfg)
        if not rec:
            return None  # no vault set up on this PC: no drive is looked at
        if now - float(rec.get("last_backup") or 0) < VAULT_EVERY_H * 3600:
            return None
        if now - float(rec.get("last_started") or 0) < VAULT_RETRY_MIN * 60:
            return None
        vault = find_vault(roots, prefer_id=rec.get("id"))
        if vault is None:
            return None
        if vault.lock_holder(now, cfg.machine) is not None:
            return None
        update_record(cfg, last_started=now)
        cmd, cwd = backup_command()
        (spawn or _spawn)(cmd, cwd)
        return f"vault: started a backup to {vault.path}"
    except Exception as err:  # noqa: BLE001 - the sync run must never fail or wait because of the vault
        return f"vault: could not start a backup ({type(err).__name__}: {err})"


def status_line(cfg: Settings, now: float) -> str | None:
    """One line for the sync status: the last backup, and a warning when none completed for VAULT_WARN_DAYS. None
    on a PC with no vault."""
    rec = read_record(cfg)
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
    return line


# ----------------------------------------------------------------- the `vault` commands
def add_parser(sub) -> None:
    v = sub.add_parser("vault", help="the offline backup on a removable drive")
    v.add_argument("--vault", help="the vault folder or its drive (default: look on every drive)")
    vs = v.add_subparsers(dest="vcmd", required=True)
    i = vs.add_parser("init", help="make a vault on a drive")
    i.add_argument("drive")
    vs.add_parser("status")
    b = vs.add_parser("backup")
    b.add_argument("--budget-min", type=float, default=None)
    b.add_argument("--quiet", action="store_true")
    ver = vs.add_parser("verify")
    ver.add_argument("--sample", type=float, default=None, help="check only this percentage of the objects")
    ls = vs.add_parser("list")
    ls.add_argument("snapshot", nargs="?")
    ls.add_argument("--prefix", default="")
    r = vs.add_parser("restore")
    r.add_argument("prefix")
    r.add_argument("--to", required=True)
    r.add_argument("--snapshot")
    r.add_argument("--overwrite", action="store_true", help="replace files there with other content")
    m = vs.add_parser("check-manifest")
    m.add_argument("manifest")
    m.add_argument("--prefix", required=True)
    m.add_argument("--snapshot")


def _open(cfg: Settings, where: str | None, roots: list[Path] | None) -> Vault:
    if where:
        found = vault_dir(Path(where))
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
            drive = a.drive if not a.drive.endswith(":") else a.drive + "\\"
            vault = init_vault(Path(drive))
            update_record(cfg, id=vault.id, set_up=time.time())
            say(f"made the vault {vault.path} (id {vault.id})")
            return 0
        if a.vcmd == "status":
            return _status(cfg, a, say, roots)
        vault = _open(cfg, a.vault, roots)
        if a.vcmd == "backup":
            budget = a.budget_min * 60 if a.budget_min else None
            res = backup(cfg, vault, budget_s=budget)
            if not a.quiet or res.error:
                say(res.line())
            return 0 if not res.error else 1
        if a.vcmd == "verify":
            rep = vault.verify(sample_pct=a.sample)
            say(f"checked {rep.packs} packs, {rep.objects:,} objects ({human(rep.bytes)}), {rep.snapshots} snapshots: "
                + ("all good" if rep.ok else f"{len(rep.errors)} problems"))
            for e in rep.errors[:50]:
                say(f"  {e}")
            if a.sample is None or not rep.ok:
                update_record(cfg, last_verify=time.time(), last_verify_ok=rep.ok, last_verify_errors=rep.errors[:20])
            return 0 if rep.ok else 1
        if a.vcmd == "list":
            snap = vault.find_snapshot(a.snapshot, cfg.machine)
            doc = vault.read_snapshot(snap)
            prefix = a.prefix.replace("\\", "/").strip("/")
            say(f"{snap.parent.name}/{snap.name}")
            for rel, (sha, size, _mt) in sorted(doc["files"].items()):
                if not prefix or rel == prefix or rel.startswith(prefix + "/"):
                    say(f"  {sha[:12]} {size:>12,} {rel}")
            for name, (sha, size, _sig) in sorted(doc["git"].items()):
                say(f"  {sha[:12]} {size:>12,} git {name}")
            return 0
        if a.vcmd == "restore":
            doc = vault.read_snapshot(vault.find_snapshot(a.snapshot, cfg.machine))
            rep = vault.restore(doc, a.prefix, Path(a.to), overwrite=a.overwrite)
            say(f"restored {len(rep.written)} files to {a.to}; {len(rep.same)} already there; "
                f"{len(rep.kept)} there with other content, kept (--overwrite replaces them); "
                f"{len(rep.refused)} refused")
            for line in rep.refused[:50]:
                say(f"  refused: {line}")
            return 0 if rep.ok else 1
        if a.vcmd == "check-manifest":
            doc = vault.read_snapshot(vault.find_snapshot(a.snapshot, cfg.machine))
            rep = check_manifest(doc, Path(a.manifest), a.prefix)
            say(f"{len(rep.match)} match, {len(rep.missing)} missing, {len(rep.mismatch)} different")
            for rel in rep.missing[:50]:
                say(f"  missing: {rel}")
            for rel in rep.mismatch[:50]:
                say(f"  different: {rel}")
            return 0 if rep.ok else 1
    except VaultError as err:
        say(f"vault: {err}")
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
    say(f"vault {vault.path} (id {vault.id})")
    say(f"  {u['packs']} packs ({human(u['pack_bytes'])}, {u['packed_objects']:,} objects); "
        f"{u['large_objects']:,} large objects ({human(u['large_bytes'])})")
    for machine, (n, last) in sorted(u["snapshots"].items()):
        say(f"  {machine}: {n} snapshots, latest {last}")
    rec = read_record(cfg)
    if rec.get("last_verify"):
        say(f"  last verify {datetime.fromtimestamp(float(rec['last_verify'])):%d %b %H:%M}: "
            + ("ok" if rec.get("last_verify_ok") else "FAILED"))
    return 0
