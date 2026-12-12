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
- **Snapshots** are gzipped JSON (`snapshots/<machine>/<YYYY-MM-DDTHHMMSS>.json.gz`): path -> [sha256, size,
  mtime_ns] for every file, plus `git/<repo>` entries pointing at bundle objects. A snapshot is written only when
  something changed since the last one, and last, after every object it names is safely in the vault.
- **Git history as bundles**: `git bundle create --all` per repo when its refs changed since the last bundle; the
  bundle is stored as an object like any file. `git clone <bundle>` restores a repo.

## Layout on the drive

```
D:\MachineSyncVault\
  VAULT.json            vault id, format version, created; identifies the drive whatever its letter
  README.txt            what this is and how to restore by hand (unzip, git clone a bundle)
  packs\<id>.zip        sealed packs only (written as <id>.zip.tmp, renamed when complete)
  objects\ab\<sha256>   large objects
  snapshots\<machine>\<stamp>.json.gz
  index\packs.json      cache: sha256 -> pack id (rebuilt from the ZIPs' central directories if missing or stale)
  lock                  one writer at a time (machine, pid, started); stale after 6 h
  log.txt               one line per run
```

## Finding the vault

Any drive letter whose root holds `MachineSyncVault\VAULT.json`. A PC remembers the vault id it last used
(`MachineSync\vault.json`: id, last backup, last verify); a different vault id on the drive is a different vault
(fine: each is complete on its own).

## A backup run (`python -m machine_sync vault backup [--budget-min N]`)

1. Find the vault; take its lock (refuse if held and fresh).
2. List the data set with the sync's own rules (`data_files`), so the vault and the sync agree on what is data and
   secrets (JPMQS.txt, .env, keys) never reach the drive. Skip files changed in the last `STABLE_S` (being written).
3. Full sha256 per file, using a PC-side cache keyed by (path, size, mtime_ns) (`MachineSync\vault_hashes.json`), so
   only new or changed files are read.
4. For each sha not in the vault: read, write to the open pack (or to `objects/` if large), checking the bytes
   written hash to the sha. Seal the pack (close, flush, fsync, rename) at `PACK_TARGET` and at the end of the run.
5. Bundle each repo whose `git show-ref` changed since its last bundle (repos: the sync's repo list plus Git repos
   found directly under the plain roots, e.g. MarcoSynegy/fxmgt).
6. Write the snapshot if anything differs from the last one. Release the lock, append to `log.txt`, update
   `MachineSync\vault.json`.

**Budget**: a run stops cleanly after `--budget-min` (default none from the CLI, 20 min from the sync), sealing what
it has: sealed packs are kept, so the next run continues where this one stopped. The snapshot is only written by a
run that finished the whole data set, so a snapshot is always complete.

**Robustness on a removable exFAT drive** (no journal): nothing is visible until renamed into place; every pack and
object is fsynced before its rename; a `.tmp` left by a pulled drive is deleted by the next run; the index cache is
derived data and is rebuilt when it disagrees with the packs on disk. A read or write error on the drive stops the
run (no partial snapshot) and is reported, never retried in a loop.

## Automatic runs

The sync run (every 5 min) checks, at its end, whether a vault drive is attached and the last backup is older than
`VAULT_EVERY_H` (24 h). If so it starts the backup as a **separate detached process** (`vault backup --budget-min
20 --quiet`), so the sync's cadence and lock are never held up by a slow drive. No new scheduled task. The status
text gets one line: last backup (when, files, new content), and a warning when no backup has happened for
`VAULT_WARN_DAYS` (7).

## Other commands

- `vault init D:` — create `D:\MachineSyncVault` (refuses if one exists).
- `vault status` — drive, size used, objects, packs, snapshots per machine, last backup and verify.
- `vault verify [--sample PCT]` — read every pack and object back and check sha256 (and that every snapshot's
  objects exist). Default full; the automatic run does a 2 % sample once a week.
- `vault list [SNAPSHOT] [--prefix P]` — paths in a snapshot (default latest of this PC).
- `vault restore PREFIX --to DIR [--snapshot S]` — write files under PREFIX from a snapshot into DIR (never into the
  live folders unless DIR is given as one), each checked against its sha256.
- `vault check-manifest MANIFEST.csv --prefix P` — compare a manifest's (path, sha256) rows with the latest
  snapshot (D15: fxmgt/docs/theme1/benchmark_evidence/MANIFEST.csv).

## Retention

Append-only: objects and snapshots are never deleted by a backup run. At the current size the drive holds decades.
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
