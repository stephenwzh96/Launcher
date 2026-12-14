"""python -m machine_sync run [--allow-deletes] [--update-frozen] | status | selftest | install --machine NAME |
clean-root ROOT [--apply] | vault init|status|backup|verify|list|restore|restore-git|check-manifest"""
from __future__ import annotations

import argparse
import importlib
import sys

from .settings import MACHINES, Settings

MODULES = ("settings", "gitops", "code_sync", "data_files", "data_sync", "procs", "daily", "claims", "status",
           "selfupdate", "install", "runlock", "runner", "startcheck", "vault", "vault_backup", "clean_root")


def selftest() -> int:
    """Every module imports, and the core decisions give the right answers on made-up data (the self-update runs
    this on a new copy before installing it: an exception refuses the update)."""
    for name in MODULES:
        importlib.import_module(f"{__package__ or 'machine_sync'}.{name}")
    _dry_run()
    return 0


def _dry_run() -> None:
    """Three made-up PCs in a temporary folder (no network, no Git, no real path): a file made on the laptop reaches
    the desktop and the VPS, and only the laptop stages it; then the rules the runs rely on, one example each.
    Raises when one is wrong."""
    import os
    import shutil
    import tempfile
    import time
    from pathlib import Path

    from .daily import running_tasks
    from .data_files import skipped
    from .data_sync import _newer, load_state, read_peer_notes, sync_data
    from .procs import Proc

    # a file still held for a moment (antivirus, the search indexer) must not fail the self-test, so the update
    with tempfile.TemporaryDirectory(prefix="msync-selftest-", ignore_cleanup_errors=True) as tmp:
        pcs = {m: Settings(home=Path(tmp) / m, machine=m, repos=(), plain_roots={"Data": []}) for m in MACHINES}
        made = pcs["laptop"].home / "Data" / "a.csv"
        made.parent.mkdir(parents=True)
        made.write_text("1")
        now = time.time() + 1000
        os.utime(made, (now - 600, now - 600))
        for _ in range(2):
            for cfg in pcs.values():
                now += 61
                sync_data(cfg, load_state(cfg), read_peer_notes(cfg), now)
                for other in pcs.values():  # Syncthing: this PC's outbox, as every other PC sees it
                    if other is not cfg:
                        mirror = other.home / cfg.own_outbox.name
                        shutil.rmtree(mirror, ignore_errors=True)
                        shutil.copytree(cfg.own_outbox, mirror)
        for m in ("desktop", "vps"):
            arrived = pcs[m].home / "Data" / "a.csv"
            if not arrived.is_file() or arrived.read_text() != "1":
                raise AssertionError(f"selftest: a new file did not reach the {m}")
            if (pcs[m].own_outbox / "Data" / "a.csv").exists():
                raise AssertionError(f"selftest: the {m} staged a file it did not make")
        from .vault import init_vault
        from .vault_backup import backup

        vault = init_vault(Path(tmp) / "drive", pack_target=1 << 20, min_free=0)  # a temp folder as the vault's drive
        res = backup(pcs["laptop"], vault, now=now)
        restored = Path(tmp) / "restored"
        if not res.snapshot or not vault.restore(vault.latest("laptop"), "Data", restored).ok \
                or (restored / "Data" / "a.csv").read_text() != "1":
            raise AssertionError(f"selftest: a vault backup and restore ({res.error})")
    made_from = {"t": 100.0, "m": "laptop", "vv": {"laptop": 100.0}}
    later = {"t": 50.0, "m": "desktop", "vv": {"laptop": 100.0, "desktop": 50.0}}  # made from it, on a slower clock
    if not _newer(later, made_from) or _newer(made_from, later):
        raise AssertionError("selftest: which version is newer")
    if not skipped("Trend/live/.staging/x.json") or skipped("Trend/data/x.csv"):
        raise AssertionError("selftest: what counts as data")
    from .data_files import not_shared
    from .settings import ROOT_RULES

    if not not_shared(ROOT_RULES, "MarcoSynegy/data/x.csv") or not_shared(ROOT_RULES, "MarcoSynegy/shadow/a.py") \
            or not_shared(ROOT_RULES, "Trend/data/x.csv"):
        raise AssertionError("selftest: what a ruled root shares (ROOT_RULES)")
    task = {"id": "sod", "cmd": ["python.exe", "C:/x/tools/daily_cycle.py"]}
    if running_tasks([task], [Proc(1, None, "python tools/daily_cycle.py")]) != {"sod"}:
        raise AssertionError("selftest: a running daily task")


