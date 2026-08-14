#!/usr/bin/env python3
"""Resumable ext4-aware extraction from recovery-index.sqlite.

The source image is always opened read-only. Exact ext4 filename bytes are
used. Regular-file content is checkpointed per inode; hardlinks and symlinks
are materialized only after canonical regular files have been recovered.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import stat
import sys
import time
from pathlib import Path

from scan_directory_entries import (
    BLOCK_SIZE,
    FS_START,
    ExtentError,
    Stats as ExtentStats,
    pread_exact,
    walk_extent_tree,
)


MAIN_ROOT = 139_396_124
DUPLICITY_ROOT = 139_789_501
INODE_SIZE = 256


def as_bytes(value: object) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, memoryview):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8", errors="surrogateescape")
    raise TypeError(f"cannot convert {type(value).__name__} to bytes")


def blobcat(parent: object, name: object) -> sqlite3.Binary:
    return sqlite3.Binary(as_bytes(parent) + b"/" + as_bytes(name))


class Reporter:
    def __init__(self, path: Path):
        self.output = path.open("a", encoding="utf-8", buffering=1)

    def log(self, message: str) -> None:
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}"
        print(line, file=self.output, flush=True)
        print(line, file=sys.stderr, flush=True)

    def close(self) -> None:
        self.output.close()


def table_exists(connection: sqlite3.Connection, name: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def prepare_paths(connection: sqlite3.Connection, reporter: Reporter) -> None:
    if table_exists(connection, "recovery_paths"):
        count = connection.execute("SELECT COUNT(*) FROM recovery_paths").fetchone()[0]
        reporter.log(f"using existing recovery_paths ({count} directories)")
        return
    connection.create_function("blobcat", 2, blobcat)
    connection.execute(
        """CREATE TABLE recovery_paths(
               inode INTEGER PRIMARY KEY,
               top_inode INTEGER NOT NULL,
               path BLOB NOT NULL UNIQUE
           )"""
    )
    connection.execute(
        "CREATE TEMP TABLE frontier(inode INTEGER PRIMARY KEY, top_inode INTEGER, path BLOB)"
    )
    connection.execute(
        "CREATE TEMP TABLE candidates(inode INTEGER PRIMARY KEY, top_inode INTEGER, path BLOB)"
    )
    seeds = connection.execute(
        """SELECT e.child_inode, e.child_inode, e.name
           FROM entries e JOIN directories d ON d.inode=e.child_inode
           WHERE e.parent_inode=? AND e.file_type_code=2
           UNION ALL SELECT ?, ?, CAST('duplicity-orphan' AS BLOB)""",
        (MAIN_ROOT, DUPLICITY_ROOT, DUPLICITY_ROOT),
    ).fetchall()
    connection.executemany("INSERT OR IGNORE INTO recovery_paths VALUES(?,?,?)", seeds)
    connection.executemany("INSERT OR IGNORE INTO frontier VALUES(?,?,?)", seeds)
    connection.commit()
    depth = 0
    total = len(seeds)
    while True:
        connection.execute("DELETE FROM candidates")
        connection.execute(
            """INSERT OR IGNORE INTO candidates
               SELECT e.child_inode, f.top_inode, blobcat(f.path,e.name)
               FROM frontier f
               JOIN entries e ON e.parent_inode=f.inode AND e.file_type_code=2
               JOIN directories d ON d.inode=e.child_inode"""
        )
        connection.execute(
            "DELETE FROM candidates WHERE inode IN (SELECT inode FROM recovery_paths)"
        )
        added = connection.execute("SELECT COUNT(*) FROM candidates").fetchone()[0]
        if not added:
            break
        connection.execute("DELETE FROM frontier")
        connection.execute("INSERT INTO frontier SELECT * FROM candidates")
        connection.execute("INSERT INTO recovery_paths SELECT * FROM candidates")
        connection.commit()
        depth += 1
        total += added
        reporter.log(f"path depth {depth}: added={added} total={total}")
    connection.execute("CREATE INDEX recovery_paths_top_idx ON recovery_paths(top_inode)")
    connection.commit()
    reporter.log(f"directory path preparation complete: {total}")


def prepare_file_plan(connection: sqlite3.Connection, reporter: Reporter) -> None:
    if table_exists(connection, "recovery_files"):
        count = connection.execute("SELECT COUNT(*) FROM recovery_files").fetchone()[0]
        reporter.log(f"using existing recovery_files plan ({count} files)")
        return
    connection.create_function("blobcat", 2, blobcat)
    connection.execute(
        """CREATE TABLE recovery_files(
               inode INTEGER PRIMARY KEY,
               entry_id INTEGER NOT NULL UNIQUE,
               path BLOB NOT NULL UNIQUE,
               size INTEGER NOT NULL,
               status TEXT NOT NULL DEFAULT 'pending',
               bytes_copied INTEGER NOT NULL DEFAULT 0,
               error TEXT
           )"""
    )
    reporter.log("building canonical unique-file extraction plan")
    connection.execute(
        """WITH chosen AS (
               SELECT f.inode, MIN(e.id) AS entry_id
               FROM file_inodes f
               JOIN entries e ON e.child_inode=f.inode AND e.file_type_code=1
               JOIN recovery_paths p ON p.inode=e.parent_inode
               WHERE f.kind='file' AND f.error IS NULL
               GROUP BY f.inode
           )
           INSERT INTO recovery_files(inode,entry_id,path,size)
           SELECT f.inode, e.id, blobcat(p.path,e.name), f.size
           FROM chosen c
           JOIN file_inodes f ON f.inode=c.inode
           JOIN entries e ON e.id=c.entry_id
           JOIN recovery_paths p ON p.inode=e.parent_inode"""
    )
    connection.commit()
    count, size = connection.execute(
        "SELECT COUNT(*),SUM(size) FROM recovery_files"
    ).fetchone()
    reporter.log(f"file plan complete: files={count} logical_bytes={size}")


def destination_path(root: bytes, relative: object) -> bytes:
    return root + b"/" + as_bytes(relative)


def copy_inode(
    image_fd: int,
    destination: bytes,
    inode: int,
    inode_offset: int,
    size: int,
    mode: int,
    atime: int,
    mtime: int,
) -> int:
    raw = pread_exact(image_fd, INODE_SIZE, inode_offset)
    extent_stats = ExtentStats()
    extents = walk_extent_tree(image_fd, raw[40:100], extent_stats, 65_536)
    parent = os.path.dirname(destination)
    os.makedirs(parent, mode=0o755, exist_ok=True)
    partial = parent + b"/.#recovery-partial-" + str(inode).encode("ascii")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    output_fd = os.open(partial, flags, 0o600)
    copied = 0
    try:
        for extent in extents:
            if extent.unwritten:
                continue
            logical = extent.logical_block * BLOCK_SIZE
            physical = FS_START + extent.physical_block * BLOCK_SIZE
            remaining = min(extent.length * BLOCK_SIZE, max(0, size - logical))
            while remaining:
                length = min(8 * 1024 * 1024, remaining)
                chunk = os.pread(image_fd, length, physical)
                if len(chunk) != length:
                    raise OSError(f"short source read at {physical}: {len(chunk)}/{length}")
                written = os.pwrite(output_fd, chunk, logical)
                if written != len(chunk):
                    raise OSError(f"short destination write: {written}/{len(chunk)}")
                copied += written
                remaining -= written
                logical += written
                physical += written
        os.ftruncate(output_fd, size)
        os.fchmod(output_fd, stat.S_IMODE(mode))
    finally:
        os.close(output_fd)
    if os.path.lexists(destination):
        raise FileExistsError(os.fsdecode(destination))
    os.replace(partial, destination)
    try:
        os.utime(destination, ns=(atime * 1_000_000_000, mtime * 1_000_000_000), follow_symlinks=False)
    except (OSError, OverflowError):
        pass
    return copied


def extract_files(
    connection: sqlite3.Connection,
    image: Path,
    root: bytes,
    reporter: Reporter,
) -> None:
    image_fd = os.open(image, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    completed = 0
    copied_total = 0
    errors = 0
    last_report = time.monotonic()
    try:
        cursor = connection.execute(
            """SELECT r.inode,r.path,r.size,f.inode_image_offset,f.mode,f.mtime
               FROM recovery_files r JOIN file_inodes f ON f.inode=r.inode
               WHERE r.status!='complete' ORDER BY r.inode"""
        )
        while True:
            rows = cursor.fetchmany(1000)
            if not rows:
                break
            for inode, relative, size, inode_offset, mode, mtime in rows:
                target = destination_path(root, relative)
                try:
                    if os.path.lexists(target):
                        raise FileExistsError(os.fsdecode(target))
                    copied = copy_inode(
                        image_fd, target, inode, inode_offset, size, mode, mtime, mtime
                    )
                    connection.execute(
                        "UPDATE recovery_files SET status='complete',bytes_copied=?,error=NULL WHERE inode=?",
                        (copied, inode),
                    )
                    completed += 1
                    copied_total += copied
                except (OSError, ValueError, ExtentError) as exc:
                    connection.execute(
                        "UPDATE recovery_files SET status='error',error=? WHERE inode=?",
                        (str(exc), inode),
                    )
                    errors += 1
                if completed % 100 == 0:
                    connection.commit()
                if time.monotonic() - last_report >= 60:
                    reporter.log(
                        f"file copy progress: completed={completed} errors={errors} bytes={copied_total}"
                    )
                    last_report = time.monotonic()
            connection.commit()
    finally:
        os.close(image_fd)
    reporter.log(
        f"canonical file copy finished: completed={completed} errors={errors} bytes={copied_total}"
    )


def create_hardlinks(
    connection: sqlite3.Connection, root: bytes, reporter: Reporter
) -> None:
    connection.create_function("blobcat", 2, blobcat)
    cursor = connection.execute(
        """SELECT r.path, blobcat(p.path,e.name)
           FROM recovery_files r
           JOIN entries e ON e.child_inode=r.inode AND e.file_type_code=1
           JOIN recovery_paths p ON p.inode=e.parent_inode
           WHERE r.status='complete' AND e.id!=r.entry_id
           ORDER BY r.inode,e.id"""
    )
    created = 0
    skipped = 0
    errors = 0
    last_report = time.monotonic()
    for source_rel, target_rel in cursor:
        source = destination_path(root, source_rel)
        target = destination_path(root, target_rel)
        try:
            os.makedirs(os.path.dirname(target), mode=0o755, exist_ok=True)
            if os.path.lexists(target):
                if os.path.samefile(source, target):
                    skipped += 1
                    continue
                raise FileExistsError(os.fsdecode(target))
            os.link(source, target, follow_symlinks=False)
            created += 1
        except OSError:
            errors += 1
        if time.monotonic() - last_report >= 60:
            reporter.log(
                f"hardlink progress: created={created} skipped={skipped} errors={errors}"
            )
            last_report = time.monotonic()
    reporter.log(f"hardlinks finished: created={created} skipped={skipped} errors={errors}")


def create_empty_directories(
    connection: sqlite3.Connection, root: bytes, reporter: Reporter
) -> None:
    created = 0
    errors = 0
    for (relative,) in connection.execute(
        "SELECT path FROM recovery_paths ORDER BY length(path),inode"
    ):
        try:
            os.makedirs(destination_path(root, relative), mode=0o755, exist_ok=True)
            created += 1
        except OSError:
            errors += 1
    reporter.log(f"directory completion finished: processed={created} errors={errors}")


def read_symlink_target(
    image_fd: int, inode_offset: int, size: int, flags: int
) -> bytes:
    raw = pread_exact(image_fd, INODE_SIZE, inode_offset)
    if size <= 60 and not (flags & 0x0008_0000):
        return raw[40 : 40 + size]
    extent_stats = ExtentStats()
    extents = walk_extent_tree(image_fd, raw[40:100], extent_stats, 65_536)
    target = bytearray(size)
    for extent in extents:
        if extent.unwritten:
            continue
        logical = extent.logical_block * BLOCK_SIZE
        remaining = min(extent.length * BLOCK_SIZE, max(0, size - logical))
        physical = FS_START + extent.physical_block * BLOCK_SIZE
        if remaining:
            target[logical : logical + remaining] = pread_exact(
                image_fd, remaining, physical
            )
    return bytes(target)


def create_symlinks(
    connection: sqlite3.Connection,
    image: Path,
    root: bytes,
    reporter: Reporter,
) -> None:
    connection.create_function("blobcat", 2, blobcat)
    image_fd = os.open(image, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    targets: dict[int, bytes] = {}
    created = 0
    skipped = 0
    errors = 0
    try:
        cursor = connection.execute(
            """SELECT e.child_inode,blobcat(p.path,e.name),f.inode_image_offset,
                      f.size,f.flags
               FROM entries e
               JOIN recovery_paths p ON p.inode=e.parent_inode
               JOIN file_inodes f ON f.inode=e.child_inode
               WHERE e.file_type_code=7 AND f.kind='symlink' AND f.error IS NULL
               ORDER BY e.child_inode,e.id"""
        )
        for inode, relative, inode_offset, size, flags in cursor:
            link_path = destination_path(root, relative)
            try:
                os.makedirs(os.path.dirname(link_path), mode=0o755, exist_ok=True)
                if os.path.lexists(link_path):
                    skipped += 1
                    continue
                target = targets.get(inode)
                if target is None:
                    target = read_symlink_target(
                        image_fd, inode_offset, size, flags
                    )
                    targets[inode] = target
                os.symlink(target, link_path)
                created += 1
            except (OSError, ValueError, ExtentError):
                errors += 1
    finally:
        os.close(image_fd)
    reporter.log(f"symlinks finished: created={created} skipped={skipped} errors={errors}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path("recovery-index.sqlite"))
    parser.add_argument("--image", type=Path, default=Path("backup.img"))
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--log", type=Path, default=Path("full-recovery.log"))
    parser.add_argument("--prepare-only", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    reporter = Reporter(args.log)
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(args.database)
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA temp_store=FILE")
        prepare_paths(connection, reporter)
        prepare_file_plan(connection, reporter)
        if args.prepare_only:
            return 0
        args.destination.mkdir(parents=False, exist_ok=True)
        root = os.fsencode(args.destination)
        reporter.log(f"starting extraction to {args.destination}")
        extract_files(connection, args.image, root, reporter)
        create_hardlinks(connection, root, reporter)
        create_empty_directories(connection, root, reporter)
        create_symlinks(connection, args.image, root, reporter)
        reporter.log("full extraction workflow completed")
        return 0
    except (OSError, ValueError, sqlite3.Error) as exc:
        reporter.log(f"fatal error: {exc}")
        return 2
    finally:
        if connection is not None:
            connection.close()
        reporter.close()


if __name__ == "__main__":
    raise SystemExit(main())
