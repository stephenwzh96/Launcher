"""Data between the PCs (design, "Data step"; three machines, 20 Nov 2026): each PC records a version per data file
(content hash, change stamp, version vector, deleted or not), publishes all of them in its note, keeps in its outbox
only its own changes that some other PC lacks, and takes the newest version any other PC lists, from whichever
outbox holds that content. Newer is decided by each version's history (its version vector), not by comparing the
PCs' clocks; only changes made on two PCs independently fall back to the later stamp. The same rule runs on every PC;
a file this PC had changed is backed up before it is replaced or deleted.
Every outbox is shared with every PC, so Syncthing passes a PC's outbox on through any PC that holds a copy: the
always-on VPS relays between the desktop and the laptop when they are not on at the same time. A PC that has never
written a note has not joined: nobody waits for it or stages files for it (joined_peers)."""
from __future__ import annotations

import json
import os
import shutil
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import NOTE_FORMAT
from .data_files import data_files, hash_file, is_sqlite, not_shared, one_way, skipped, sqlite_open, writer_of
from .gitops import git
from .settings import (BACKUP_DAYS, BRAKE_DAY_FRACTION, BRAKE_DAY_MIN, BRAKE_FRACTION, BRAKE_MIN,
                       CHECKPOINT_FILES, CHECKPOINT_S, FORGET_AFTER_DAYS, MACHINES, RELAY_AFTER_H, STABLE_S,
                       TOMBSTONE_DAYS, TOMBSTONE_MAX_DAYS, Settings)

OUTBOX_OWN = {"_state", "_tools", ".stfolder", ".stignore", ".stversions"}  # never data, never removed
CLASH_KEEP_DAYS = 7


@dataclass
class ImportResult:
    taken: int = 0
    deleted: int = 0
    waiting: int = 0
    skipped: list[str] = field(default_factory=list)
    clashes: list[str] = field(default_factory=list)
    held_deletes: int = 0
    held_from: list[str] = field(default_factory=list)  # the PCs that made the held deletions
    exported: int = 0
    # set when the day's brake (not the run's) held them: deletions already taken today, and the day's limit
    held_today: int | None = None
    day_limit: int = 0


# ----------------------------------------------------------------- state and notes
def _write_json(path: Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".msync-tmp")
    with tmp.open("w", encoding="utf-8") as f:
        f.write(json.dumps(doc, separators=(",", ":"), sort_keys=True))
        f.flush()
        os.fsync(f.fileno())  # on disk before the rename: a power cut never leaves an empty state.json
    os.replace(tmp, path)


