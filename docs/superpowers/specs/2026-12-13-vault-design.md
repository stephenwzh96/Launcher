# Vault: an offline, deduplicated, versioned backup for MachineSync (design, 13 Dec 2026)

Stephen, 13 Dec 2026, after connecting a 1 TB USB drive (D:, "PSSD", exFAT, 256 KB clusters): "design this backup
function holistically so easy to maintain and robust ... not only for this issue ... helps the system run smoothly
in the future or more efficient use of disk space".

## What it is for

1. **One backup of everything the sync already knows about**: every data file in the sync's data set (the repos'
   Git-ignored files and the plain roots such as MarcoSynegy, ~96,700 files, 39.6 GB on 13 Dec) plus every local Git
   repo's full history (fxmgt and others hold local-only commits that are never pushed).
2. **Raw history kept by construction** (keep-raw-history rule): every run is a dated snapshot; a file a job later
   overwrites or deletes keeps its old versions in the vault.
3. **Space**: content seen twice is stored once (39.6 GB of files is 22.4 GB of distinct content: the theme-1
   evidence copies, repeated vintages, the three PCs' shared data). Small files are packed and compressed, so the
   drive's 256 KB clusters do not waste ~8 GB on 45,000 small objects.
4. **Proof**: any file, folder or snapshot can be verified by sha256 and restored; D15's evidence MANIFEST can be
   checked against the vault without copying anything back.
5. **Later, freeing C:** (not built now): the same store is what a future "evict cold data" step would rely on.
   Evicting needs Stephen's OK per folder and a sync change (an evicted file must not become a deletion the other
   PCs adopt), so it is a separate step, see the end.

It is not a second sync: it never writes into the PC's folders except on an explicit `restore`.

## Why content-addressed, packed, standard formats

- **Content-addressed** (sha256 of the bytes): dedupe across paths, PCs and time for free; a file is identified by
  what it is, so restores and checks need no trust in paths or dates. Object names are short, so the vault never
  meets Windows' 260-character path limit (the CBI pages hit it in the scratch rehearsal on 12 Dec).
- **Small objects in ZIP packs**: objects under `PACK_MAX_OBJECT` (8 MB) go into ZIP files (`packs/<id>.zip`, closed
  near `PACK_TARGET` 256 MB). ZIP is a standard format any tool opens, carries a CRC per member, and lets each member
  be stored or deflated: deflated when that saves at least 10 % (CSV, HTML, JSON), stored otherwise (PDF, parquet,
  xlsx, zip). Member name = the object's sha256.
- **Large objects as plain files** (`objects/<sha[:2]>/<sha>`), stored as is.
- **Snapshots** are gzipped JSON (`snapshots/<machine>/<YYYY-MM-DDTHHMMSSZ>.json.gz`, the name in **UTC** so the
  newest sorts last wherever the PC travels; names without the Z, from the first build, are read as local time):
  path -> [sha256, size, mtime_ns] for every file, plus a `git` section per repo (its bundle chain, see below). A
  snapshot is written only when something changed since the last one, and last, after every object it names is
  safely in the vault. A full listing is 5-8 MB gzipped (~97k files): daily per PC, a few GB a year.
