"""What counts as data: Git-ignored, non-secret files under the repos, plus the plain (non-repo) folders. Same rules
as the trip sync, plus: PostgreSQL data folders, SQLite side files, lock files, Syncthing conflict copies, and files
still being written (`.staging` folders, `.tmp`/`.partial`/`.part` files and folders), and scratch folders
(`build_check_*`, `scratch_evidence`, `work_handoff`). JPMQS.txt (MarcoSynegy's DataQuery
credentials) is a secret like `.env`: it stays on its PC."""
from __future__ import annotations

import fnmatch
import hashlib
import os
import re
from pathlib import Path

from .gitops import git
from .settings import Settings

SKIP_DIRS = {".git", ".venv", "venv", "env", "ENV", ".venv-ib", "node_modules", "__pycache__", ".pytest_cache",
             ".ruff_cache", ".mypy_cache", ".cache", ".vite", ".claude", ".workbuddy-ai", "logs", "htmlcov",
             ".streamlit", ".idea", ".vscode", ".superpowers", ".stversions", ".stfolder",
             ".staging", ".prev"}
# .staging: where a job writes before it swaps the result in (Trend's live-update). .prev: the copies one Start of Day
# build keeps of the raw files it replaces until it releases them (Trend data/sources/http.py); the next build on the
# same PC recovers or deletes them, and on another PC one would only be put back over a missing file
# files (and folders) a job is still writing: half a file must never reach the other PC
TEMP_SUFFIX = (".tmp", ".partial", ".part")
# secrets: never data, and never kept by the vault whatever its VAULT_ALSO patterns say
# (one list: SKIP_FILE is built from it, so a new secret pattern cannot reach one and miss the other)
SECRET_NAMES = r"""\.env(\..*)? | .*\.env | token\.json | credentials.*\.json | secrets?\.toml | .*\.(pem|key|pfx|p12)
  | jpmqs\.txt"""
SECRET_FILE = re.compile(rf"""(?ix)^({SECRET_NAMES})$""")
# files still being written, the tools' own temp copies, locks and SQLite side files: never kept by the vault either
WRITING_FILE = re.compile(r"(?i)^.*(\.(tmp|partial|part|tsync-tmp|msync-tmp|lock)|-wal|-shm|-journal)$|^~syncthing~.*$")
SKIP_FILE = re.compile(rf"""(?ix)^(
    {SECRET_NAMES}
  | .*\.log | .*\.py[cod] | \.coverage | nul | thumbs\.db | \.ds_store | .*\.tsync-tmp | .*\.msync-tmp | ~syncthing~.*
  | .*\.lock | .*-wal | .*-shm | .*-journal | .*\.sync-conflict-.* | \.stignore | .*\.(tmp|partial|part)
)$""")


# scratch folders a job leaves behind (12 Dec 2026), any case: build_check_<stamp> (a build's own check copy, e.g.
# MarcoSynegy/data/fx/tmp/build_check_20261212) and scratch_evidence. Copies already on other PCs stay where they are:
# a path that stops being data leaves the state without a deletion (data_sync.scan). Bare Git repos (foo.git) stay
# data: the ones under data/fx/raw are raw source history (ruling, 12 Dec 2026); only a folder named .git is skipped.
# work_handoff (15 Dec 2026, Stephen: "leave the hand off doc out"): the sessions' working copies, e.g.
# MarcoSynegy/work_handoff/2026-12-14 (~70k files, 25 GB, rewritten all day). Never synced or kept by the vault.
SKIP_DIR_EXACT = {"scratch_evidence", "work_handoff"}
SKIP_DIR_PREFIX = ("build_check_",)


def _skipped_dir(name: str) -> bool:
    low = name.lower()
    return (name in SKIP_DIRS or low in SKIP_DIR_EXACT or low.startswith(SKIP_DIR_PREFIX)
            or name.endswith(".egg-info") or low.endswith(TEMP_SUFFIX))
SKIP_SUFFIX = ("config/local.yaml",)
SQLITE_HEADER = b"SQLite format 3\x00"
# The one kind of file in a logs folder that is data: Trend's Start of Day record of a day (`data/logs/sod_<t>.json`),
# which IBKR's execution dashboard and the launcher's reminder read on whichever PC is in use. Progress files, locks,
# fetch status and logs stay on their PC.
LOG_RECORDS = re.compile(r"(^|/)data/logs/sod_\d{4}-\d{2}-\d{2}\.json$")


def _also_kept(full: str, name: str, also: dict[str, list[str]] | None) -> bool:
    """`full` (from home) is one of the vault's extra files (VAULT_ALSO): under a listed prefix, its name matching a
    listed pattern (any case), and neither a secret nor a file still being written."""
    low, low_name = full.lower(), name.lower()
    if not also or SECRET_FILE.match(name) or WRITING_FILE.match(name) or low.endswith(SKIP_SUFFIX):
        return False
    return any(low.startswith(prefix.lower()) and any(fnmatch.fnmatchcase(low_name, pat.lower()) for pat in pats)
               for prefix, pats in also.items())


def only_by_also(rel: str) -> bool:
    """`rel` (a file of the vault's data set) is there only through VAULT_ALSO: the sync's own rules skip its name.
    Such files have their content checked for secrets before the vault keeps them."""
    norm = rel.replace("\\", "/")
    if LOG_RECORDS.search(norm):
        return False
    return bool(SKIP_FILE.match(norm.split("/")[-1])) or norm.lower().endswith(SKIP_SUFFIX)


