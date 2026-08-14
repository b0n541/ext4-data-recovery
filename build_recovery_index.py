#!/usr/bin/env python3
"""Build a disk-backed SQLite index for recovered ext4 directory metadata."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path


SCHEMA = """
CREATE TABLE directories (
    inode INTEGER PRIMARY KEY,
    inode_group INTEGER NOT NULL,
    index_in_group INTEGER NOT NULL,
    image_offset INTEGER NOT NULL,
    size INTEGER NOT NULL,
    flags TEXT NOT NULL,
    extent_depth INTEGER,
    extent_entries INTEGER
);
CREATE TABLE entries (
    id INTEGER PRIMARY KEY,
    parent_inode INTEGER NOT NULL,
    child_inode INTEGER NOT NULL,
    name BLOB NOT NULL,
    file_type_code INTEGER NOT NULL,
    logical_block INTEGER NOT NULL,
    physical_block INTEGER NOT NULL,
    image_offset INTEGER NOT NULL
);
"""


def batches(iterator, size: int):
    batch = []
    for item in iterator:
        batch.append(item)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


def directory_rows(path: Path):
    with path.open("r", encoding="utf-8") as source:
        for line_number, line in enumerate(source, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                yield (
                    int(row["inode"]),
                    int(row["group"]),
                    int(row["index_in_group"]),
                    int(row["image_offset"]),
                    int(row["size"]),
                    str(row["flags"]),
                    row.get("extent_depth"),
                    row.get("extent_entries"),
                )
            except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"{path}:{line_number}: {exc}")


def entry_rows(path: Path):
    with path.open("r", encoding="utf-8") as source:
        for line_number, line in enumerate(source, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                yield (
                    int(row["parent_inode"]),
                    int(row["child_inode"]),
                    bytes.fromhex(row["name_hex"]),
                    int(row["file_type_code"]),
                    int(row["logical_block"]),
                    int(row["physical_block"]),
                    int(row["image_offset"]),
                )
            except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"{path}:{line_number}: {exc}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directories", type=Path, required=True)
    parser.add_argument("--entries", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=Path("recovery-index.sqlite"))
    parser.add_argument("--batch-size", type=int, default=50_000)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.output.exists():
        print(f"error: refusing to overwrite {args.output}", file=sys.stderr)
        return 2
    if args.batch_size < 1:
        print("error: --batch-size must be positive", file=sys.stderr)
        return 2
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(args.output)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA temp_store=FILE")
        connection.executescript(SCHEMA)

        directory_count = 0
        for batch in batches(directory_rows(args.directories), args.batch_size):
            connection.executemany(
                "INSERT INTO directories VALUES (?, ?, ?, ?, ?, ?, ?, ?)", batch
            )
            directory_count += len(batch)
        connection.commit()
        print(f"directories indexed: {directory_count}", file=sys.stderr, flush=True)

        entry_count = 0
        for batch in batches(entry_rows(args.entries), args.batch_size):
            connection.executemany(
                """INSERT INTO entries(
                       parent_inode, child_inode, name, file_type_code,
                       logical_block, physical_block, image_offset
                   ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                batch,
            )
            entry_count += len(batch)
            if entry_count % 1_000_000 == 0:
                print(f"entries indexed: {entry_count}", file=sys.stderr, flush=True)
        connection.commit()
        print(f"entries indexed: {entry_count}", file=sys.stderr, flush=True)

        print("building parent index", file=sys.stderr, flush=True)
        connection.execute(
            "CREATE INDEX entries_parent_idx ON entries(parent_inode)"
        )
        print("building child/type index", file=sys.stderr, flush=True)
        connection.execute(
            "CREATE INDEX entries_child_type_idx "
            "ON entries(child_inode, file_type_code)"
        )
        connection.execute("ANALYZE")
        connection.commit()
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        roots = connection.execute(
            """SELECT COUNT(*)
               FROM directories AS d
               WHERE NOT EXISTS (
                   SELECT 1 FROM entries AS e
                   WHERE e.child_inode=d.inode AND e.file_type_code=2
               )"""
        ).fetchone()[0]
        print(f"directory roots/fragments: {roots}", file=sys.stderr)
        return 0
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        if connection is not None:
            connection.close()


if __name__ == "__main__":
    raise SystemExit(main())