- **Git history as bundle chains** (review I-6, 13 Dec): per Git folder (a repo and its worktrees, e.g. Trend and
  Trend_v1, share one chain), a bundle is made only when its refs changed: the first one full, each later one an
  increment holding only what the previous tips lack (`git bundle create ... --not <previous tips>`); a new full
  bundle after 30 links or 30 days. The snapshot records the chain ([sha256, size] in order), the refs' tips, what
  each folder has checked out (each worktree its own: Trend on main, Trend_v1 on feat/macro-v1; a detached HEAD as
  its commit sha) and when the chain's full bundle was made. Bundled refs exclude `refs/stash` (a `git stash -a`
  holds ignored files such as .env and JPMQS.txt), `refs/original/*` (filter-branch's copies of purged history) and
  `refs/remotes/*` (GitHub's copy, moved by every fetch); the refs signature that decides "changed" uses the same
  filter, so a stash or a fetch alone makes no bundle. Bundles are staged in the vault's own `tmp\` folder, never on
  C:. `vault restore-git REPO --to DIR` rebuilds the repo (fetch each bundle in order, set every ref to its tip,
  check out the branch, or `checkout --detach <sha>` for a detached HEAD). The commits detached HEADs are on go into
  the bundles too (review V-2), so a commit no branch reaches is kept: as plain objects, and named `HEAD` in the
  bundle (made from the worktree that has it checked out) when it is the only thing new, since a bundle needs one
  named ref. No ref is added to the PC's repo, and restore leaves no ref of the vault's own behind (its temporary
  `refs/vault-restore/*` refs are deleted). A snapshot made before this has no detached commits; restore then falls
  back to the first branch when the commit is missing. Uncommitted files in a repo that are neither ignored nor committed are in neither the data
  set nor the bundles (by design: the data set is the ignored files).
- **SQLite databases** (by their header, e.g. Curve's sfrcurve.db with a live WAL) are stored as a consistent copy
  made with SQLite's own backup API into the vault's `tmp\`; the copy is what is stored. The source is opened
  read-only and the database and its -wal/-journal are never written: with a -wal or -journal beside it the open
  is `mode=ro`, and SQLite may then create or touch the `-shm` beside it (not data: the sync skips it); with
  neither, `immutable=1`, nothing beside it is touched, and the copy counts only if the database did not change while
  it was read. There is no read-write fallback.
  The hash cache also keys on the -wal/-journal file's size and time, so a database whose WAL alone changed is copied
  again. If the copy fails, the previous snapshot's entry is kept.

## Layout on the drive

```
D:\MachineSyncVault\
  VAULT.json            vault id, format version, created, and the marker "kind": "machine_sync_vault"
  README.txt            what this is and how to restore by hand (unzip, fetch a bundle chain)
  packs\<id>.zip        sealed packs only (written as <id>.zip.tmp, renamed when complete, then read back)
  objects\ab\<sha256>   large objects
  *.bad                 a pack or object found damaged: set aside (kept, never deleted, never used)
  tmp\                  a run's work files (staged bundles, SQLite copies); emptied by the next run
  snapshots\<machine>\<UTC stamp>Z.json.gz
  index\packs.json      cache: sha256 -> pack id (rebuilt from the ZIPs' central directories if missing or stale)
  lock                  one writer at a time (machine, pid, started); stale after 6 h
  log.txt               one line per run
```

## Finding the vault

Any drive letter whose root holds `MachineSyncVault\VAULT.json` with the vault marker. Only a folder named
MachineSyncVault is ever a vault (a stray VAULT.json at a drive's root is ignored), and nothing outside it is ever
written or deleted. A PC remembers the vault id it last used
(`MachineSync\vault.json`: id, last backup, last verify); a different vault id on the drive is a different vault
(fine: each is complete on its own).

## A backup run (`python -m machine_sync vault backup [--budget-min N]`)

1. Find the vault; take its lock (refuse if held and fresh).
2. List the data set with the sync's own rules (`data_files`), so the vault and the sync agree on what is data and
   secrets (JPMQS.txt, .env, keys) never reach the drive. Skip files changed in the last `STABLE_S` (being written).
   Plus `VAULT_ALSO` (settings): files the vault keeps although the sync skips them, as {path prefix from home: [name
   patterns]}; it starts with `*.log` under `MarcoSynegy/fxmgt/docs/theme1/benchmark_evidence/` (fetch/request logs
   cited as evidence), `MarcoSynegy/data/` and `MarcoSynegy/data_staging/`. A match still passes every other rule
   (skipped folders such as .git, .venv and logs; files still being written, locks and SQLite side files), and a
   secret (JPMQS.txt, .env, keys, credentials, tokens) is never kept whatever the patterns say; one list of secret
   names (`SECRET_NAMES`) serves the sync's skip rule and this check, and `config/local.yaml` stays out too.
   **Content check** (review V-1): a file kept only through `VAULT_ALSO` is read and checked before it is stored,
   and refused (the previous snapshot's version kept, the run line saying "refused: possible secret in <path>",
   never the value) when it holds any value from this PC's `JPMQS.txt` (`VAULT_SECRET_SOURCES`: values after `=` or
   `:`, or bare lines, of 12+ characters with no spaces and not URLs; read in memory by each run, never logged,
   printed or stored; a missing or unreadable file only skips this part), an unredacted key-like parameter
   (`api_key|apikey|access_token|client_secret|token|secret|password|key` then `=` or `:` and 16+ of
   `[A-Za-z0-9_-]`, unless the value is a redaction marker such as REDACTED, xxxx or a placeholder), or
   `Authorization: Bearer <20+ chars>`. The check streams large files with an overlap, and the sha256 stored is the
   one of the bytes checked. A refused file is checked again every run. A log line such as `key=SOME_LONG_SERIES_ID`
   is refused too (a false alarm costs only that file's newer version; widen the redaction list if it happens).
   Not covered (review V-3): a skipped folder still wins, so logs inside a `logs/` folder stay out; evidence kept
   in such a folder needs its own rule.
3. Full sha256 per file, using a PC-side cache keyed by (path, size, mtime_ns) (`MachineSync\vault_hashes.json`), so
   only new or changed files are read.
4. For each sha not in the vault: read, write to the open pack (or to `objects/` if large), checking the bytes
   written hash to the sha. Seal the pack (close, flush, fsync, rename) at `PACK_TARGET` and at the end of the run,
   then **read every member back against its sha256 while it is still a `.tmp`**, before it is renamed into place,
   so only checked packs ever appear as `.zip` (the read-back proves the write path; it may come from Windows'
   cache, so it is not a media test). A pack that fails is kept as `<id>.zip.bad` and the run stops, so the next run
   stores those objects again. A cached sha that no longer matches the file drops out of the hash cache. **Known
   limit:** a file rewritten with the same size and the same mtime_ns (a fetcher that sets the time from
   Last-Modified) is taken as unchanged; `vault backup --rehash` reads every file again and finds it. A repo whose files Git cannot list stops the run (no snapshot missing it).
5. Extend each repo's bundle chain when its refs changed (repos: the sync's repo list plus Git repos found directly
   under the plain roots, e.g. MarcoSynegy/fxmgt).
6. Write the snapshot if anything differs from the last one. Release the lock, append to `log.txt`, update
   `MachineSync\vault.json`.

**Budget**: a run stops cleanly after `--budget-min` (default none from the CLI, 20 min from the sync), sealing what
it has: sealed packs are kept, so the next run continues where this one stopped. The snapshot is only written by a
run that finished the whole data set, so a snapshot is always complete.

**Robustness on a removable exFAT drive** (no journal): nothing is visible until renamed into place; every pack and
object is fsynced before its rename; a `.tmp` left by a pulled drive is deleted by the next run; the index cache is
derived data and is rebuilt when it disagrees with the packs on disk. A read or write error on the drive stops the
run (no partial snapshot) and is reported, never retried in a loop. **Self-repair** (review I-2/I-3, R-1/R-2): only
evidence of damage counts (a bad ZIP directory or CRC, a broken deflate stream, a member cut short, content not
matching its sha256, or Windows' bad-sector errors: winerror 23 data error/CRC and 1392 file corrupt, counted only
when the read fails again after a 0.5 s pause, since a USB glitch can show as a CRC error too); any other
read error (in use, an I/O error, the drive gone) stops a backup with nothing renamed, and in a verify leaves that
pack or object as it is (listed as "could not read") while the check goes on with the rest.
A damaged pack never costs its intact members: under the lock, every member that still checks out (read from its
ZIP directory, or from the local headers when the directory is torn; a 1 MB read that fails for damage is read again
in 4 KiB sectors and only the sectors that still fail are zero-filled, so a member is lost only when it lies on a bad
sector, and a zero-filled member never passes its sha256; review V-5: Windows may still read a larger area than
4 KiB on a cache miss, so on the real drive the loss around a bad sector can be coarser than one sector) is copied
into a new pack, sealed and checked,
and only then is the old pack renamed `<id>.zip.bad` (kept, never deleted). The index is saved before that rename,
without the old pack and listing it as set aside, so a drive pulled between the two never makes its damaged objects
count as held again; the next run under the lock finishes the rename. When two packs claim one object (a salvage cut
short), the newer pack (ids start with their UTC time), checked when it was sealed, is used. Known limit: if the index
cache is also deleted while such a rename is pending, the set-aside list is lost with it and the damaged `.zip` is
indexed again; the newer pack still wins for shared objects, and the objects only the damaged pack holds count as
held until the next sample check or `vault verify --repair` finds them (two rare events together; not re-derived,
since telling which members a newer pack recovered would mean reading every older pack). Only the truly damaged objects go
missing, and the next run stores them again if the PC still has them. A damaged large object is renamed
`<sha>.bad`. A damaged newest snapshot is skipped for the one before it. All of it is logged in `log.txt` and the run
line. This happens when a backup opens the index, and in a verify that holds the lock (`vault verify --repair`, the
weekly sample). A run stops cleanly when the drive would be left with under 1 GB free. The lock is an exclusive create; a lock
held by a live process of this PC never expires, one from another PC after 6 h.

## Automatic runs

The sync run (every 5 min) checks, at its end and from this PC's record alone (it touches no drive), whether this
PC uses a vault, the last complete backup is older than `VAULT_EVERY_H` (24 h) and none was started in the last
30 min. If so it starts the backup as a **separate detached process** (`vault backup --budget-min 20 --quiet
--background`), so the sync's cadence and lock are never held up by a slow drive; that process finds the drive and
the lock itself and ends when there is none or it is in use. It is detached, in its own process group, out of the
scheduled task's job when Windows allows it (so it outlives the task), below normal priority, in Windows' background
(low I/O) mode, with MachineSync as its working folder (never the tool's folder, which the self-update renames). The
vault's modules are imported lazily by the run and the status, so a fault in them cannot break a sync run. The
weekly 2 % sample check runs within the run's budget. When it cannot start, the reason goes into the PC record and
the status line shows "sample check could not run: <reason>"; when it ran but had to skip packs or objects it could
not read, it shows "sample check skipped N item(s): <reason>". A clean check clears both. No new scheduled task. The status
text gets one line: last backup (when, files, new content), and a warning when no backup has happened for
`VAULT_WARN_DAYS` (7), or when `MachineSync\vault.json` exists but cannot be read (automatic runs are then off).

## Other commands

- `vault init D:` — create `D:\MachineSyncVault` (refuses if one exists; completes an init that stopped before
  VAULT.json was written) and starts a new record on this PC.
- `vault status` — drive, size used, objects, packs, snapshots per machine, last backup and verify.
- `vault verify [--sample PCT] [--repair]` — read every pack and object back and check sha256 (and that every
  snapshot's objects exist). Default full; the automatic run does a 2 % sample once a week (snapshots: each PC's
  newest and those since the last check). `--repair` sets damaged parts aside for the next backup to store again.
- `vault backup [--budget-min N] [--rehash]` — the run above; `--rehash` ignores the hash cache.
- `vault list [SNAPSHOT] [--prefix P]` — paths in a snapshot (default latest of this PC).
- `vault restore PREFIX --to DIR [--snapshot S] [--overwrite]` — write files under PREFIX from a snapshot into
  DIR (never into the live folders unless DIR is given as one), each checked against its sha256 and written under a
  `.msync-tmp` name (one the sync skips) until complete. A file there with other content is kept; with `--overwrite`
  its current content is first stored in the vault (logged in log.txt) and it is replaced only if that worked.
- `vault restore-git REPO --to DIR [--snapshot S]` — rebuild a repo from its bundle chain.
- `vault check-manifest MANIFEST.csv --prefix P [--content-only]` — compare a manifest's (path, sha256) rows with the
  latest snapshot (paths case-insensitive on Windows), or with `--content-only` check only that each sha256 is
  somewhere in the vault (D15: fxmgt/docs/theme1/benchmark_evidence/MANIFEST.csv, whose files may leave C:).

## Retention

Append-only: objects and snapshots are never deleted by a backup run. Expected growth (review I-6, N-14): the
changed data itself, plus Git increments (a month's commits; a full bundle per repo per month, Trend ~175 MB, so
~2-3 GB a year for all repos), plus snapshots (a few GB a year for three PCs). On 1 TB that is many years, not the
"decades" first claimed; `vault status` shows the free space.
A `vault prune` (thin old snapshots, then drop unreferenced objects by rewriting packs) can be added when needed; it is
deliberately not part of v1.

## Code shape

One new module `machine_sync/vault.py` (store: find/init/lock, packs, objects, index, snapshots, verify, restore) and
`machine_sync/vault_backup.py` (the run: data set, hash cache, budget, bundles), wired into `__main__.py`
(`vault` subcommands), `runner.py` (the detached start) and `status.py` (one line). Constants in `settings.py`.
Standard library only. Tests in `tests/msync/` on temp folders as "drives".

## Later: evicting cold data from C: (needs Stephen's OK; not built)

A folder rule (e.g. `MarcoSynegy/data_staging/pass3`, files untouched 90 days) would let the PC delete local copies
that the vault holds and has verified. The sync must learn that an evicted file is "held in the vault", not deleted:
the scan keeps its entry (no tombstone, so the other PCs keep their copies), and a newer version from another PC still
arrives normally. Until that exists, no backup run deletes anything anywhere.