def skipped(rel: str, also: dict[str, list[str]] | None = None, prefix: str = "") -> bool:
    """`rel` is not data. `also` (the vault's VAULT_ALSO) keeps some files the sync skips; `prefix` makes `rel` a
    path from home for it."""
    norm = rel.replace("\\", "/")
    if LOG_RECORDS.search(norm):
        return False
    parts = norm.split("/")
    if any(p == ".." or _skipped_dir(p) for p in parts[:-1]):
        return True
    if _also_kept(prefix + norm, parts[-1], also):
        return False
    return bool(SKIP_FILE.match(parts[-1])) or norm.lower().endswith(SKIP_SUFFIX)


def _walk(root: Path, base: Path, also: dict[str, list[str]] | None = None, prefix: str = ""):
    for dirpath, dirnames, filenames in os.walk(root):
        if "PG_VERSION" in filenames:  # a PostgreSQL data folder: live database files are never copied
            dirnames[:] = []
            continue
        # logs folders are walked only for their Start of Day records (skipped() drops everything else in them)
        dirnames[:] = [d for d in dirnames if d == "logs" or not _skipped_dir(d)]
        for name in filenames:
            rel = (Path(dirpath) / name).relative_to(base).as_posix()
            if not skipped(rel, also, prefix):
                yield rel


def _in_pg_folder(path: Path, stop: Path) -> bool:
    for parent in path.parents:
        if parent == stop:
            return False
        if (parent / "PG_VERSION").exists():
            return True
    return False


def ruled_root(rules: dict[str, dict], rel: str) -> dict | None:
    """The ROOT_RULES entry of the root `rel` (from home) is under, or None (a root that syncs as before)."""
    return rules.get(rel.split("/", 1)[0]) if "/" in rel else None


def is_shared(rule: dict, rel: str) -> bool:
    """`rel` (from home) is one of its ruled root's shared files: under a `share` prefix, its name matching one of
    that prefix's patterns (any case, as Windows names are)."""
    inside = rel.split("/", 1)[1].lower()
    name = inside.rsplit("/", 1)[-1]
    return any(inside.startswith(prefix.lower()) and any(fnmatch.fnmatchcase(name, pat.lower()) for pat in pats)
               for prefix, pats in (rule.get("share") or {}).items())


def not_shared(rules: dict[str, dict], rel: str) -> bool:
    """`rel` is under a ruled root but not one of its shared files: not sync data on any PC (ROOT_RULES)."""
    rule = ruled_root(rules, rel)
    return rule is not None and not is_shared(rule, rel)


def one_way(cfg: Settings, rel: str) -> bool:
    """`rel` is under a ruled root this PC does not write: its versions come only from the writer, and this PC's own
    changes there are never sent (ROOT_RULES, 15 Dec 2026)."""
    rule = ruled_root(cfg.root_rules, rel)
    return rule is not None and rule.get("writer") != cfg.machine


def writer_of(cfg: Settings, rel: str) -> str | None:
    rule = ruled_root(cfg.root_rules, rel)
    return rule.get("writer") if rule else None


def root_files(cfg: Settings, top: str, also: dict[str, list[str]] | None = None) -> dict[str, Path]:
    """Every data file (by the skip rules, ROOT_RULES not applied) under the plain root `top`: path from home ->
    absolute path."""
    found: dict[str, Path] = {}
    root, exclude = cfg.home / top, cfg.plain_roots.get(top, [])
    if root.exists():
        for rel in _walk(root, cfg.home, also):
            if not any(rel.startswith(f"{top}/{x}/") for x in exclude):
                found[rel] = cfg.home / rel
    return found


def data_files(cfg: Settings, strict: bool = False, also: dict[str, list[str]] | None = None,
               shared_only: bool = False) -> dict[str, Path]:
    """Relative POSIX path (from home) -> absolute path, for every data file on this PC. `strict` (the vault): a
    repo whose files Git cannot list raises RuntimeError, rather than leaving its data out. `also` (the vault's
    VAULT_ALSO): files kept although the sync skips them. `shared_only` (the sync's scan): under a root with a
    ROOT_RULES entry only its shared files; without it (the vault, the writer's holdings) the whole root, so the
    vault's file set never shrinks because of those rules."""
    found: dict[str, Path] = {}
    for repo in cfg.repos:
        root = cfg.repo_path(repo)
        if not (root / ".git").exists():
            continue
        done_tracked = git(root, "ls-files", "-z")
        done_listing = git(root, "ls-files", "-z", "-o", "-i", "--exclude-standard", "--directory")
        if strict and (done_tracked.returncode or done_listing.returncode):
            raise RuntimeError(f"{repo}: git could not list its files "
                               f"({(done_tracked.stderr or done_listing.stderr).strip()[:200]})")
        tracked = set(done_tracked.stdout.split("\0"))
        listing = done_listing.stdout
        for entry in filter(None, listing.split("\0")):
            if entry.endswith("/"):
                name = entry.rstrip("/").split("/")[-1]
                if _skipped_dir(name) and name != "logs":  # a logs folder is walked for its Start of Day records only
                    continue
                rels = _walk(root / entry, root, also, f"{repo}/")
            else:
                rels = ([entry] if not skipped(entry, also, f"{repo}/") and not _in_pg_folder(root / entry, root)
                        else [])
            for rel in rels:
                if rel not in tracked:
                    found[f"{repo}/{rel}"] = root / rel
    for top in cfg.plain_roots:
        rule = cfg.root_rules.get(top) if shared_only else None
        for rel, path in root_files(cfg, top, also).items():
            if rule is None or is_shared(rule, rel):
                found[rel] = path
    return found


def hash_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:16]


def is_sqlite(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            return f.read(16) == SQLITE_HEADER
    except OSError:
        return False


def sqlite_open(path: Path) -> bool:
    """An SQLite database with a -wal or -journal beside it is open (or was left mid-write): never move it."""
    return Path(f"{path}-wal").exists() or Path(f"{path}-journal").exists()
