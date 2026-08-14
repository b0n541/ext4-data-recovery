#!/usr/bin/env python3
"""List recovered files whose extents intersect the overwritten image prefix."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

from scan_directory_entries import (
    BLOCK_SIZE, FS_START, ExtentError, Stats as ExtentStats,
    pread_exact, walk_extent_tree,
)

INODE_SIZE = 256
INODES_PER_GROUP = 4096


def as_bytes(value: object) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, memoryview):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8", errors="surrogateescape")
    raise TypeError(f"cannot convert {type(value).__name__} to bytes")


def overlap_ranges(extents, file_size: int, unsafe_end: int):
    ranges = []
    affected = 0
    for extent in extents:
        if extent.unwritten:
            continue
        physical_start = FS_START + extent.physical_block * BLOCK_SIZE
        physical_end = physical_start + extent.length * BLOCK_SIZE
        intersection_start = max(0, physical_start)
        intersection_end = min(unsafe_end, physical_end)
        if intersection_start >= intersection_end:
            continue
        logical_start = extent.logical_block * BLOCK_SIZE + intersection_start - physical_start
        logical_end = min(
            file_size,
            extent.logical_block * BLOCK_SIZE + intersection_end - physical_start,
        )
        if logical_start >= logical_end:
            continue
        length = logical_end - logical_start
        affected += length
        ranges.append({
            "logical_start": logical_start,
            "logical_end_exclusive": logical_end,
            "length": length,
            "image_start": intersection_start,
            "image_end_exclusive": intersection_start + length,
            "physical_block_start": extent.physical_block
            + (intersection_start - physical_start) // BLOCK_SIZE,
        })
    return affected, ranges


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path("recovery-index.sqlite"))
    parser.add_argument("--image", type=Path, default=Path("backup.img"))
    parser.add_argument(
        "--unsafe-end", type=int, default=8 * 1024 * 1024 * 1024,
        help="exclusive absolute image offset of unsafe prefix (default: 8 GiB)",
    )
    parser.add_argument("--output", type=Path, default=Path("overwrite-overlap-files.jsonl"))
    parser.add_argument("--summary", type=Path, default=Path("overwrite-overlap-summary.md"))
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.unsafe_end <= FS_START:
        print("error: unsafe boundary must exceed filesystem start", file=sys.stderr)
        return 2
    connection = None
    image_fd = None
    try:
        connection = sqlite3.connect(f"file:{args.database}?mode=ro", uri=True)
        image_fd = os.open(args.image, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        cursor = connection.execute(
            """SELECT r.inode,r.path,r.size,f.inode_group,f.index_in_group,
                      f.inode_image_offset,f.links,
                      (SELECT COUNT(*) FROM entries e
                       WHERE e.child_inode=r.inode AND e.file_type_code=1)
               FROM recovery_files r JOIN file_inodes f ON f.inode=r.inode
               WHERE r.status='complete'
               ORDER BY f.inode_group,f.index_in_group"""
        )
        scanned = affected_files = affected_bytes = errors = 0
        current_group = -1
        inode_table = b""
        extent_stats = ExtentStats()
        started = time.monotonic()
        with args.output.open("w", encoding="utf-8") as output:
            for row in cursor:
                inode, path_value, size, group, index, inode_offset, inode_links, directory_links = row
                scanned += 1
                if group != current_group:
                    table_start = inode_offset - index * INODE_SIZE
                    inode_table = pread_exact(
                        image_fd, INODES_PER_GROUP * INODE_SIZE, table_start
                    )
                    current_group = group
                raw_inode = inode_table[index * INODE_SIZE:(index + 1) * INODE_SIZE]
                try:
                    extents = walk_extent_tree(
                        image_fd, raw_inode[40:100], extent_stats, 65_536
                    )
                    overlap_bytes, ranges = overlap_ranges(extents, size, args.unsafe_end)
                except (OSError, ValueError, ExtentError) as exc:
                    errors += 1
                    print(f"warning: inode {inode}: {exc}", file=sys.stderr)
                    continue
                if overlap_bytes:
                    path_raw = as_bytes(path_value)
                    record = {
                        "inode": inode,
                        "canonical_path": path_raw.decode("utf-8", errors="surrogateescape"),
                        "canonical_path_hex": path_raw.hex(),
                        "file_size": size,
                        "overlap_bytes": overlap_bytes,
                        "overlap_fraction": overlap_bytes / size if size else 0.0,
                        "inode_link_count": inode_links,
                        "recovered_directory_links": directory_links,
                        "unsafe_image_end_exclusive": args.unsafe_end,
                        "overlap_ranges": ranges,
                    }
                    print(json.dumps(record, ensure_ascii=True), file=output)
                    affected_files += 1
                    affected_bytes += overlap_bytes
                if scanned % 100_000 == 0:
                    print(
                        f"scanned={scanned} affected={affected_files} "
                        f"elapsed={time.monotonic() - started:.1f}s",
                        file=sys.stderr, flush=True,
                    )

        summary = f"""# Overwrite-overlap audit

_Generated: {time.strftime('%Y-%m-%d %H:%M:%S')}_

This conservative audit used absolute image range `[0, {args.unsafe_end})`
({args.unsafe_end / (1024**3):.2f} GiB), matching the recovery handoff.

- Canonical recovered files scanned: **{scanned:,}**
- Files with initialized extents overlapping the unsafe range: **{affected_files:,}**
- Total logical bytes mapped to that range: **{affected_bytes:,}**
- Extent parsing/read errors during this audit: **{errors:,}**
- Detailed list: `{args.output}`

An overlap means the recovered file contains bytes read from a region that may
have been replaced by the Ubuntu ISO. It does not prove every overlapping byte
changed, but every listed file must be treated as potentially corrupted.

Files absent from surviving inode/directory metadata cannot be discovered by
this audit. A zero overlap count would not prove complete recovery.
"""
        args.summary.write_text(summary, encoding="utf-8")
        print(f"files scanned: {scanned}", file=sys.stderr)
        print(f"affected files: {affected_files}", file=sys.stderr)
        print(f"affected logical bytes: {affected_bytes}", file=sys.stderr)
        print(f"audit errors: {errors}", file=sys.stderr)
        return 0 if errors == 0 else 1
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        if image_fd is not None:
            os.close(image_fd)
        if connection is not None:
            connection.close()


if __name__ == "__main__":
    raise SystemExit(main())
