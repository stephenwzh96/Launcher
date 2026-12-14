"""Where everything lives. Every path the tool touches comes from a Settings, so tests run the PCs in temp folders."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# Every machine that may run the sync (three-machine design, 20 Nov 2026). A machine that has never written a note is
# not yet part of the sync: the others neither wait for it nor stage files for it (data_sync.joined_peers).
MACHINES = ("desktop", "laptop", "vps")
ALWAYS_ON = ("vps",)  # its sync runs every few minutes whatever it does: a recent sync says nothing about a daily run
FORGET_AFTER_DAYS = 30  # a PC whose note has been missing (or unreadable) this long is no longer waited for
DEFAULT_REPOS = (
    "Marco/Australia-Rates", "Marco/CB Pricer", "Marco/Curve", "Marco/FOMC", "Marco/launcher",
    "IBKR", "Trend", "FXMGT/JPMQFX01_build",
    # a worktree of Trend on feat/macro-v1 (Stephen, 28 Nov 2026: "add this C:\Users\User\Trend_v1 to tailscale sync",
    # "for all 3pcs"). It shares Trend's Git folder; each PC makes it once (git -C Trend worktree add ..\Trend_v1
    # feat/macro-v1) and until then shows it as "not on this PC". No daily task uses it; its only ignored files are a cache
    "Trend_v1",
)
LAUNCHER_REPO = "Marco/launcher"  # tasks.yaml and this tool: on the daily tasks' side of every rule
# folders that are not repos: all data, minus these sub-folders. MarcoSynegy (Stephen, 28 Nov 2026: "also make sure the
# marcosynergy folder also synced"): the Macrosynergy/JPMaQS library, cached data and the shadow legs, about 6 GB; its
# .venv and nested .git folders stay on each PC, and its DataQuery credentials file never leaves it (data_files)
DEFAULT_PLAIN_ROOTS = {"FXMGT": ["JPMQFX01_build"], "MarcoSynegy": []}
# Roots one PC owns (Stephen, 15 Dec 2026: "stop syncing for anything from Macro Synergy folder as the desktop PC is
# working on it ... keep the daily cycle or any related files untouched"; spec 2026-12-15-marcosynegy-desktop-only.md).
# writer: the only PC whose changes under the root are sent; the others take its versions and never send their own.
# share: the only files of the root that are sync data (prefix from the root -> name patterns, any case): the code
# Trend's v1 engine compares and installs from (tools/v1_engine.py: CODE_DIRS shadow/analysis, CODE_SUFFIXES). The
# rest of the root stays on the writer (its vault still keeps all of it) and leaves the sync without a deletion.
# A root with no entry syncs as before. Meridian's published files later: add "data/meridian/published/": ["*"].
CODE_PATTERNS = ["*.py", "*.json", "*.yaml", "*.yml", "*.toml", "*.cfg"]
ROOT_RULES: dict[str, dict] = {
    "MarcoSynegy": {
        "writer": "desktop",
        "share": {"shadow/": CODE_PATTERNS, "analysis/": CODE_PATTERNS},
    },
}
HOLDINGS_EVERY_MIN = 60  # the writer re-lists (and re-hashes what changed in) a ruled root this often: each refresh
# rewrites its holdings manifest with a new checked_utc
HOLDINGS_BUDGET_S = 600  # a refresh stops cleanly after this long (a first pass hashes ~6 GB); the next run goes on
HOLDINGS_CHECKPOINT_FILES, HOLDINGS_CHECKPOINT_S = 2000, 60  # its hash cache is saved this often meanwhile
# clean-root --apply refuses a manifest the writer has not confirmed for this long (review, 15 Dec 2026: a file the
# desktop deleted or moved since may be the last copy)
CLEAN_CHECKED_MAX_H = 3
OUTBOX_NAMES = {"laptop": "TripSync", "desktop": "DesktopSync", "vps": "VpsSync"}  # laptop: the trip sync's folder

INTERVAL_MIN = 5
RELAY_AFTER_H = 6  # a version another PC made is staged here too once that PC's sync has been quiet this long
STABLE_S = 60  # a file changed more recently than this is still being written: not exported or replaced
BRAKE_MIN, BRAKE_FRACTION = 50, 0.02  # more deletions than max(these) in one run are held
BRAKE_DAY_MIN, BRAKE_DAY_FRACTION = 150, 0.05  # ... and more than max(these) in one day (runs added up)
TOMBSTONE_DAYS = 30  # a deletion stays in the note at least this long, and until every other PC's note shows it ...
TOMBSTONE_MAX_DAYS = 90  # ... or this long, whichever comes first
# a long import (a PC catching up on thousands of files) saves state.json this often, so a run stopped halfway keeps
# what it already wrote and the next run takes only the rest
CHECKPOINT_FILES, CHECKPOINT_S = 2000, 300
BACKUP_DAYS = 60  # backups of clashes and deletions (MachineSync\backup\<date>)
CLAIM_KEEP_DAYS = 30
FREEZE_UNTIL_HOUR = 9  # the claim-holding PC's busy repos keep their code until 09:00 the day after the claim

# The vault: an offline, deduplicated, versioned backup on a removable drive (design: 2026-12-13-vault-design.md)
VAULT_DIR = "MachineSyncVault"  # the folder at a drive's root that holds the vault
VAULT_FORMAT = 1
PACK_MAX_OBJECT = 8 << 20  # smaller objects go into ZIP packs; larger ones are plain files under objects/
PACK_TARGET = 256 << 20  # a pack is sealed once it reaches about this size
PACK_DEFLATE_SAVING = 0.10  # a pack member is deflated only when that saves at least this much
VAULT_LOCK_STALE_H = 6  # a vault lock older than this is from a run that died (a pulled drive, a crash)
VAULT_EVERY_H = 24  # the sync starts a backup when a vault is attached and the last one is older than this
VAULT_RETRY_MIN = 30  # ... and no backup was started in the last this many minutes (a budget-stopped run continues)
VAULT_BUDGET_MIN = 20  # the budget of a backup the sync starts
VAULT_WARN_DAYS = 7  # the status warns when no backup has completed for this long
VAULT_VERIFY_DAYS, VAULT_VERIFY_SAMPLE = 7, 2.0  # a completed backup re-reads a 2 % sample once a week
VAULT_KIND = "machine_sync_vault"  # VAULT.json's marker: only a MachineSyncVault folder carrying it is a vault
VAULT_MIN_FREE = 1 << 30  # a run stops (cleanly) rather than leave the vault's drive with less free space than this
VAULT_CHAIN_MAX, VAULT_FULL_DAYS = 30, 30  # a repo's bundles: a full one after 30 increments or 30 days
# Files the vault keeps although the sync leaves them on their PC: path prefix (from home) -> file name patterns.
# Every other rule still applies (skipped folders such as .git/.venv/logs, files still being written), and a secret
# (JPMQS.txt, .env, keys, credentials) is never kept whatever the pattern says.
VAULT_ALSO: dict[str, list[str]] = {
    "MarcoSynegy/fxmgt/docs/theme1/benchmark_evidence/": ["*.log"],  # fetch/request logs cited as evidence
    "MarcoSynegy/data/": ["*.log"],
    "MarcoSynegy/data_staging/": ["*.log"],
}
# Files (from home) whose values a VAULT_ALSO file must not contain: read in memory by each run, never logged or stored
VAULT_SECRET_SOURCES = ("MarcoSynegy/JPMQS.txt",)


def syncthing_folders(home: Path, localappdata: str | Path | None) -> tuple[Path, ...]:
    """Every folder this PC's Syncthing shares (from its config.xml: the desktop's home is TripSync_syncthing, the
    laptop's the default under %LOCALAPPDATA%). The sync never writes into one of these that is not its own outbox:
    such a folder has its own writer (the VPS for IBKR's settlements) and Syncthing delivers it directly."""
    import xml.etree.ElementTree as ET

    candidates = [Path(home) / "TripSync_syncthing" / "config.xml"]
    if localappdata:
        candidates.append(Path(localappdata) / "Syncthing" / "config.xml")
    found: set[Path] = set()
    for cfg in candidates:
        try:
            root = ET.parse(cfg).getroot()
        except (OSError, ET.ParseError):
            continue
        for folder in root.iter("folder"):
            raw = folder.get("path") or ""
            if raw.startswith("~"):
                raw = str(Path(home)) + raw[1:]
            if raw:
                found.add(Path(raw).resolve())
    return tuple(sorted(found))


@dataclass
class Settings:
    home: Path
    machine: str
    repos: tuple[str, ...] = DEFAULT_REPOS
    plain_roots: dict[str, list[str]] = field(default_factory=lambda: dict(DEFAULT_PLAIN_ROOTS))
    root_rules: dict[str, dict] = field(default_factory=lambda: dict(ROOT_RULES))  # see ROOT_RULES
    syncthing_folders: tuple[Path, ...] = ()  # this PC's own Syncthing folders (see syncthing_folders())

    def __post_init__(self) -> None:
        self.home = Path(self.home)
        if self.machine not in MACHINES:
            raise ValueError(f"machine must be one of {MACHINES}, not {self.machine!r}")

    @property
    def peers(self) -> tuple[str, ...]:
        """The other machines, in MACHINES order."""
        return tuple(m for m in MACHINES if m != self.machine)

    @property
    def sync_dir(self) -> Path:
        return self.home / "MachineSync"

    def outbox(self, machine: str) -> Path:
        return self.home / OUTBOX_NAMES[machine]

    @property
    def own_outbox(self) -> Path:
        return self.outbox(self.machine)

    def outboxes(self) -> tuple[Path, ...]:
        """Every machine's outbox as this PC sees it: its own (send-only) and the others' (receive-only)."""
        return tuple(self.outbox(m) for m in MACHINES)

    def note_path(self, machine: str) -> Path:
        return self.outbox(machine) / "_state" / f"{machine}.json"

    def repo_path(self, repo: str) -> Path:
        return self.home / repo

    @classmethod
    def real(cls, machine: str | None = None) -> Settings:
        """This PC: home from USERPROFILE, name from MachineSync\\machine.txt (written by install)."""
        home = Path(os.environ.get("USERPROFILE", r"C:\Users\User"))
        if machine is None:
            machine = (home / "MachineSync" / "machine.txt").read_text(encoding="utf-8").strip()
        return cls(home=home, machine=machine,
                   syncthing_folders=syncthing_folders(home, os.environ.get("LOCALAPPDATA")))
