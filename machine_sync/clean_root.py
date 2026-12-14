"""Roots one PC owns (ROOT_RULES; Stephen, 15 Dec 2026, spec 2026-12-15-marcosynegy-desktop-only.md): the writer's
holdings manifest, and `clean-root`, which removes from another PC what the writer already holds.

Holdings: the writer lists every file it holds under the root by the old data rules (the vault's set: the skip rules
plus VAULT_ALSO, ROOT_RULES not applied) with size and hash, in its outbox's _state folder (gzip JSON), so the other
PCs can tell which of their copies the desktop has byte for byte. Secrets are never data, so never listed.

clean-root (never on the writer): a file goes only when the writer's manifest (less than CLEAN_MANIFEST_MAX_H old)
holds the same path with the same size and hash; shared files, secrets and links are never touched; regenerable
folders go outright; a nested Git repo goes whole only when clean, stash-free, fully pushed and its ignored files are
all on the writer. Everything kept is listed in MachineSync/clean_root_<root>_<date>.txt. Nothing is ever sent."""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import stat
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .data_files import SECRET_FILE, hash_file, is_shared, root_files
from .gitops import git
from .settings import (CLEAN_MANIFEST_MAX_H, HOLDINGS_EVERY_MIN, HOLDINGS_REWRITE_H, STABLE_S, VAULT_ALSO,
                       Settings)

HOLDINGS_FORMAT = 1
REGENERABLE = {".venv", "__pycache__", ".pytest_cache"}  # and *.egg-info: rebuilt by the tools that made them


# ----------------------------------------------------------------- the writer's holdings
def holdings_path(cfg: Settings, machine: str, top: str) -> Path:
    return cfg.outbox(machine) / "_state" / f"{machine}.holdings.{top}.json.gz"


def read_holdings(cfg: Settings, machine: str, top: str) -> dict | None:
    try:
        with gzip.open(holdings_path(cfg, machine, top), "rt", encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError, EOFError):
        return None
    return doc if isinstance(doc, dict) and isinstance(doc.get("files"), dict) else None


def publish_holdings(cfg: Settings, now: float) -> list[str]:
    """On the writer of a ruled root: refresh its holdings (at most every HOLDINGS_EVERY_MIN; only changed files are
    hashed again, from a cache in MachineSync) and rewrite the manifest when they changed or it is HOLDINGS_REWRITE_H
    old. Returns error lines (never raises for one file)."""
    errors: list[str] = []
    for top, rule in cfg.root_rules.items():
        if rule.get("writer") != cfg.machine or top not in cfg.plain_roots:
            continue
        cache_path = cfg.sync_dir / f"holdings_{top}.json"
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cache = {}
        published = float(cache.get("published") or 0.0)
        out = holdings_path(cfg, cfg.machine, top)
        if now - float(cache.get("built") or 0.0) < HOLDINGS_EVERY_MIN * 60 and out.exists() \
                and now - published < HOLDINGS_REWRITE_H * 3600:
            continue
        old = cache.get("files") or {}
        files: dict[str, list] = {}
        for rel, path in root_files(cfg, top, VAULT_ALSO).items():
            try:
                st = path.stat()
                if now - st.st_mtime < STABLE_S:
                    continue  # still being written: listed next time (a file not listed is only ever kept)
                was = old.get(rel)
                if was and was[0] == st.st_size and was[1] == st.st_mtime_ns:
                    files[rel] = was
                else:
                    files[rel] = [st.st_size, st.st_mtime_ns, hash_file(path)]
            except OSError as err:
                errors.append(f"{rel}: could not read for the holdings ({err.strerror or err})")
        listed = {rel: [v[0], v[2]] for rel, v in files.items()}
        digest = hashlib.sha256(json.dumps(listed, sort_keys=True).encode()).hexdigest()
        if digest != cache.get("digest") or now - published >= HOLDINGS_REWRITE_H * 3600 or not out.exists():
            doc = {"format": HOLDINGS_FORMAT, "machine": cfg.machine, "root": top, "written": now, "files": listed}
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp = out.with_name(out.name + ".msync-tmp")
            with open(tmp, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
                gz.write(json.dumps(doc, separators=(",", ":"), sort_keys=True).encode("utf-8"))
            os.replace(tmp, out)
            published = now
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps({"built": now, "published": published, "digest": digest, "files": files}),
                              encoding="utf-8")
    return errors


