#!/usr/bin/env python3
"""Assign recovered directories to top-level roots and summarize file sizes."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path


MAIN_ROOT = 139_396_124
DUPLICITY_ROOT = 139_789_501


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path("recovery-index.sqlite"))
    parser.add_argument(
        "--output", type=Path, default=Path("recovery-branch-summary.json")
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(args.database)
        if not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='file_inodes'"
        ).fetchone():
            raise ValueError("file_inodes table is missing")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA temp_store=FILE")
        connection.execute("DROP TABLE IF EXISTS directory_branches")
        connection.execute(
            """CREATE TABLE directory_branches (
                   inode INTEGER PRIMARY KEY,
                   top_inode INTEGER NOT NULL,
                   top_name BLOB NOT NULL
               )"""
        )
        print("assigning directory branches", file=sys.stderr, flush=True)
        connection.execute(
            """WITH RECURSIVE tree(inode, top_inode, top_name) AS (
                   SELECT child_inode, child_inode, name
                   FROM entries
                   WHERE parent_inode=? AND file_type_code=2
                   UNION
                   SELECT ?, ?, CAST('duplicity-orphan' AS BLOB)
                   UNION
                   SELECT e.child_inode, tree.top_inode, tree.top_name
                   FROM tree
                   JOIN entries AS e ON e.parent_inode=tree.inode
                   WHERE e.file_type_code=2
               )
               INSERT OR IGNORE INTO directory_branches
               SELECT inode, top_inode, top_name FROM tree""",
            (MAIN_ROOT, DUPLICITY_ROOT, DUPLICITY_ROOT),
        )
        connection.execute(
            "CREATE INDEX directory_branches_top_idx "
            "ON directory_branches(top_inode)"
        )
        connection.commit()

        assigned = connection.execute(
            "SELECT COUNT(*) FROM directory_branches"
        ).fetchone()[0]
        total_dirs = connection.execute("SELECT COUNT(*) FROM directories").fetchone()[0]
        print(f"directories assigned: {assigned}/{total_dirs}", file=sys.stderr)
        print("aggregating unique files", file=sys.stderr, flush=True)
        rows = connection.execute(
            """WITH unique_files AS (
                   SELECT DISTINCT b.top_inode, e.child_inode
                   FROM directory_branches AS b
                   JOIN entries AS e ON e.parent_inode=b.inode
                   WHERE e.file_type_code=1
               ), file_totals AS (
                   SELECT u.top_inode,
                          COUNT(*) AS unique_files,
                          SUM(CASE WHEN f.error IS NULL AND f.kind='file'
                                   THEN 1 ELSE 0 END) AS recoverable_files,
                          SUM(CASE WHEN f.error IS NULL AND f.kind='file'
                                   THEN f.size ELSE 0 END) AS logical_bytes,
                          SUM(CASE WHEN f.error IS NOT NULL OR f.kind!='file'
                                   THEN 1 ELSE 0 END) AS inode_errors
                   FROM unique_files AS u
                   LEFT JOIN file_inodes AS f ON f.inode=u.child_inode
                   GROUP BY u.top_inode
               ), dir_totals AS (
                   SELECT top_inode, COUNT(*) AS directories, MIN(top_name) AS top_name
                   FROM directory_branches GROUP BY top_inode
               )
               SELECT d.top_inode, d.top_name, d.directories,
                      COALESCE(f.unique_files,0), COALESCE(f.recoverable_files,0),
                      COALESCE(f.logical_bytes,0), COALESCE(f.inode_errors,0)
               FROM dir_totals AS d
               LEFT JOIN file_totals AS f ON f.top_inode=d.top_inode
               ORDER BY logical_bytes DESC"""
        ).fetchall()

        summary = []
        for top_inode, raw_name, directories, unique_files, recoverable, size, errors in rows:
            name_bytes = bytes(raw_name)
            summary.append(
                {
                    "top_inode": top_inode,
                    "name": name_bytes.decode("utf-8", errors="backslashreplace"),
                    "name_hex": name_bytes.hex(),
                    "directories": directories,
                    "unique_files": unique_files,
                    "recoverable_files": recoverable,
                    "logical_bytes": size,
                    "inode_errors": errors,
                }
            )
        result = {
            "directories_assigned": assigned,
            "directories_total": total_dirs,
            "branches": summary,
        }
        args.output.write_text(
            json.dumps(result, indent=2, ensure_ascii=True) + "\n",
            encoding="utf-8",
        )
        for branch in summary:
            print(
                f"{branch['name']}: dirs={branch['directories']} "
                f"files={branch['recoverable_files']} "
                f"bytes={branch['logical_bytes']}",
                file=sys.stderr,
            )
        return 0
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        if connection is not None:
            connection.close()


if __name__ == "__main__":
    raise SystemExit(main())
