# MarcoSynegy: desktop only (15 Dec 2026)

## Decision (Stephen, 15 Dec 2026)
"stop syncing for anything from Macro Synergy folder as the desktop PC is working on it, and make sure you remove
those folders on the VPS and the laptop ... keep the daily cycle or any related files untouched ... only desktop
working on it."

The desktop is the only PC that downloads, builds or writes under `MarcoSynegy`. The laptop and the VPS keep only
what Trend's daily cycle reads from it; everything else there is removed. Every other root and repo (Trend, IBKR,
launcher, FXMGT, ...) syncs exactly as before.

## What the daily cycle reads from `%USERPROFILE%\MarcoSynegy` (Trend `tools/v1_engine.py`)
The VPS's v1 engine runs from its own copy `C:\V1Engine\User\MarcoSynegy` (never touched by MachineSync). Each day it
compares that copy's code with the synced folder's code (`code_files(SYNCED_MS)`: `CODE_DIRS = ("shadow", "analysis")`,
`CODE_SUFFIXES = {.py .json .yaml .yml .toml .cfg}`, skipping `__pycache__` and `.git`), and `--update-code` /
`--install` take code from it. So these files stay synced to every PC: the code files of `MarcoSynegy/shadow/**` and
`MarcoSynegy/analysis/**` with those suffixes. Nothing else under MarcoSynegy is read by the daily cycle (Start of
Day reads the legs from Trend's own `data/indicators/v1`; the engine's venv is the copy's, not the synced folder's).

## Rules (one central table in settings.py)
```
ROOT_RULES = {
    "MarcoSynegy": {
        "writer": "desktop",                       # the only PC whose changes under this root are sent
        "share": {                                 # the only files sent to other PCs (prefix -> name patterns)
            "shadow/": ["*.py", "*.json", "*.yaml", "*.yml", "*.toml", "*.cfg"],
            "analysis/": ["*.py", "*.json", "*.yaml", "*.yml", "*.toml", "*.cfg"],
        },
    },
}
```
A root with no entry behaves as today. Later (Meridian publishing, ~Feb) adding `"data/meridian/published/": ["*"]`
to `share` is the whole change.

1. **Sync set.** Under a ruled root, a file is sync data only if it matches `share` (and the usual skip rules).
   Everything else under the root is not data for the sync on any PC: it leaves the state without a deletion (same
   path as a newly skipped folder, `data_sync.scan`), so no PC ever sends a deletion for it.
2. **One-way.** On a PC that is not the root's `writer`, local changes to shared files are never exported (no new
   version, nothing staged in its outbox); incoming versions from the writer are still imported. A local change that
   is overwritten is backed up as clashes are today. Status shows a line when such local changes exist.
3. **Vault.** On the writer (desktop) the vault still keeps the WHOLE root (raw files, staging, research data, notes):
   everything the old rules called data. The vault's file set must not shrink because of these rules.
4. **Holdings manifest.** The writer publishes, each run (or when changed), a manifest of every file it holds under
   the root by the old data rules: path -> (size, hash with the same hash function the sync uses) in its outbox
   `_state/` (gzip JSON), with a timestamp. Secrets never appear in it (they are not data).
5. **Cleanup command** `python -m machine_sync clean-root MarcoSynegy [--apply]`, refused on the writer. Dry run by
   default: prints counts and bytes per top-level folder, nothing deleted. With `--apply` on a non-writer PC:
   - Refuses unless the writer's manifest is present and less than 48 h old, and this PC's running tool has the rules.
   - Deletes a file only when the writer's manifest holds the same path with the same size and hash (the desktop
     has it). Files that differ or that the desktop does not have are KEPT and listed (path, size) in a report file
     `MachineSync/clean_root_<root>_<date>.txt`; nothing is ever sent anywhere.
   - Never touches shared files (rule `share`), secret files (SECRET_FILE: JPMQS.txt, .env, keys) or anything
     outside the root.
   - Regenerable folders are removed outright: `.venv`, `__pycache__`, `.pytest_cache`, `*.egg-info`.
   - A nested Git repo (a folder holding `.git`): removed whole only if `git status --porcelain` is empty, no
     stash, and `git log --branches --not --remotes` is empty (everything pushed). Otherwise kept and listed.
   - Removes folders left empty. Prints a summary (files and GB removed, kept and why).
   - Never runs while a sync run holds the run lock (take the same lock).
6. **Ordering safety.** Because of rule 1, after the update no PC treats these paths as data, so deletions made by
   `clean-root` (or by hand) are never propagated. `clean-root` must check the rule is active in this process.

## Not in scope
Deleting anything on the desktop; Trend, IBKR or the V1Engine copy; machine.txt (location and format unchanged).