# ----------------------------------------------------------------- clean-root
@dataclass
class Plan:
    files: list[tuple[str, int]] = field(default_factory=list)  # to delete: path from home, bytes
    dirs: list[tuple[str, int, str]] = field(default_factory=list)  # removed whole: path, bytes, why
    kept: list[tuple[str, int, str]] = field(default_factory=list)  # path, bytes, why


def _is_link(path: Path) -> bool:
    try:
        return path.is_symlink() or path.is_junction()
    except OSError:
        return True


def _tree_size(path: Path) -> int:
    total = 0
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames[:] = [d for d in dirnames if not _is_link(Path(dirpath) / d)]
        for name in filenames:
            try:
                total += (Path(dirpath) / name).lstat().st_size
            except OSError:
                pass
    return total


def _size(entry: os.DirEntry) -> int:
    try:
        return entry.stat(follow_symlinks=False).st_size
    except OSError:
        return 0


def _regenerable(name: str) -> bool:
    return name in REGENERABLE or name.lower().endswith(".egg-info")


def _held(cfg: Settings, rel: str, manifest: dict) -> str | None:
    """None when the writer holds `rel` byte for byte; else why it is kept."""
    want = manifest.get(rel)
    if not want:
        return "not on the writer"
    try:
        if (cfg.home / rel).stat().st_size != want[0] or hash_file(cfg.home / rel) != want[1]:
            return "differs from the writer's"
    except OSError as err:
        return f"could not read ({err.strerror or err})"
    return None


def _repo_verdict(cfg: Settings, repo: Path, rule: dict, manifest: dict) -> str | None:
    """None when the nested repo may go whole; else why it is kept."""
    for dirpath, dirnames, filenames in os.walk(repo):
        dirnames[:] = [d for d in dirnames if d != ".git" and not _is_link(Path(dirpath) / d)]
        for name in filenames:
            if is_shared(rule, (Path(dirpath) / name).relative_to(cfg.home).as_posix()):
                return "a Git repo holding shared files"
    status = git(repo, "status", "--porcelain", timeout=120)
    if status.returncode or status.stdout.strip():
        return "a Git repo with uncommitted changes" if not status.returncode else "a Git repo git cannot read"
    stash = git(repo, "stash", "list", timeout=60)
    if stash.returncode or stash.stdout.strip():
        return "a Git repo with a stash"
    unpushed = git(repo, "log", "--branches", "--not", "--remotes", "--oneline", timeout=120)
    if unpushed.returncode or unpushed.stdout.strip():
        return "a Git repo with commits not pushed"
    # its ignored files are not in the remote: each must be on the writer (regenerable folders aside)
    ignored = git(repo, "ls-files", "-z", "-o", "-i", "--exclude-standard", "--directory", timeout=300)
    if ignored.returncode:
        return "a Git repo git cannot list"
    for entry in filter(None, ignored.stdout.split("\0")):
        path = repo / entry.rstrip("/")
        if any(_regenerable(p) for p in Path(entry.rstrip("/")).parts):
            continue
        paths = [path]
        if entry.endswith("/"):
            paths = []
            for dirpath, dirnames, filenames in os.walk(path):
                dirnames[:] = [d for d in dirnames if not _regenerable(d) and not _is_link(Path(dirpath) / d)]
                paths += [Path(dirpath) / n for n in filenames]
        for p in paths:
            if _held(cfg, p.relative_to(cfg.home).as_posix(), manifest) is not None:
                return "a Git repo with ignored files the writer does not have"
    return None


