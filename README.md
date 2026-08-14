# Read-only ext4 metadata recovery

This GitHub project contains the Python tools used to recover files from a 5 TB ext4 filesystem after the beginning of the disk had been overwritten by an Ubuntu installer image. The original primary superblock, group descriptor table, root inode, and early filesystem data were lost, but a sparse-super backup superblock and backup group descriptor table survived. Those surviving structures were enough to locate later inode tables, rebuild most of the directory graph, and extract the referenced files.

The completed case recovered 1,638,758 unique regular files (4,188,918,595,527 logical bytes), recreated 5,511,561 hardlinks and 26,649 symlinks, and processed 1,360,451 directory paths with no reported parser or extraction errors. These figures describe this recovery only; they are not a guarantee for another damaged filesystem.

> **Warning:** data recovery is inherently risky. Work on a read-only image, never the original device. Do not mount the source read/write and do not run repairing commands such as `e2fsck -y` on the master image. Keep an untouched master image and perform any filesystem reconstruction on a disposable copy or overlay.

## License and support

Licensed under the [Apache License, Version 2.0](LICENSE). This software comes without warranty; understand and adapt it before relying on it for irreplaceable data.

## AI disclaimer

The recovery was completed with ChatGPT across two sessions. Summaries of the work, findings, and recovery steps from those sessions are available in the two handoff files:

- [Ext4 recovery handoff](ext4-recovery-handoff.md)
- [Ext4 recovery — Part 2 handoff](ext4-recovery-part-2-handoff.md)

All Python scripts in this repository were created by AI without manual edits.

## What survived in this case

The original filesystem began at byte `1,048,576` (sector 2048). A valid backup superblock survived at byte `2,097,153,048,576`, in sparse-super block group 15625 (`5^6`). Its geometry was:

| Property | Value |
| --- | ---: |
| Block size | 4096 bytes |
| Blocks per group | 32,768 |
| Inodes per group | 4096 |
| Inode size | 256 bytes |
| Group descriptor size | 32 bytes |
| Total blocks | 1,220,934,144 |
| Total inodes | 152,616,960 |
| Flex group size | 16 groups |

The filesystem used extents, `FLEX_BG`, `SPARSE_SUPER`, and the legacy 32-byte group descriptor format. The backup GDT was stale, so its allocation counters and `INODE_UNINIT` flags could not safely decide which groups to skip. It was used only to locate inode tables.

The key address rule is:

```python
image_offset = filesystem_start + filesystem_block * block_size
```

Filesystem block numbers are relative to the original filesystem start—not to the surviving backup superblock. Confusing those bases was an important early false start in this recovery.

## Before using the tools

These programs are published as case-study recovery tools, not as a general-purpose ext4 library. Several geometry values are constants in the source, and `summarize_recovery_branches.py` and `extract_recovery_index.py` contain root inode numbers discovered in this particular image. Before using them on another image:

1. Make a sector-by-sector image and preserve an untouched copy.
2. Establish the partition/filesystem start and ext4 geometry from a validated surviving superblock.
3. Extract and validate a sufficiently complete backup GDT.
4. Update `FS_START`, `BLOCK_SIZE`, `TOTAL_BLOCKS`, `TOTAL_INODES`, `INODES_PER_GROUP`, `INODE_SIZE`, and `GROUP_DESC_SIZE` where present.
5. Replace the case-specific root inode constants or adapt the root-selection logic after inspecting your recovered graph.
6. Put recovery output on a different filesystem with enough free space.

The scripts require Python 3 and use only the standard library. They assume an extent-based ext4 filesystem with geometry compatible with their validation logic. Review the code before running it against different ext4 features such as `64BIT`, metadata checksums, bigalloc, encryption, or inline data.

## Full recovery workflow

The commands below use illustrative filenames. `backup.img` is always opened read-only by the scanning and extraction programs, but report files, the SQLite database, logs, and the destination are written.

### 1. Scan inode tables

`scan_inode_tables.py` reads inode-table locations from the recovered GDT and emits plausible inode records. Scan the full valid GDT range for the real recovery; a smaller range is useful for proving the method first.

```bash
python3 scan_inode_tables.py \
  --image backup.img \
  --gdt gdt-full.bin \
  --start-group 0 \
  --end-group 37259 \
  --compact \
  --output inode-candidates-all.jsonl
```

Do not use stale GDT allocation counts to omit groups. Confirm the final group number from your own filesystem geometry and GDT length.

### 2. Recover directory entries

`scan_directory_entries.py` follows complete extent trees for directory candidates and emits exact parent/name/child mappings. Names are preserved both as display text and hexadecimal bytes.

```bash
python3 scan_directory_entries.py \
  inode-candidates-all.jsonl \
  --image backup.img \
  --output directory-entries-all.jsonl
```

### 3. Build the disk-backed graph

The recovered graph may be too large to hold safely in memory. `build_recovery_index.py` imports directory records and entries into SQLite.

```bash
python3 build_recovery_index.py \
  --directories inode-directories-all.jsonl \
  --entries directory-entries-all.jsonl \
  --output recovery-index.sqlite
```