def load_state(cfg: Settings) -> dict:
    try:
        state = json.loads((cfg.sync_dir / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    # held_local: path -> [size, mtime_ns, hash] of a local change under a root this PC does not write (ROOT_RULES):
    # never a version of its own, replaced (a copy kept in backup) by the writer's next version
    for key, empty in (("files", {}), ("outbox", {}), ("clashes", []), ("unstable", []), ("missing", {}),
                       ("errors", []), ("held_local", {})):
        state.setdefault(key, empty)
    for e in state["files"].values():  # state written before version vectors
        if "vv" not in e:
            e["vv"] = {e["m"]: e["t"]}
            e.pop("b", None)
    return state


def save_state(cfg: Settings, state: dict) -> None:
    _write_json(cfg.sync_dir / "state.json", state)


class Checkpoint:
    """Saves the state during a long import: every CHECKPOINT_FILES files written (taken or deleted) or CHECKPOINT_S
    seconds, whichever comes first. The import calls it right after it records a file it has written, so a saved state
    only ever lists what is on disk; a run stopped halfway (the PC shut down mid catch-up) then loses nothing, and the
    next run's scan finds those files as recorded and takes only the rest. The note is still written only at the end."""

    def __init__(self, cfg: Settings, state: dict) -> None:
        self.cfg, self.state = cfg, state
        self.count, self.since, self.saves, self.failed = 0, time.monotonic(), 0, 0

    def __call__(self) -> None:
        self.count += 1
        if self.count >= CHECKPOINT_FILES or time.monotonic() - self.since >= CHECKPOINT_S:
            try:
                save_state(self.cfg, self.state)
            except OSError as err:  # state.json held open (a virus scan): the import goes on, the next file retries
                self.failed += 1
                if self.failed == 1:
                    self.state["errors"].append(f"state.json: a progress save failed, retrying ({err.strerror or err})")
                return
            self.count, self.since, self.saves = 0, time.monotonic(), self.saves + 1


def read_note(cfg: Settings, machine: str) -> dict | None:
    try:
        return json.loads(cfg.note_path(machine).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def read_peer_notes(cfg: Settings) -> dict[str, dict | None]:
    """Every other PC's note (None: none yet, or unreadable), in MACHINES order."""
    return {m: read_note(cfg, m) for m in cfg.peers}


def peers_seen(state: dict) -> dict[str, float]:
    """Each other PC whose note this PC has read, and when it last could (state "peers_seen")."""
    raw = state.get("peers_seen") or {}
    if isinstance(raw, list):  # the branch's first form: names only
        return {m: 0.0 for m in raw}
    return {m: float(t or 0.0) for m, t in raw.items()}


def forgotten(state: dict, machine: str, now: float | None) -> bool:
    """`machine` wrote a note once, but none has been readable for FORGET_AFTER_DAYS (a PC rebuilt or retired, its
    outbox folder gone): it is no longer waited for. It joins again with its next readable note."""
    when = peers_seen(state).get(machine)
    return bool(when) and now is not None and now - when > FORGET_AFTER_DAYS * 86400


def joined_peers(state: dict, peer_notes: dict[str, dict | None],
                 now: float | None = None) -> tuple[dict[str, dict], list[str]]:
    """(the other PCs whose note this run can read, the other PCs that wrote a note before but cannot be read now: a
    newer tool, or the note missing, for less than FORGET_AFTER_DAYS). A PC never seen and with no note has not
    joined the sync yet, and one forgotten has left it: neither is waited for nor staged for."""
    seen = peers_seen(state)
    readable = {m: n for m, n in peer_notes.items() if n is not None}
    unknown = sorted(m for m, n in peer_notes.items() if n is None and m in seen and not forgotten(state, m, now))
    return readable, unknown


def make_note(cfg: Settings, state: dict, now: float, extra: dict | None = None) -> dict:
    files = {rel: [e["h"], e["t"], e["m"], e["vv"], e["del"]] for rel, e in state["files"].items()}
    return {"format": NOTE_FORMAT, "machine": cfg.machine, "written": now, "files": files,
            "clashes": state["clashes"], **(extra or {})}


def write_note(cfg: Settings, note: dict) -> None:
    _write_json(cfg.note_path(cfg.machine), note)


def _alive_path(cfg: Settings, machine: str) -> Path:
    return cfg.note_path(machine).with_name(f"{machine}.alive.json")


def read_alive(cfg: Settings, machine: str) -> float | None:
    """When `machine` last ran (its small heartbeat file, rewritten every run)."""
    try:
        return float(json.loads(_alive_path(cfg, machine).read_text(encoding="utf-8"))["written"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


SKEW_WARN_S = 30


def clock_skew(cfg: Settings, state: dict, peer: str, peer_note: dict | None, peer_alive: float | None,
               now: float) -> str | None:
    """A warning when `peer`'s clock looks more than SKEW_WARN_S ahead of this one (or this one behind): its last
    run (the note's `written`, its heartbeat) or the newest change of its this PC has seen is stamped in this PC's
    future. Data decisions follow each file's history, so they stay right; the warning is for the rest (ties between
    changes made on two PCs, and the code step's "PC last worked on", which compares the clocks)."""
    newest = float(peer_alive or 0.0)
    if peer_note:
        newest = max(newest, float(peer_note.get("written") or 0.0))
        for raw in (peer_note.get("files") or {}).values():
            try:
                newest = max(newest, float(_version(raw)["vv"].get(peer, 0.0)))
            except (IndexError, TypeError, ValueError, AttributeError):
                continue
    for e in state["files"].values():
        newest = max(newest, float(e["vv"].get(peer, 0.0)))
    ahead = newest - now
    if ahead <= SKEW_WARN_S:
        return None
    size = f"{ahead:.0f} s" if ahead < 120 else f"{ahead / 60:.0f} min"
    return (f"clock: the {peer}'s clock is about {size} ahead of this PC's (or this PC's is behind): set both to "
            "internet time (Settings > Time > Sync now); the code step's \"PC last worked on\" compares the clocks")


def _same_note(a: dict | None, b: dict) -> bool:
    return a is not None and {k: v for k, v in a.items() if k != "written"} == {
        k: v for k, v in b.items() if k != "written"}


def _key(v: dict) -> tuple[float, str]:
    return (v["t"], v["m"])


def _includes(a: dict, b: dict) -> bool:
    """Version vector a holds every change b holds. Each PC's entry is a stamp from that PC's own clock, so this never
    compares the two clocks."""
    return all(a.get(k, 0.0) >= v for k, v in b.items())


def _newer(p: dict, e: dict) -> bool:
    """Version p replaces version e. p was made from e (holds every change e holds, and more): p. e was made from p:
    e. Neither (each has a change the other lacks: a clash), or the same vector: the later stamp wins, then the
    machine name, the same answer on both PCs. Wall clocks only break such ties, so a PC whose clock is ahead cannot
    undo a later change made from its own."""
    p_has_e, e_has_p = _includes(p["vv"], e["vv"]), _includes(e["vv"], p["vv"])
    if p_has_e != e_has_p:
        return p_has_e
    return _key(p) > _key(e)


def _bump(vv: dict, machine: str, stamp: float) -> dict:
    """vv with a new change made on `machine` at `stamp`. Never below a change of its own the vector already holds
    (a clock set back, or a version taken from a PC whose clock is ahead), so the new version holds the old one."""
    out = dict(vv)
    before = out.get(machine)
    out[machine] = stamp if before is None or stamp > before else before + 0.001
    return out


def _version(raw: list) -> dict:
    """A note entry [hash, stamp, machine, version vector, deleted]. The vector holds, per PC, the stamp of the
    latest change made on that PC which this version includes: a clash is a change of ours the other side never saw."""
    vv = raw[3] if isinstance(raw[3], dict) else {raw[2]: raw[1]}
    return {"h": raw[0], "t": raw[1], "m": raw[2], "vv": vv, "del": bool(raw[4])}


def _merge(a: dict, b: dict) -> dict:
    return {k: max(a.get(k, 0.0), b.get(k, 0.0)) for k in {*a, *b}}


def _managed_folders(cfg: Settings) -> list[Path]:
    """This PC's own Syncthing folders, except the outboxes this tool uses."""
    own = {box.resolve() for box in cfg.outboxes()}
    return [Path(f).resolve() for f in cfg.syncthing_folders if Path(f).resolve() not in own]


def _under(path: Path, folders: list[Path]) -> bool:
    p = path.resolve()
    return any(p == f or f in p.parents for f in folders)


def _safe_rel(cfg: Settings, rel: str) -> bool:
    """A note path this PC may write: relative, no '..', inside one of the repos or plain folders."""
    parts = rel.split("/")
    if not rel or rel.startswith("/") or ":" in rel or "\\" in rel or any(p in ("", ".", "..") for p in parts):
        return False
    return _root_of(cfg, rel) is not None


def _repo_of(cfg: Settings, rel: str) -> str | None:
    for repo in sorted(cfg.repos, key=len, reverse=True):
        if rel.startswith(repo + "/"):
            return repo
    return None


def _root_of(cfg: Settings, rel: str) -> Path | None:
    repo = _repo_of(cfg, rel)
    if repo:
        return cfg.repo_path(repo)
    top = rel.split("/", 1)[0]
    return cfg.home / top if top in cfg.plain_roots else None


def _not_data(cfg: Settings, rel: str) -> bool:
    """Not sync data on this PC: the skip rules, or under a ruled root but not one of its shared files (ROOT_RULES).
    Either way a path that stops being data is forgotten, never recorded as a deletion."""
    return skipped(rel) or not_shared(cfg.root_rules, rel)


# ----------------------------------------------------------------- scan this PC
def _tombstone_done(e: dict, peer_raws: list, now: float) -> bool:
    """A deletion can leave the note: TOMBSTONE_DAYS old and every other PC that has joined shows the path deleted
    too (None: a PC whose note cannot be read now, which never counts as shown), or TOMBSTONE_MAX_DAYS old. Dropped
    any sooner, a PC that was off for weeks would bring the file back."""
    age = now - e["t"]
    if age > TOMBSTONE_MAX_DAYS * 86400:
        return True
    if age <= TOMBSTONE_DAYS * 86400 or not peer_raws or any(raw is None for raw in peer_raws):
        return False
    try:
        return all(_version(raw)["del"] for raw in peer_raws)
    except (IndexError, TypeError):
        return False


def _unrecorded_take(e: dict | None, h: str, mtime: float, versions: list[dict]) -> dict | None:
    """The other PC's version this file is a copy of, taken by an import whose run stopped before the state recorded
    it (the PC shut down mid catch-up, after the last Checkpoint): the same content and write time (the import copies
    the write time, and a change's stamp is its file's write time) as a version newer than this PC's. Recorded as that
    version, so it is not mistaken for a change made here and sent back."""
    best = None
    for p in versions:
        try:
            if p["del"] or p["h"] != h or abs(mtime - float(p["t"])) > 0.01 or (e is not None and not _newer(p, e)):
                continue
            if not all(isinstance(v, (int, float)) for v in p["vv"].values()):
                continue
            if best is None or _newer(p, best):
                best = p
        except (TypeError, ValueError, AttributeError):  # an entry this tool cannot read: never a match
            continue
    return best


def _newest_peer(e: dict, versions: list[dict]) -> dict | None:
    """The newest version another PC lists that is newer than this PC's e (None: none). Unreadable entries never
    count."""
    best = None
    for p in versions:
        try:
            if _newer(p, e) and (best is None or _newer(p, best)):
                best = p
        except (TypeError, ValueError, AttributeError):
            continue
    return best


def scan(cfg: Settings, state: dict, now: float, frozen_repos: set[str] = frozenset(),
         peer_notes: dict[str, dict | None] | None = None) -> dict:
    """Record this PC's changes. A file still being written (changed in the last STABLE_S seconds) or unreadable is
    left for a later run. A file is deleted only when it has been missing on two runs at least STABLE_S apart (a
    job rewriting its output folder is not a deletion), and never in a repo a daily task is using right now."""
    files = data_files(cfg, shared_only=True)
    readable, unknown = joined_peers(state, peer_notes or {}, now)
    peer_files = [(n.get("files") or {}) for n in readable.values()]
    peer_versions = _peer_versions(readable, cfg)
    entries, unstable, errors, missing = state["files"], [], [], state["missing"]
    held = state.setdefault("held_local", {})
    for rel in [r for r in held if r not in files]:
        held.pop(rel)  # gone here, or no longer data
    for rel, path in files.items():
        missing.pop(rel, None)
        try:
            st = path.stat()
            e = entries.get(rel)
            if e and not e["del"] and e["size"] == st.st_size and e["mt"] == st.st_mtime_ns:
                held.pop(rel, None)
                continue
            if (h_l := held.get(rel)) and h_l[0] == st.st_size and h_l[1] == st.st_mtime_ns:
                continue  # the same local change as last run
            if now - st.st_mtime < STABLE_S:
                unstable.append(rel)
                continue
            h = hash_file(path)
        except OSError as err:  # locked or vanished: try again next run, never treat as a change
            unstable.append(rel)
            errors.append(f"{rel}: could not read ({err.strerror or err})")
            continue
        if e and not e["del"] and e["h"] == h:
            e["size"], e["mt"] = st.st_size, st.st_mtime_ns
            held.pop(rel, None)
            continue
        if taken := _unrecorded_take(e, h, st.st_mtime, peer_versions.get(rel, [])):
            entries[rel] = {"h": h, "t": taken["t"], "m": taken["m"], "vv": dict(taken["vv"]), "del": False,
                            "size": st.st_size, "mt": st.st_mtime_ns}
            held.pop(rel, None)
            continue
        if one_way(cfg, rel):
            # a change made here under a root another PC writes (ROOT_RULES): never a version, never sent; the
            # writer's next version replaces it, this copy kept in backup as a clash would be
            held[rel] = [st.st_size, st.st_mtime_ns, h]
            continue
        # a change's time is when the file was written (never ahead of now), not when a scan first saw it: on 12 Dec
        # 2026 a PC that scanned its 8 Dec export late stamped it 11 Dec 23:44 and it won the clash over the 11 Dec export.
        # _bump keeps this PC's own entry rising, so a copy put back with an old time still replaces what it was made from.
        stamp = min(st.st_mtime, now)
        vv = _bump(e["vv"] if e else {}, cfg.machine, stamp)
        entries[rel] = {"h": h, "t": stamp, "m": cfg.machine, "vv": vv, "del": False,
                        "size": st.st_size, "mt": st.st_mtime_ns}
    for rel in files:
        # the writer of a ruled root holds a shared file whose version another PC made before the rule: the other
        # PCs take only the writer's versions, so it would never reach them. Stamped as the writer's own (review,
        # 15 Dec 2026)
        e = entries.get(rel)
        if e and not e["del"] and e["m"] != cfg.machine and writer_of(cfg, rel) == cfg.machine \
                and rel not in unstable:
            e.update(t=now, m=cfg.machine, vv=_bump(e["vv"], cfg.machine, now))
    for rel, e in list(entries.items()):
        if _not_data(cfg, rel):  # no longer data by this PC's rules (a rule added since): forgotten, never a deletion
            del entries[rel]
            missing.pop(rel, None)
            continue
        if e["del"]:
            if _tombstone_done(e, [f.get(rel) for f in peer_files] + [None] * len(unknown), now):
                del entries[rel]
            continue
        if rel in files:
            continue
        root = _root_of(cfg, rel)
        if root is None or not root.exists() or _repo_of(cfg, rel) in frozen_repos:
            continue  # a whole repo or folder missing, or a repo in use by a daily task: never deletions
        if (cfg.home / rel).exists():
            del entries[rel]  # still here but no longer data (now tracked or excluded)
            missing.pop(rel, None)
            continue
        if one_way(cfg, rel):
            # gone here under a root another PC writes: never a deletion of its own. Forgotten, so the writer's
            # version comes back with the import (a one-way copy mends itself)
            del entries[rel]
            missing.pop(rel, None)
            continue
        if newer := _newest_peer(e, peer_versions.get(rel, [])):
            # gone here while another PC lists a newer version, which this PC never had: never a deletion of its own.
            # A newer deletion: this PC's import applied it in a run stopped before the state recorded it (or it was
            # deleted here too): recorded as that PC's deletion, as the import would have. A newer live version: the
            # file was removed here before it arrived (the import applied an older deletion in a stopped run, or it
            # was deleted here meanwhile); recorded as gone at this PC's old version, so the newer one is taken.
            missing.pop(rel, None)
            if newer["del"]:
                entries[rel] = {"h": None, "t": newer["t"], "m": newer["m"], "vv": dict(newer["vv"]), "del": True,
                                "size": 0, "mt": 0}
                day = datetime.fromtimestamp(now).strftime("%Y-%m-%d")  # the day's brake counts it
                record = state.get("deleted_today") or {}
                done = int(record.get("n") or 0) if record.get("day") == day else 0
                state["deleted_today"] = {"day": day, "n": done + 1}
            else:
                entries[rel] = {**e, "h": None, "del": True, "size": 0, "mt": 0}
            continue
        first = missing.setdefault(rel, now)
        if now - first < STABLE_S or first == now:
            continue
        missing.pop(rel)
        entries[rel] = {"h": None, "t": now, "m": cfg.machine, "vv": _bump(e["vv"], cfg.machine, now), "del": True,
                        "size": 0, "mt": 0}
    for rel in [r for r in missing if r not in entries or entries[r]["del"]]:
        missing.pop(rel)
    state["unstable"], state["errors"] = unstable, errors
    return state


# ----------------------------------------------------------------- import from the other PCs
def _ignored_here(cfg: Settings, rels: list[str]) -> set[str]:
    """The repo paths among rels that this PC's Git ignores (the only ones the sync may write)."""
    allowed: set[str] = set()
    by_repo: dict[str, list[str]] = {}
    for rel in rels:
        repo = _repo_of(cfg, rel)
        if repo is None:
            allowed.add(rel)  # plain folders
        else:
            by_repo.setdefault(repo, []).append(rel[len(repo) + 1:])
    for repo, inside in by_repo.items():
        root = cfg.repo_path(repo)
        if not (root / ".git").exists():
            continue
        listing = git(root, "check-ignore", "--stdin", "-z", input="\0".join(inside) + "\0").stdout
        allowed |= {f"{repo}/{r}" for r in listing.split("\0") if r}
    return allowed


def _writable(path: Path) -> None:
    """Clear a file's read-only flag. Git makes its pack files read-only, copy2 copies the flag, and Windows can
    neither delete nor replace a read-only file: a read-only copy in the desktop's outbox stopped its data step (so its
    note) from 8 to 11 Dec 2026."""
    try:
        mode = os.stat(path).st_mode
        if not mode & stat.S_IWRITE:
            os.chmod(path, mode | stat.S_IWRITE)
    except OSError:
        pass


def _unlink(path: Path) -> None:
    """Delete a file this tool wrote, read-only or not."""
    try:
        path.unlink(missing_ok=True)
    except PermissionError:
        _writable(path)
        path.unlink(missing_ok=True)


def _copy_atomic(src: Path, dst: Path) -> None:
    """Copy into an outbox. The copy is never read-only, so the outbox can replace or remove it later."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".msync-tmp")
    try:
        shutil.copy2(src, tmp)
        _writable(tmp)
        if dst.exists():
            _writable(dst)  # staged read-only by an earlier version of this tool
        os.replace(tmp, dst)
    except OSError:
        _unlink(tmp)
        raise


def _backup_path(cfg: Settings, rel: str, now: float) -> Path:
    day = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    target = cfg.sync_dir / "backup" / day / rel
    if target.exists():
        target = target.with_name(f"{target.stem}.{datetime.fromtimestamp(now):%H%M%S}{target.suffix}")
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def _replace(cfg: Settings, rel: str, staged: Path | None, now: float, keep_old: bool) -> Path | None:
    """Put `staged` at rel (or delete rel when staged is None). keep_old: first move the current file into the
    backup folder by renaming it (same disk), so a file held open fails cleanly and leaves no copy behind; on any
    failure the old file is put back. Returns the backup's path, if one was kept."""
    dst = cfg.home / rel
    tmp = dst.with_name(dst.name + ".msync-tmp")
    backup = None
    try:
        if staged is not None:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(staged, tmp)
        if dst.exists() and (keep_old or staged is None):
            backup = _backup_path(cfg, rel, now)
            os.replace(dst, backup)
        if staged is not None:
            os.replace(tmp, dst)
    except OSError:
        if backup is not None and backup.exists() and not dst.exists():
            os.replace(backup, dst)
        tmp.unlink(missing_ok=True)
        raise
    return backup


def _changed_since_scan(cfg: Settings, rel: str, e: dict | None, held: list | None = None) -> bool:
    """The file was written after this run's scan (or appeared, or reappeared): never replace it on old facts. held:
    the scan's record of a local change it did not make a version of (held_local)."""
    try:
        st = (cfg.home / rel).stat()
    except OSError:
        return (e is not None and not e["del"]) or held is not None  # the scan saw it; now it is gone
    if held is not None:
        return st.st_size != held[0] or st.st_mtime_ns != held[1]
    return e is None or e["del"] or st.st_size != e["size"] or st.st_mtime_ns != e["mt"]


def _peer_versions(peer_notes: dict[str, dict | None], cfg: Settings | None = None) -> dict[str, list[dict]]:
    """Per path, the version each readable note lists (in MACHINES order); entries that cannot be read are left out.
    With cfg: under a ruled root only versions its writer made (ROOT_RULES: one-way; a version another PC made there
    before the rule is never taken, on any PC)."""
    found: dict[str, list[dict]] = {}
    for note in peer_notes.values():
        for rel, raw in ((note or {}).get("files") or {}).items():
            try:
                v = _version(raw)
            except (IndexError, TypeError, KeyError):
                continue
            if cfg is not None and (writer := writer_of(cfg, rel)) is not None and v["m"] != writer:
                continue
            found.setdefault(rel, []).append(v)
    return found


def _same(e: dict | None, p: dict) -> bool:
    return e is not None and e["del"] == p["del"] and (p["del"] or e["h"] == p["h"])


def _newest_wanted(state: dict, rel: str, versions: list[dict], merge: bool) -> dict | None:
    """The version of rel this PC should take, or None. Every other PC's version with this PC's content is first
    folded into this PC's (merge: one version, every PC's changes included); of the rest, the newest that is newer
    than this PC's. The same answer on every PC, whatever order the notes are read in."""
    e = state["files"].get(rel)
    for p in versions:
        if merge and _same(e, p):
            e["vv"] = _merge(e["vv"], p["vv"])
            if _key(p) > _key(e):
                e.update(t=p["t"], m=p["m"])
    best = None
    for p in versions:
        if _same(e, p) or (e is None and p["del"]) or (e is not None and not _newer(p, e)):
            continue
        if best is None or _newer(p, best):
            best = p
    return best


def _staged(cfg: Settings, rel: str, p: dict) -> Path | None:
    """The copy of version p in an outbox here: the outbox of the PC that made it first, then the others'."""
    order = [p["m"], *(m for m in MACHINES if m != p["m"])]
    for m in order:
        if m == cfg.machine or m not in MACHINES:
            continue
        staged = cfg.outbox(m) / rel
        try:
            if staged.is_file() and hash_file(staged) == p["h"]:
                return staged
        except OSError:
            continue
    return None


def import_from_peers(cfg: Settings, state: dict, peer_notes: dict[str, dict | None], frozen_repos: set[str],
                      allow_deletes: bool, now: float, checkpoint: Callable[[], None] | None = None) -> ImportResult:
    """checkpoint: called after each file written (taken or deleted) and recorded in the state (Checkpoint)."""
    res = ImportResult()
    entries, unstable = state["files"], set(state["unstable"])
    held_local = state.setdefault("held_local", {})
    candidates = []
    managed = _managed_folders(cfg)
    held_by_syncthing, excluded = 0, []
    for rel, versions in _peer_versions(peer_notes, cfg).items():
        if not _safe_rel(cfg, rel):
            res.skipped.append(f"{rel!r}: not inside a synced folder on this PC, ignored")
            continue
        if _not_data(cfg, rel):  # this PC's own rules say it is not data (an older tool elsewhere may still send it)
            excluded.append(rel)
            continue
        if managed and _under(cfg.home / rel, managed):
            held_by_syncthing += 1  # Syncthing brings it straight from its own writer (the VPS for settlements)
            continue
        if p := _newest_wanted(state, rel, versions, merge=True):
            candidates.append((rel, p, entries.get(rel)))
    if held_by_syncthing:
        res.skipped.append(f"{held_by_syncthing} files in folders this PC's Syncthing gets directly from their source")
    if excluded:
        res.skipped.append(f"{len(excluded)} files the other PCs list that this PC does not sync (temporary, secret "
                           f"or excluded), ignored: e.g. {sorted(excluded)[0]}")
    allowed = _ignored_here(cfg, [rel for rel, _, _ in candidates])
    takes, deletes = [], []
    for rel, p, e in candidates:
        repo = _repo_of(cfg, rel)
        if repo in frozen_repos:
            res.skipped.append(f"{rel}: held while a daily task runs here")
            continue
        if rel in unstable:
            res.skipped.append(f"{rel}: changing here right now")
            continue
        if repo and rel not in allowed:
            res.skipped.append(f"{rel}: tracked by Git on this PC, left to Git")
            continue
        # a clash: this PC's copy holds a change of its own that the incoming version was not made from (or a local
        # change under a root this PC does not write, held_local: never sent, so the writer's version wins)
        clash = (e is not None and not e["del"] and e["vv"].get(cfg.machine, 0.0) > p["vv"].get(cfg.machine, 0.0)
                 ) or rel in held_local
        if p["del"]:
            deletes.append((rel, p, clash))
            continue
        staged = _staged(cfg, rel, p)
        if staged is None:
            res.waiting += 1
            continue
        if is_sqlite(staged) and sqlite_open(cfg.home / rel):
            res.skipped.append(f"{rel}: database open on this PC")
            continue
        takes.append((rel, p, clash, staged))
    live = sum(1 for e in entries.values() if not e["del"])
    day = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    record = state.get("deleted_today") or {}
    done_today = int(record.get("n") or 0) if record.get("day") == day else 0
    day_limit = int(max(BRAKE_DAY_MIN, BRAKE_DAY_FRACTION * live))
    held: list = []
    if deletes and not allow_deletes:
        if len(deletes) > max(BRAKE_MIN, BRAKE_FRACTION * live):  # one run's brake
            held, res.held_deletes, deletes = deletes, len(deletes), []
        elif done_today + len(deletes) > day_limit:  # the day's: many small batches add up
            held, res.held_deletes, res.held_today, res.day_limit = deletes, len(deletes), done_today, day_limit
            deletes = []
    state["held_deletions"] = sorted(rel for rel, _, _ in held)  # the launcher names them (older tools keep it)
    res.held_from = sorted({p["m"] for _, p, _ in held})
    for rel, p, clash, staged in takes:
        if _changed_since_scan(cfg, rel, entries.get(rel), held_local.get(rel)):
            res.skipped.append(f"{rel}: changed on this PC during this run, next run decides")
            continue
        try:
            backup = _replace(cfg, rel, staged, now, keep_old=clash)
        except OSError as err:
            res.skipped.append(f"{rel}: could not write, in use? ({err.strerror or err})")
            continue
        st = (cfg.home / rel).stat()
        entries[rel] = {"h": p["h"], "t": p["t"], "m": p["m"], "vv": dict(p["vv"]), "del": False,
                        "size": st.st_size, "mt": st.st_mtime_ns}
        held_local.pop(rel, None)
        res.taken += 1
        if clash:
            _record_clash(state, res, rel, p, backup, now)
        if checkpoint:
            checkpoint()
    for rel, p, clash in deletes:
        if _changed_since_scan(cfg, rel, entries.get(rel), held_local.get(rel)):
            res.skipped.append(f"{rel}: changed on this PC during this run, next run decides")
            continue
        try:
            backup = _replace(cfg, rel, None, now, keep_old=True)
        except OSError as err:
            res.skipped.append(f"{rel}: could not delete, in use? ({err.strerror or err})")
            continue
        entries[rel] = {"h": None, "t": p["t"], "m": p["m"], "vv": dict(p["vv"]), "del": True, "size": 0, "mt": 0}
        held_local.pop(rel, None)
        res.deleted += 1
        state["deleted_today"] = {"day": day, "n": done_today + res.deleted}  # a saved state counts it too
        if clash:
            _record_clash(state, res, rel, p, backup, now)
        if checkpoint:
            checkpoint()
    state["deleted_today"] = {"day": day, "n": done_today + res.deleted}  # older tools keep the key as it is
    return res


def pending_from_peers(cfg: Settings, state: dict, peer_notes: dict[str, dict | None],
                       repos: set[str]) -> list[tuple[str, dict]]:
    """(path, the version to take) for each path in `repos` whose newer version (or deletion) another PC's note lists
    and this PC has not taken yet: the import's own rules, minus what it would never take (outside the synced
    folders, excluded here, delivered by this PC's own Syncthing folders, tracked by Git here). The version's "m" is
    the PC that made it. Read only (no merge into this PC's state). For the launcher, before a daily task starts."""
    managed, found = _managed_folders(cfg), []
    for rel, versions in _peer_versions(peer_notes, cfg).items():
        if _repo_of(cfg, rel) not in repos or not _safe_rel(cfg, rel) or _not_data(cfg, rel):
            continue
        if managed and _under(cfg.home / rel, managed):
            continue
        if p := _newest_wanted(state, rel, versions, merge=False):
            found.append((rel, p))
    allowed = _ignored_here(cfg, [rel for rel, _ in found])
    return sorted(((rel, p) for rel, p in found if rel in allowed), key=lambda item: item[0])


def _record_clash(state: dict, res: ImportResult, rel: str, p: dict, backup: Path | None, now: float) -> None:
    what = "deleted" if p["del"] else "changed"
    res.clashes.append(f"{rel}: changed here and on the {p['m']}; {p['m']}'s {what} version kept, this PC's copy in "
                       f"{backup}")
    state["clashes"].append({"path": rel, "when": now, "kept": p["m"], "backup": str(backup) if backup else None})


# ----------------------------------------------------------------- this PC's outbox
def _outbox_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        if Path(dirpath) == root:
            dirnames[:] = [d for d in dirnames if d not in OUTBOX_OWN]
        for name in filenames:
            path = Path(dirpath) / name
            rel = path.relative_to(root).as_posix()
            if rel.split("/")[0] not in OUTBOX_OWN:
                yield rel, path


def _lacks(peer_files: dict, rel: str, e: dict) -> bool:
    """The other PC (its note's files) has neither this content of rel nor a newer version."""
    raw = peer_files.get(rel)
    if raw is None:
        return True
    try:
        p = _version(raw)
    except (IndexError, TypeError, KeyError):
        return True
    return not ((not p["del"] and p["h"] == e["h"]) or _newer(p, e))


def refresh_outbox(cfg: Settings, state: dict, peer_notes: dict[str, dict | None], now: float | None = None) -> int:
    """Keep exactly the versions this PC should send that at least one other PC lacks; remove the rest once every
    other PC has them. This PC sends its own changes (the version's "m" is this PC). A version made elsewhere waits
    in its own PC's outbox, which Syncthing passes on through every PC holding a copy, so nothing is sent twice or
    bounces back; only when that PC's sync has been quiet for RELAY_AFTER_H (off, travelling) does this PC send it
    too (with `now`), so a PC that lacks it (a new one, one that lost a file) is not left waiting.
    A PC that wrote a note before but cannot be read this run (a newer tool, its note missing) is treated as the
    two-PC tool treated the other PC then: nothing new is sent for it and nothing already on its way is thrown
    away. With no readable note at all the outbox is left as it is."""
    readable, unknown = joined_peers(state, peer_notes, now)
    if not readable:
        return 0
    peer_files = [n.get("files") or {} for n in readable.values()]
    quiet: dict[str, bool] = {}

    def sends(maker: str) -> bool:
        if maker == cfg.machine:
            return True
        if now is None:
            return False
        if maker not in quiet:
            # its note, or when that cannot be read (a newer tool during an upgrade) its heartbeat alone: a PC that
            # is running is never taken for a quiet one (review, 21 Nov 2026)
            note = readable.get(maker)
            try:
                seen = max(float((note or {}).get("written") or 0.0), float(read_alive(cfg, maker) or 0.0))
            except (TypeError, ValueError):
                seen = 0.0
            quiet[maker] = now - seen > RELAY_AFTER_H * 3600
        return quiet[maker]

    unstable, held_local = set(state["unstable"]), state.get("held_local") or {}
    wanted: dict[str, dict] = {}
    for rel, e in state["files"].items():
        if e["del"] or rel in unstable or not sends(e["m"]):
            continue
        if one_way(cfg, rel) and (e["m"] == cfg.machine or rel in held_local):
            continue  # under a root another PC writes: a version of this PC's own (made before the rule) is never sent
        if not any(_lacks(files, rel, e) for files in peer_files):
            continue
        src = cfg.home / rel
        if is_sqlite(src) and sqlite_open(src):
            continue
        wanted[rel] = e
    root, record, written = cfg.own_outbox, state["outbox"], 0
    for rel, e in wanted.items():
        dst, src = root / rel, cfg.home / rel
        try:
            if dst.is_file() and (record.get(rel) == e["h"] or hash_file(dst) == e["h"]):
                record[rel] = e["h"]
                continue
            _copy_atomic(src, dst)
            st = src.stat()
            if st.st_size != e["size"] or st.st_mtime_ns != e["mt"] or hash_file(dst) != e["h"]:
                _unlink(dst)  # changed while it was copied: next run
                record.pop(rel, None)
                continue
        except OSError:
            continue
        record[rel] = e["h"]
        written += 1
    if unknown:  # a PC that cannot be read now may still need what is on its way: keep it
        return written
    if root.exists():
        for rel, path in list(_outbox_files(root)):
            if rel not in wanted:
                _unlink(path)
        for dirpath, _dirs, _files in sorted(os.walk(root), key=lambda w: -len(w[0])):
            d = Path(dirpath)
            if d != root and d.relative_to(root).parts[0] not in OUTBOX_OWN and not any(d.iterdir()):
                d.rmdir()
    for rel in list(record):
        if rel not in wanted:
            record.pop(rel)
    return written


# ----------------------------------------------------------------- one-off: deletions made before the sync existed
def adopt_peer_deletions(cfg: Settings, state: dict, peer: str, peer_note: dict, baseline: set[str], now: float,
                         apply: bool) -> list[str]:
    """Files this PC has that were in the shared starting point (`baseline`: the trip's 28 Oct data zip and what the
    trip sync copied over) but that `peer` (the desktop or the laptop) no longer has: it deleted them before this
    tool recorded deletions. With apply, each is moved to the backup folder and recorded as deleted by `peer`, so
    neither PC brings it back. Returns the paths (all of them on a dry run)."""
    peer_files = peer_note.get("files") or {}
    paths = sorted(rel for rel, e in state["files"].items()
                   if not e["del"] and rel not in peer_files and rel in baseline)
    if not apply:
        return paths
    done = []
    for rel in paths:
        try:
            _replace(cfg, rel, None, now, keep_old=True)
        except OSError:
            continue
        state["files"][rel] = {"h": None, "t": now, "m": peer, "vv": {peer: now}, "del": True,
                               "size": 0, "mt": 0}
        done.append(rel)
    save_state(cfg, state)
    return done


def trip_baseline(cfg: Settings) -> set[str]:
    """The data both PCs had in common before this tool: the 28 Oct fingerprint list and the trip sync's imports."""
    import csv

    paths: set[str] = set()
    for f in (cfg.home / "trip_transfer" / "data_fingerprints.csv",
              cfg.home / "Downloads" / "trip_transfer" / "data_fingerprints.csv"):
        if f.exists():
            with f.open(encoding="utf-8") as fh:
                paths |= {r["path_under_C_Users_User"].replace("\\", "/") for r in csv.DictReader(fh)}
            break
    try:
        paths |= set(json.loads((cfg.home / "TripSync_logs" / "imported.json").read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    return paths


# ----------------------------------------------------------------- one data run
def _prune(cfg: Settings, state: dict, now: float) -> None:
    state["clashes"] = [c for c in state["clashes"] if now - c["when"] < CLASH_KEEP_DAYS * 86400]
    backups = cfg.sync_dir / "backup"
    if backups.exists():
        for day in backups.iterdir():
            try:
                age = now - datetime.strptime(day.name, "%Y-%m-%d").timestamp()
            except ValueError:
                continue
            if age > (BACKUP_DAYS + 1) * 86400:
                shutil.rmtree(day, ignore_errors=True)


def sync_data(cfg: Settings, state: dict, peer_notes: dict[str, dict | None], now: float,
              frozen_repos: set[str] = frozenset(), allow_deletes: bool = False,
              note_extra: dict | None = None) -> ImportResult:
    """Scan, import the other PCs' newer versions, refresh this PC's outbox, then write the note (files first, then
    the note that names them) and the state. A long import also saves the state as it goes (Checkpoint). peer_notes:
    every other PC's note (read_peer_notes; None for one not there yet or not to be followed)."""
    seen = peers_seen(state)
    for machine, note in peer_notes.items():
        if note is not None:
            seen[machine] = now  # when each other PC's note was last readable here (joined_peers, forgotten)
    state["peers_seen"] = seen
    scan(cfg, state, now, set(frozen_repos), peer_notes)
    res = import_from_peers(cfg, state, peer_notes, set(frozen_repos), allow_deletes, now, Checkpoint(cfg, state))
    res.skipped = [*state["errors"], *res.skipped]
    res.exported = refresh_outbox(cfg, state, peer_notes, now)
    _prune(cfg, state, now)
    note = make_note(cfg, state, now, note_extra)
    if not _same_note(read_note(cfg, cfg.machine), note):  # the note is large: Syncthing sends it only on change
        write_note(cfg, note)
    _write_json(_alive_path(cfg, cfg.machine), {"written": now})
    save_state(cfg, state)
    if any(rule.get("writer") == cfg.machine for rule in cfg.root_rules.values()):
        # the writer's holdings of its roots (clean-root on the other PCs removes only what it holds byte for byte)
        from .clean_root import publish_holdings

        try:
            res.skipped += publish_holdings(cfg, now)[:5]
        except Exception as err:  # noqa: BLE001 - the manifest never fails a sync run (review, 15 Dec 2026)
            why = err.strerror if isinstance(err, OSError) and err.strerror else err
            res.skipped.append(f"the holdings manifest: could not write ({why}); next run tries again")
    return res