def _say(text: str) -> None:
    if sys.stdout:  # pythonw has no console
        print(text)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="machine_sync")
    sub = p.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="one sync run")
    run.add_argument("--allow-deletes", action="store_true", help="let a large batch of deletions through")
    run.add_argument("--update-frozen", action="store_true", help="update code kept for today's daily run")
    sub.add_parser("status", help="print the last status")
    sub.add_parser("selftest")
    adopt = sub.add_parser("adopt-deletions", help="one-off (desktop and laptop): delete here (to backup) the shared "
                                                   "files the other PC deleted before this tool existed; dry run "
                                                   "without --apply")
    adopt.add_argument("--apply", action="store_true")
    clean = sub.add_parser("clean-root", help="on a PC that is not a ruled root's writer (ROOT_RULES): remove what "
                                              "the writer holds byte for byte; dry run without --apply")
    clean.add_argument("root")
    clean.add_argument("--apply", action="store_true")
    ins = sub.add_parser("install", help="install on this PC and register the task")
    ins.add_argument("--machine", required=True, choices=MACHINES)
    ins.add_argument("--no-register", action="store_true")
    try:  # the vault's commands; a fault in its code must never stop the sync's own commands
        from .vault_backup import add_parser as add_vault_parser

        add_vault_parser(sub)
    except Exception:  # noqa: BLE001 - selftest still imports it and refuses an update that breaks it
        pass
    a = p.parse_args(argv)
    if a.cmd == "selftest":
        return selftest()
    if a.cmd == "install":
        from .install import install

        for line in install(Settings.real(a.machine), register=not a.no_register):
            _say(line)
        return 0
    cfg = Settings.real()
    if a.cmd == "vault":
        from .vault_backup import vault_main

        return vault_main(a, cfg, _say)
    if a.cmd == "adopt-deletions":
        import time
        from collections import Counter

        from . import runlock
        from .data_sync import adopt_peer_deletions, load_state, read_note, trip_baseline

        if cfg.machine not in ("desktop", "laptop"):
            _say("adopt-deletions is the trip's one-off between the desktop and the laptop: nothing to do here")
            return 1
        peer = "laptop" if cfg.machine == "desktop" else "desktop"
        peer_note = read_note(cfg, peer)
        if peer_note is None:
            _say(f"no note from the {peer} yet: nothing to compare")
            return 1
        if not runlock.acquire(cfg.sync_dir, wait_s=120):
            _say("a sync run is in progress; try again in a minute")
            return 1
        try:
            paths = adopt_peer_deletions(cfg, load_state(cfg), peer, peer_note, trip_baseline(cfg), time.time(),
                                         a.apply)
        finally:
            runlock.release(cfg.sync_dir)
        for folder, n in Counter("/".join(p.split("/")[:4]) for p in paths).most_common():
            _say(f"{n:5}  {folder}")
        _say(f"{len(paths)} files {'moved to ' + str(cfg.sync_dir / 'backup') if a.apply else 'would be moved (dry run)'}")
        return 0
    if a.cmd == "clean-root":
        from . import runlock
        from .clean_root import clean_root

        if not runlock.acquire(cfg.sync_dir, wait_s=120):
            _say("a sync run is in progress; try again in a minute")
            return 1
        try:
            code, lines = clean_root(cfg, a.root, a.apply)
        finally:
            runlock.release(cfg.sync_dir)
        for line in lines:
            _say(line)
        return code
    if a.cmd == "status":
        _say((cfg.sync_dir / "sync_status.txt").read_text(encoding="utf-8"))
        return 0
    from .runner import run_once

    _say(run_once(cfg, allow_deletes=a.allow_deletes, update_frozen=a.update_frozen))
    return 0


if __name__ == "__main__":
    sys.exit(main())