The `--directories` input must contain the compact directory candidates produced in step 1. If step 1 contains all inode kinds, make a directory-only scan/report for this input (use `--kind directory`). The entry scanner can use the same directory-only report.

### 4. Resolve referenced file and symlink inodes

`index_referenced_inodes.py` resolves inodes referenced by the directory graph and adds a `file_inodes` table to the database. It refuses to replace an existing table.

```bash
python3 index_referenced_inodes.py \
  --database recovery-index.sqlite \
  --image backup.img \
  --gdt gdt-full.bin
```

### 5. Inspect roots and branch sizes

Find disconnected directory roots in SQLite before extraction. The original root inode may be gone, so recovered roots can be fragments rather than the historical mount root.

```sql
SELECT d.inode
FROM directories AS d
WHERE NOT EXISTS (
  SELECT 1 FROM entries AS e
  WHERE e.child_inode = d.inode AND e.file_type_code = 2
);
```

After adapting `MAIN_ROOT` and `DUPLICITY_ROOT` to your graph, summarize the branches:

```bash
python3 summarize_recovery_branches.py \
  --database recovery-index.sqlite \
  --output recovery-branch-summary.json
```

### 6. Prepare and run resumable extraction

`extract_recovery_index.py` builds the recovery paths and file plan in SQLite. Run the preparation pass first and inspect the plan and required space:

```bash
python3 extract_recovery_index.py \
  --database recovery-index.sqlite \
  --image backup.img \
  --destination /path/on/another/disk/ext4-recovered \
  --log full-recovery.log \
  --prepare-only
```

Then run without `--prepare-only`:

```bash
python3 extract_recovery_index.py \
  --database recovery-index.sqlite \
  --image backup.img \
  --destination /path/on/another/disk/ext4-recovered \
  --log full-recovery.log
```

Each unique regular file is copied once and checkpointed in `recovery_files`; alternate names are then recreated as hardlinks. Empty directories and symlinks are created only after regular-file extraction, which prevents recovered symlinks from redirecting file writes. Re-running the command resumes from the database state.

### Optional small-manifest path

For a proof recovery or a smaller mapping set, `resolve_inode_manifest.py` creates a JSONL manifest and `extract_inode_manifest.py` extracts regular files from it. The extractor refuses an existing destination and deliberately does not create symlinks or special files.

```bash
python3 resolve_inode_manifest.py directory-entries-sample.jsonl \
  --image backup.img \
  --gdt gdt-full.bin \
  --output inode-manifest.jsonl

python3 extract_inode_manifest.py inode-manifest.jsonl \
  --image backup.img \
  --destination recovered-sample
```

## Validation and limitations

Completion without reported errors means the workflow encountered no detected structural or I/O failures. It does not cryptographically prove that every byte matches the historical file. Overwritten data blocks can still yield structurally readable but incorrect content.

After extraction:

- sample irreplaceable files across major branches and file types;
- use format-aware validators for images, audio/video, archives, and backup volumes;
- inspect directory-entry/inode type mismatches excluded from the plan;
- retain the master image until important files have been verified and independently backed up;
- avoid hashing every hardlink path independently—deduplicate by `(device, inode)` or use the canonical `recovery_files` rows.

The workflow restores regular-file modes and timestamps where possible. It does not restore original UID/GID ownership when run as an ordinary user, and directory metadata is not comprehensively preserved. Sparse and unwritten regions are recreated as holes where the destination supports them. Special files are not restored by the small-manifest extractor.

# Overwrite-overlap audit

This conservative audit used absolute image range `[0, 8589934592)`
(8.00 GiB), matching the recovery handoff.

- Canonical recovered files scanned: **1,638,758**
- Files with initialized extents overlapping the unsafe range: **328**
- Total logical bytes mapped to that range: **7,687,726,528**
- Extent parsing/read errors during this audit: **0**
- Detailed list: `overwrite-overlap-files.jsonl`

An overlap means the recovered file contains bytes read from a region that may
have been replaced by the Ubuntu ISO. It does not prove every overlapping byte
changed, but every listed file must be treated as potentially corrupted.

Files absent from surviving inode/directory metadata cannot be discovered by
this audit. A zero overlap count would not prove complete recovery.

```bash
python3 audit_overwrite_overlap.py \
  --database recovery-index.sqlite \
  --image backup.img \
  --output overwrite-overlap-files.jsonl \
  --summary overwrite-overlap-summary.md
```

## Included programs

| Program | Purpose |
| --- | --- |
| `scan_inode_tables.py` | Locate and validate plausible inodes using recovered GDT locations |
| `scan_directory_entries.py` | Walk directory extent trees and recover exact mappings |
| `build_recovery_index.py` | Store the large directory graph in SQLite |
| `index_referenced_inodes.py` | Resolve referenced file and symlink inode metadata |
| `summarize_recovery_branches.py` | Assign directories to recovered roots and total branch sizes |
| `extract_recovery_index.py` | Prepare and perform resumable full extraction |
| `resolve_inode_manifest.py` | Produce a standalone inode/path/extent manifest for smaller runs |
| `extract_inode_manifest.py` | Safely extract regular files from that manifest |
| `audit_overwrite_overlap.py` | Create a list of files potentially corrupted by the overwrite |