def plan_clean(cfg: Settings, top: str, manifest: dict) -> Plan:
    rule, plan, root = cfg.root_rules[top], Plan(), cfg.home / top

    def visit(folder: Path) -> None:
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name)
        except OSError as err:
            plan.kept.append((folder.relative_to(cfg.home).as_posix() + "/", 0, f"could not list ({err})"))
            return
        for entry in entries:
            path = Path(entry.path)
            rel = path.relative_to(cfg.home).as_posix()
            if _is_link(path):
                plan.kept.append((rel, 0, "a link (never followed)"))
            elif entry.is_dir():
                if _regenerable(entry.name):
                    plan.dirs.append((rel + "/", _tree_size(path), "regenerable"))
                elif (path / ".git").exists():
                    why = _repo_verdict(cfg, path, rule, manifest)
                    if why is None:
                        plan.dirs.append((rel + "/", _tree_size(path), "a clean, pushed Git repo"))
                    else:
                        plan.kept.append((rel + "/", _tree_size(path), why))
                else:
                    visit(path)
            elif is_shared(rule, rel):
                continue  # what the daily cycle reads: never touched
            elif SECRET_FILE.match(entry.name):
                plan.kept.append((rel, _size(entry), "a secret"))
            elif (why := _held(cfg, rel, manifest)) is not None:
                plan.kept.append((rel, _size(entry), why))
            else:
                plan.files.append((rel, _size(entry)))

    if root.is_dir() and not _is_link(root):
        visit(root)
    return plan


def _force(func, path, _exc) -> None:
    """rmtree: clear a read-only flag (Git's pack files) and try again."""
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _remove_empty(root: Path) -> int:
    """Remove the folders under root left empty (never root itself, never inside a Git repo kept, never via a link)."""
    walked = []
    for dirpath, dirnames, _files in os.walk(root):
        dirnames[:] = [d for d in dirnames if not _is_link(Path(dirpath) / d)
                       and not (Path(dirpath) / d / ".git").exists()]
        walked.append(dirpath)
    removed = 0
    for dirpath in sorted(walked, key=lambda w: -len(w)):
        d = Path(dirpath)
        if d != root:
            try:
                if not any(d.iterdir()):
                    d.rmdir()
                    removed += 1
            except OSError:
                pass
    return removed


def _top_folder(rel: str, top: str) -> str:
    """The root's top-level folder `rel` is in (files directly in the root: the root itself)."""
    parts = rel.rstrip("/").split("/")
    return "/".join(parts[:2]) if len(parts) > 2 or (len(parts) == 2 and rel.endswith("/")) else top


