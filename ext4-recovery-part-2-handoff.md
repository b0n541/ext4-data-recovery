# ext4 Recovery — Part 2 Handoff

_Prepared: 2026-08-14_

## Purpose

Continuation handoff for verifying and closing out the metadata-based recovery of `backup.img`. The full extraction has completed. A fresh agent should focus on validation, documenting limitations, and helping the user decide when the source image and recovery artifacts are safe to retire.

## Prior context

Read [ext4-recovery-handoff.md](/path/to/recovery-workspace/ext4-recovery-handoff.md) for the original-disk history, safety rules, recovered ext4 geometry, backup superblock, and initial GDT analysis. Do not repeat destructive filesystem reconstruction against the master image.

Key invariant: `/path/to/recovery-workspace/backup.img` is the master image and must remain read-only.

## Outcome

Metadata recovery succeeded, and the complete recovery workflow finished on 2026-08-13 at 18:52 local time.

- Destination: `/path/to/recovery-destination/ext4-recovered`
- Destination filesystem: ext4 on `/dev/sdb1`
- Unique regular files recovered: **1,638,758**
- Regular-file logical bytes recovered: **4,188,918,595,527**
- Hardlinks created: **5,511,561**
- Directory paths processed: **1,360,451**
- Symlinks created: **26,649**
- Reported extraction errors: **0**
- Database checkpoint state: every row in `recovery_files` is `complete`
- Free destination space at final check: approximately **477 GB**

The recovery process is no longer running.

## Authoritative artifacts

Use these instead of reconstructing prior reasoning from scratch:

- Original technical handoff: `/path/to/recovery-workspace/ext4-recovery-handoff.md`
- Full metadata/recovery index: `/path/to/recovery-workspace/recovery-index.sqlite`
- Full extraction log: `/path/to/recovery-workspace/full-recovery.log`
- Branch-size inventory: `/path/to/recovery-workspace/recovery-branch-summary.json`
- Complete compact directory-inode list: `/path/to/recovery-workspace/inode-directories-all.jsonl`
- Complete directory-entry graph: `/path/to/recovery-workspace/directory-entries-all.jsonl`
- Complete recovered backup GDT: `/path/to/recovery-workspace/gdt-full.bin`

Relevant programs:

- `/path/to/recovery-workspace/scan_inode_tables.py`
- `/path/to/recovery-workspace/scan_directory_entries.py`
- `/path/to/recovery-workspace/build_recovery_index.py`
- `/path/to/recovery-workspace/index_referenced_inodes.py`
- `/path/to/recovery-workspace/summarize_recovery_branches.py`
- `/path/to/recovery-workspace/resolve_inode_manifest.py`
- `/path/to/recovery-workspace/extract_inode_manifest.py`
- `/path/to/recovery-workspace/extract_recovery_index.py`

There is also an earlier small proof extraction at `/path/to/recovery-workspace/recovered-group-7744`; it is not the authoritative full recovery.

## Recovery pipeline summary

1. The stale backup GDT was used for physical inode-table locations, not allocation counts.
2. All 37,260 inode tables were scanned read-only.
3. Surviving directory inodes were scanned into exact parent/name/child mappings.
4. The mappings were indexed in SQLite because the graph was too large for safe in-memory processing.
5. Referenced file and symlink inodes were resolved from the master image.
6. Two root fragments were found; nearly the entire surviving hierarchy reconnected below them.
7. The ext4-aware extractor copied each unique file once and then recreated alternate directory links as hardlinks.
8. Empty directories and symlinks were restored after regular files, preventing symlink-directed writes during extraction.

## Important limitations

- “Zero reported errors” means the parser and extraction workflow completed without detected structural or I/O failures. It is **not** a cryptographic proof that every recovered byte matches the historical file contents.
- The beginning of the original filesystem was overwritten. The original root inode and some early metadata/data are unrecoverable; recovered roots are filesystem fragments rather than a guaranteed exact original mount-root representation.
- Regular-file modes and timestamps were applied where possible. Original UID/GID ownership was not restored because extraction ran as the normal user.
- Directory ownership, original modes, and original timestamps were not comprehensively restored; directories were created safely with ordinary recovery permissions.
- The inode index found 12 directory-entry/inode inconsistencies. They were excluded from the valid regular-file extraction plan; see the `file_inodes` table in `recovery-index.sqlite`.
- Sparse/unwritten regions were recreated as holes where supported by ext4.
- Do not delete `backup.img` merely because the bulk extractor completed. Retain it until high-value data has been sampled and separately backed up.

## Useful status queries

Confirm the checkpoint state:

```bash
cd /path/to/recovery-workspace
python3 -c "import sqlite3; db=sqlite3.connect('recovery-index.sqlite'); print(db.execute('SELECT status, COUNT(*), SUM(size), SUM(bytes_copied) FROM recovery_files GROUP BY status').fetchall()); db.close()"
```

Expected row:

```text
('complete', 1638758, 4188918595527, 4188918595527)
```

Confirm final workflow markers:

```bash
tail -n 20 /path/to/recovery-workspace/full-recovery.log
```

The log should end with:

```text
hardlinks finished: created=5511561 skipped=0 errors=0
directory completion finished: processed=1360451 errors=0
symlinks finished: created=26649 skipped=0 errors=0
full extraction workflow completed
```

## Recommended next work

1. Perform a read-only validation sample across important branches and several file types: images, audio/video, archives, Duplicity volumes, and ordinary documents.
2. Check representative files with format-aware validators where available, rather than relying only on filename extensions.
3. Inspect the 12 excluded inode inconsistencies and decide whether raw carving or manual extent analysis is worthwhile.
4. Produce a compact final recovery report recording verified samples and known losses.
5. Make a second independent backup of irreplaceable recovered data.
6. Only after verification and a second backup should the user consider deleting the 5 TB master image or large intermediate JSONL/index artifacts.

Avoid recursively hashing every recovered hardlink path without deduplication: there are more than 5.5 million hardlinks. If a full checksum inventory is desired, enumerate unique `(device, inode)` pairs or use the canonical `recovery_files` table.

## Suggested skills

- `diagnosing-bugs` — use if validation reveals corrupt, truncated, mismatched, or unreadable recovered files.
- `research` — use only if format-specific primary documentation or validation tooling must be investigated and recorded.
- `code-review` — useful before relying further on the custom recovery programs; review them against this handoff and the original recovery constraints.

No skill is required for straightforward read-only status queries or sampling.
