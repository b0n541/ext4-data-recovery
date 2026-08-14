#!/usr/bin/env python3
"""Resolve file/symlink inodes referenced by the SQLite recovery graph."""

from __future__ import annotations

import argparse
import os
import sqlite3
import stat
import struct
import sys
from pathlib import Path


FS_START = 1_048_576
BLOCK_SIZE = 4096
INODE_SIZE = 256
INODES_PER_GROUP = 4096
GROUP_DESC_SIZE = 32
TOTAL_BLOCKS = 1_220_934_144
EXT4_EXTENTS_FL = 0x0008_0000
EXTENT_MAGIC = 0xF30A


def u16(data: bytes, offset: int) -> int:
    return struct.unpack_from("<H", data, offset)[0]


def u32(data: bytes, offset: int) -> int:
    return struct.unpack_from("<I", data, offset)[0]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path("recovery-index.sqlite"))
    parser.add_argument("--image", type=Path, default=Path("backup.img"))
    parser.add_argument("--gdt", type=Path, default=Path("gdt-full.bin"))
    parser.add_argument("--batch-size", type=int, default=50_000)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    connection: sqlite3.Connection | None = None
    image_fd: int | None = None
    try:
        gdt = args.gdt.read_bytes()
        connection = sqlite3.connect(args.database)
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='file_inodes'"
        ).fetchone():
            raise ValueError("file_inodes table already exists; refusing to replace it")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute(
            """CREATE TABLE file_inodes (
                   inode INTEGER PRIMARY KEY,
                   inode_group INTEGER NOT NULL,
                   index_in_group INTEGER NOT NULL,
                   inode_image_offset INTEGER NOT NULL,
                   kind TEXT NOT NULL,
                   claimed_type_code INTEGER NOT NULL,
                   type_matches INTEGER NOT NULL,
                   mode INTEGER NOT NULL,
                   links INTEGER NOT NULL,
                   size INTEGER NOT NULL,
                   blocks_512 INTEGER NOT NULL,
                   flags INTEGER NOT NULL,
                   mtime INTEGER NOT NULL,
                   dtime INTEGER NOT NULL,
                   extent_magic INTEGER NOT NULL,
                   error TEXT
               )"""
        )
        image_fd = os.open(args.image, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        image_size = os.fstat(image_fd).st_size
        cursor = connection.execute(
            """SELECT child_inode, MIN(file_type_code)
               FROM entries
               WHERE file_type_code IN (1, 7)
               GROUP BY child_inode
               ORDER BY child_inode"""
        )
        current_group = -1
        table = b""
        table_offset = 0
        rows = []
        count = 0
        bad = 0
        for inode, claimed_type in cursor:
            zero_based = inode - 1
            group = zero_based // INODES_PER_GROUP
            index = zero_based % INODES_PER_GROUP
            error = None
            if not 1 <= inode <= 152_616_960:
                continue
            if group != current_group:
                descriptor_offset = group * GROUP_DESC_SIZE
                table_block = u32(gdt, descriptor_offset + 8)
                table_offset = FS_START + table_block * BLOCK_SIZE
                table = os.pread(
                    image_fd, INODES_PER_GROUP * INODE_SIZE, table_offset
                )
                if len(table) != INODES_PER_GROUP * INODE_SIZE:
                    raise OSError(f"short inode-table read for group {group}")
                current_group = group
            raw = table[index * INODE_SIZE : (index + 1) * INODE_SIZE]
            mode = u16(raw, 0)
            file_mode = stat.S_IFMT(mode)
            kind = (
                "file" if file_mode == stat.S_IFREG else
                "symlink" if file_mode == stat.S_IFLNK else
                "other"
            )
            expected_kind = "file" if claimed_type == 1 else "symlink"
            type_matches = kind == expected_kind
            size = u32(raw, 4)
            if kind == "file":
                size |= u32(raw, 108) << 32
            flags = u32(raw, 32)
            extent_magic = u16(raw, 40) == EXTENT_MAGIC
            if kind == "other":
                error = "directory entry and inode mode disagree"
            elif kind == "file" and size and (
                not flags & EXT4_EXTENTS_FL or not extent_magic
            ):
                error = "nonempty regular file lacks valid inline extent root"
            inode_image_offset = table_offset + index * INODE_SIZE
            if inode_image_offset + INODE_SIZE > image_size:
                error = "inode record outside image"
            if error:
                bad += 1
            rows.append(
                (
                    inode, group, index, inode_image_offset, kind, claimed_type,
                    int(type_matches), mode, u16(raw, 26), size, u32(raw, 28),
                    flags, u32(raw, 16), u32(raw, 20), int(extent_magic), error,
                )
            )
            if len(rows) >= args.batch_size:
                connection.executemany(
                    "INSERT INTO file_inodes VALUES " + "(" + ",".join("?" * 16) + ")",
                    rows,
                )
                count += len(rows)
                rows.clear()
                if count % 500_000 == 0:
                    connection.commit()
                    print(f"referenced inodes resolved: {count}", file=sys.stderr, flush=True)
        if rows:
            connection.executemany(
                "INSERT INTO file_inodes VALUES " + "(" + ",".join("?" * 16) + ")",
                rows,
            )
            count += len(rows)
        connection.execute("CREATE INDEX file_inodes_kind_idx ON file_inodes(kind)")
        connection.commit()
        print(f"referenced inodes resolved: {count}", file=sys.stderr)
        print(f"inode errors: {bad}", file=sys.stderr)
        return 0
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