def clean_root(cfg: Settings, top: str, apply: bool, now: float | None = None) -> tuple[int, list[str]]:
    """(exit code, lines to print). The caller holds the sync's run lock."""
    now = time.time() if now is None else now
    rule = cfg.root_rules.get(top)
    if rule is None or top not in cfg.plain_roots:
        return 1, [f"{top}: no ROOT_RULES entry in this tool: refused (the sync here would still send deletions)"]
    writer = rule.get("writer")
    if cfg.machine == writer:
        return 1, [f"{top}: this PC ({cfg.machine}) is its writer: clean-root runs only on the other PCs"]
    if not (cfg.home / top).is_dir():
        return 0, [f"{top}: not on this PC, nothing to do"]
    doc = read_holdings(cfg, writer, top)
    problem = None
    if doc is None:
        problem = f"no holdings manifest from the {writer} ({holdings_path(cfg, writer, top)})"
    elif doc.get("machine") != writer or doc.get("root") != top:
        problem = "the holdings manifest is not the writer's for this root"
    elif now - float(doc.get("written") or 0.0) > CLEAN_MANIFEST_MAX_H * 3600:
        age = (now - float(doc.get("written") or 0.0)) / 3600
        problem = f"the {writer}'s holdings manifest is {age:.0f} h old (more than {CLEAN_MANIFEST_MAX_H} h)"
    if apply and problem:
        return 1, [f"{top}: refused: {problem}; let the {writer}'s sync run and Syncthing deliver it, then retry"]
    manifest = (doc or {}).get("files") or {}
    plan = plan_clean(cfg, top, manifest)
    lines = [f"clean-root {top} on the {cfg.machine} ({'APPLY' if apply else 'dry run: nothing deleted'})"]
    if problem:
        lines.append(f"  note: {problem}: every file counts as kept, and --apply is refused")
    removed_files = removed_dirs = removed_bytes = 0
    failed: list[tuple[str, int, str]] = []
    if apply:
        for rel, size in plan.files:
            path = cfg.home / rel
            try:
                try:
                    path.unlink()
                except PermissionError:
                    os.chmod(path, stat.S_IWRITE)
                    path.unlink()
                removed_files, removed_bytes = removed_files + 1, removed_bytes + size
            except OSError as err:
                failed.append((rel, size, f"could not delete ({err.strerror or err})"))
        for rel, size, _why in plan.dirs:
            shutil.rmtree(cfg.home / rel, onexc=_force)
            if (cfg.home / rel).exists():
                failed.append((rel, size, "could not remove the whole folder"))
            else:
                removed_dirs, removed_bytes = removed_dirs + 1, removed_bytes + size
        emptied = _remove_empty(cfg.home / top)
    kept = plan.kept + failed
    by_top: dict[str, list[int]] = {}
    for rel, size in plan.files:
        t = by_top.setdefault(_top_folder(rel, top), [0, 0, 0, 0])
        t[0], t[1] = t[0] + 1, t[1] + size
    for rel, size, _why in plan.dirs:
        t = by_top.setdefault(_top_folder(rel, top), [0, 0, 0, 0])
        t[0], t[1] = t[0] + 1, t[1] + size
    for rel, size, _why in plan.kept:
        t = by_top.setdefault(_top_folder(rel, top), [0, 0, 0, 0])
        t[2], t[3] = t[2] + 1, t[3] + size
    verb = "removed" if apply else "to remove"
    lines.append(f"  {'folder':<40} {verb + ' (n, GB)':>20} {'kept (n, GB)':>20}")
    for folder, (n, b, kn, kb) in sorted(by_top.items()):
        lines.append(f"  {folder:<40} {n:>10,} {b / 1e9:>9.3f} {kn:>10,} {kb / 1e9:>9.3f}")
    total = sum(s for _, s in plan.files) + sum(s for _, s, _ in plan.dirs)
    if apply:
        lines.append(f"  removed {removed_files:,} files and {removed_dirs:,} folders whole, {removed_bytes / 1e9:.3f} GB; "
                     f"{emptied:,} folders left empty removed")
    else:
        lines.append(f"  would remove {len(plan.files):,} files and {len(plan.dirs):,} folders whole, "
                     f"{total / 1e9:.3f} GB")
    reasons: dict[str, list[int]] = {}
    for _rel, size, why in kept:
        r = reasons.setdefault(why, [0, 0])
        r[0], r[1] = r[0] + 1, r[1] + size
    for why, (n, b) in sorted(reasons.items()):
        lines.append(f"  kept {n:,} ({b / 1e9:.3f} GB): {why}")
    report = cfg.sync_dir / f"clean_root_{top}_{datetime.fromtimestamp(now):%Y-%m-%d}.txt"
    report.parent.mkdir(parents=True, exist_ok=True)
    body = [f"clean-root {top} on the {cfg.machine}, {datetime.fromtimestamp(now):%Y-%m-%d %H:%M} "
            f"({'applied' if apply else 'dry run'}); kept: path, bytes, why"]
    body += [f"{rel}\t{size}\t{why}" for rel, size, why in sorted(kept)]
    body += ["", "removed whole:" if apply else "would remove whole:"]
    body += [f"{rel}\t{size}\t{why}" for rel, size, why in plan.dirs]
    report.write_text("\n".join(body) + "\n", encoding="utf-8")
    lines.append(f"  report: {report}")
    return 0, lines
