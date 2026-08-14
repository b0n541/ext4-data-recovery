#!/usr/bin/env python3
"""Safely extract regular files described by resolve_inode_manifest.py.

backup.img is opened read-only.  The destination must not already exist.
Symlinks and special files are deliberately not created, preventing recovered
metadata from redirecting writes outside the destination tree.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


FS_START = 1_048_576
BLOCK_SIZE = 4096


def safe_component(raw_hex: str) -> str:
    raw = bytes.fromhex(raw_hex)
    if not raw or raw in (b".", b"..") or b"/" in raw or b"\x00" in raw:
        raise ValueError(f"unsafe filename bytes: {raw_hex}")
    # Use the exact Unix byte sequence via surrogateescape where necessary.
    return raw.decode("utf-8", errors="surrogateescape")


def record_path(destination: Path, record: dict[str, object]) -> Path:
    display_path = str(record["path"])
    root = display_path.split("/", 1)[0]
    if not root.startswith("_inode_") or not root[7:].isdigit():
        raise ValueError(f"invalid manifest root: {root}")
    result = destination / root
    for component_hex in record["path_components_hex"]:
        result = result / safe_component(str(component_hex))
    return result


def load_manifest(path: Path) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    with path.open("r", encoding="utf-8") as source:
        for line_number, line in enumerate(source, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
                if "path" not in record or "inode" not in record:
                    raise ValueError("missing required fields")
                records.append(record)
            except (json.JSONDecodeError, ValueError) as exc:
                raise ValueError(f"{path}:{line_number}: {exc}")
    return records


def extract_file(image_fd: int, target: Path, record: dict[str, object]) -> int:
    size = int(record["size"])
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    output_fd = os.open(target, flags, 0o600)
    written = 0
    try:
        for extent in record["extents"]:
            if bool(extent["unwritten"]):
                continue
            logical_offset = int(extent["logical_block"]) * BLOCK_SIZE
            physical_offset = (
                FS_START + int(extent["physical_block"]) * BLOCK_SIZE
            )
            extent_bytes = int(extent["length"]) * BLOCK_SIZE
            remaining = min(extent_bytes, max(0, size - logical_offset))
            output_offset = logical_offset
            while remaining:
                chunk_size = min(8 * 1024 * 1024, remaining)
                chunk = os.pread(image_fd, chunk_size, physical_offset)
                if len(chunk) != chunk_size:
                    raise OSError(
                        f"short image read at {physical_offset}: "
                        f"{len(chunk)}/{chunk_size}"
                    )
                count = os.pwrite(output_fd, chunk, output_offset)
                if count != len(chunk):
                    raise OSError(f"short destination write: {count}/{len(chunk)}")
                written += count
                remaining -= count
                physical_offset += count
                output_offset += count
        os.ftruncate(output_fd, size)
    finally:
        os.close(output_fd)
    return written


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--image", type=Path, default=Path("backup.img"))
    parser.add_argument("--destination", type=Path, required=True)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        records = load_manifest(args.manifest)
        # Refuse an existing destination so recovery cannot overwrite user data.
        args.destination.mkdir(parents=False, exist_ok=False)
        paths = [(record, record_path(args.destination, record)) for record in records]

        # Create only real directories. Never materialize recovered symlinks or
        # special files, so no later file write can be redirected.
        for record, path in sorted(paths, key=lambda item: len(item[1].parts)):
            if record["kind"] == "directory" and not record.get("error"):
                path.mkdir(parents=True, exist_ok=True)

        image_fd = os.open(
            args.image, os.O_RDONLY | getattr(os, "O_BINARY", 0)
        )
        extracted_inodes: dict[int, Path] = {}
        files = 0
        hardlinks = 0
        logical_bytes = 0
        data_bytes = 0
        skipped = 0
        try:
            for record, path in paths:
                if record["kind"] != "file" or record.get("error"):
                    skipped += 1
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                inode = int(record["inode"])
                prior = extracted_inodes.get(inode)
                if prior is not None:
                    os.link(prior, path, follow_symlinks=False)
                    hardlinks += 1
                    continue
                data_bytes += extract_file(image_fd, path, record)
                extracted_inodes[inode] = path
                files += 1
                logical_bytes += int(record["size"])
                try:
                    os.utime(
                        path,
                        (int(record["atime"]), int(record["mtime"])),
                        follow_symlinks=False,
                    )
                except (OSError, OverflowError, ValueError):
                    pass
        finally:
            os.close(image_fd)

        print(f"files extracted: {files}", file=sys.stderr)
        print(f"hardlinks created: {hardlinks}", file=sys.stderr)
        print(f"logical bytes recovered: {logical_bytes}", file=sys.stderr)
        print(f"data bytes copied: {data_bytes}", file=sys.stderr)
        print(f"non-file records skipped: {skipped}", file=sys.stderr)
        return 0
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
