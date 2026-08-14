#!/usr/bin/env python3
"""Recover ext4 directory-entry mappings from inode scanner JSONL output.

The source image is opened strictly read-only.  Directory names are treated as
untrusted bytes: this tool reports them but never creates paths or files.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import struct
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable, Iterator, TextIO


FS_START = 1_048_576
BLOCK_SIZE = 4096
TOTAL_BLOCKS = 1_220_934_144
TOTAL_INODES = 152_616_960
EXTENT_MAGIC = 0xF30A
EXTENT_ENTRY_SIZE = 12

DIR_TYPES = {
    0: "unknown",
    1: "file",
    2: "directory",
    3: "char-device",
    4: "block-device",
    5: "fifo",
    6: "socket",
    7: "symlink",
}


def u16(data: bytes, offset: int) -> int:
    return struct.unpack_from("<H", data, offset)[0]


def u32(data: bytes, offset: int) -> int:
    return struct.unpack_from("<I", data, offset)[0]


@dataclass(frozen=True)
class Extent:
    logical_block: int
    length: int
    physical_block: int
    unwritten: bool


@dataclass(frozen=True)
class DirectoryEntry:
    parent_inode: int
    child_inode: int
    name: str
    name_hex: str
    file_type: str
    file_type_code: int
    logical_block: int
    physical_block: int
    image_offset: int
    record_length: int


@dataclass
class Stats:
    candidate_lines: int = 0
    directory_candidates: int = 0
    directories_scanned: int = 0
    directories_failed: int = 0
    extent_nodes_read: int = 0
    data_blocks_read: int = 0
    malformed_blocks: int = 0
    entries: int = 0


class ExtentError(ValueError):
    pass


def block_offset(block: int) -> int:
    if not 0 < block < TOTAL_BLOCKS:
        raise ExtentError(f"filesystem block {block} is out of bounds")
    return FS_START + block * BLOCK_SIZE


def pread_exact(fd: int, length: int, offset: int) -> bytes:
    data = os.pread(fd, length, offset)
    if len(data) != length:
        raise OSError(f"short read at image offset {offset}: {len(data)}/{length}")
    return data


def extent_header(node: bytes, expected_depth: int | None) -> tuple[int, int, int]:
    if len(node) < 12 or u16(node, 0) != EXTENT_MAGIC:
        raise ExtentError("missing extent-node magic")
    entries = u16(node, 2)
    maximum = u16(node, 4)
    depth = u16(node, 6)
    capacity = (len(node) - 12) // EXTENT_ENTRY_SIZE
    if maximum == 0 or maximum > capacity:
        raise ExtentError(f"invalid extent-node maximum {maximum}")
    if entries > maximum:
        raise ExtentError(f"extent entries {entries} exceed maximum {maximum}")
    if depth > 5:
        raise ExtentError(f"implausible extent depth {depth}")
    if expected_depth is not None and depth != expected_depth:
        raise ExtentError(
            f"extent depth mismatch: expected {expected_depth}, found {depth}"
        )
    return entries, maximum, depth


def walk_extent_tree(
    fd: int,
    inode_root: bytes,
    stats: Stats,
    max_nodes: int,
) -> list[Extent]:
    """Return validated leaf extents from an inode's complete extent tree."""
    extents: list[Extent] = []
    visited: set[int] = set()

    def walk(node: bytes, expected_depth: int | None) -> None:
        entries, _maximum, depth = extent_header(node, expected_depth)
        if depth == 0:
            previous_end = -1
            for index in range(entries):
                offset = 12 + index * EXTENT_ENTRY_SIZE
                logical = u32(node, offset)
                encoded_length = u16(node, offset + 4)
                unwritten = encoded_length > 32768
                length = encoded_length - 32768 if unwritten else encoded_length
                physical = u32(node, offset + 8) | (u16(node, offset + 6) << 32)
                if length == 0:
                    raise ExtentError("zero-length extent")
                if previous_end >= 0 and logical < previous_end:
                    raise ExtentError("unordered or overlapping leaf extents")
                if physical == 0 or physical + length > TOTAL_BLOCKS:
                    raise ExtentError("leaf extent points outside filesystem")
                previous_end = logical + length
                extents.append(Extent(logical, length, physical, unwritten))
            return

        previous_key = -1
        children: list[int] = []
        for index in range(entries):
            offset = 12 + index * EXTENT_ENTRY_SIZE
            logical = u32(node, offset)
            child = u32(node, offset + 4) | (u16(node, offset + 8) << 32)
            if logical <= previous_key:
                raise ExtentError("unordered extent-index keys")
            block_offset(child)
            previous_key = logical
            children.append(child)
        for child in children:
            if child in visited:
                raise ExtentError("extent tree contains a cycle or duplicate node")
            if len(visited) >= max_nodes:
                raise ExtentError(f"extent tree exceeds --max-extent-nodes={max_nodes}")
            visited.add(child)
            child_node = pread_exact(fd, BLOCK_SIZE, block_offset(child))
            stats.extent_nodes_read += 1
            walk(child_node, depth - 1)

    walk(inode_root, None)
    extents.sort(key=lambda extent: extent.logical_block)
    previous_end = -1
    for extent in extents:
        if previous_end >= 0 and extent.logical_block < previous_end:
            raise ExtentError("leaf extents overlap across extent nodes")
        previous_end = extent.logical_block + extent.length
    return extents


def decode_name(raw_name: bytes) -> str:
    # surrogateescape makes arbitrary Unix filename bytes round-trippable.
    return raw_name.decode("utf-8", errors="surrogateescape")


def parse_directory_block(
    block: bytes,
    parent_inode: int,
    logical_block: int,
    physical_block: int,
    include_dot: bool,
) -> tuple[list[DirectoryEntry], bool]:
    entries: list[DirectoryEntry] = []
    cursor = 0
    malformed = False
    while cursor + 8 <= len(block):
        child_inode = u32(block, cursor)
        record_length = u16(block, cursor + 4)
        name_length = block[cursor + 6]
        file_type_code = block[cursor + 7]
        if (
            record_length < 8
            or record_length % 4
            or cursor + record_length > len(block)
            or name_length > 255
            or name_length > record_length - 8
        ):
            malformed = True
            break
        if child_inode:
            if child_inode > TOTAL_INODES or file_type_code not in DIR_TYPES:
                malformed = True
                break
            raw_name = block[cursor + 8 : cursor + 8 + name_length]
            # Active ext4 names may contain any non-NUL byte except '/'.
            if not raw_name or b"\x00" in raw_name or b"/" in raw_name:
                malformed = True
                break
            name = decode_name(raw_name)
            if include_dot or raw_name not in (b".", b".."):
                image_offset = block_offset(physical_block) + cursor
                entries.append(
                    DirectoryEntry(
                        parent_inode=parent_inode,
                        child_inode=child_inode,
                        name=name,
                        name_hex=raw_name.hex(),
                        file_type=DIR_TYPES[file_type_code],
                        file_type_code=file_type_code,
                        logical_block=logical_block,
                        physical_block=physical_block,
                        image_offset=image_offset,
                        record_length=record_length,
                    )
                )
        cursor += record_length
        if cursor == len(block):
            break
    return entries, malformed


def load_candidates(paths: Iterable[Path], stats: Stats) -> Iterator[dict[str, object]]:
    for path in paths:
        with path.open("r", encoding="utf-8") as source:
            for line_number, line in enumerate(source, 1):
                if not line.strip():
                    continue
                stats.candidate_lines += 1
                try:
                    candidate = json.loads(line)
                except json.JSONDecodeError as error:
                    raise ValueError(f"{path}:{line_number}: invalid JSON: {error}")
                if candidate.get("kind") == "directory":
                    stats.directory_candidates += 1
                    yield candidate


def scan_directories(
    fd: int,
    candidates: Iterable[dict[str, object]],
    stats: Stats,
    include_dot: bool,
    max_blocks_per_directory: int,
    max_extent_nodes: int,
) -> Iterator[DirectoryEntry]:
    for candidate in candidates:
        try:
            parent_inode = int(candidate["inode"])
            inode_offset = int(candidate["image_offset"])
            directory_size = int(candidate["size"])
            raw_inode = pread_exact(fd, 256, inode_offset)
            extents = walk_extent_tree(
                fd, raw_inode[40:100], stats, max_extent_nodes
            )
            logical_blocks_needed = (directory_size + BLOCK_SIZE - 1) // BLOCK_SIZE
            blocks_read = 0
            for extent in extents:
                if extent.unwritten:
                    continue
                for within_extent in range(extent.length):
                    logical = extent.logical_block + within_extent
                    if logical >= logical_blocks_needed:
                        break
                    if blocks_read >= max_blocks_per_directory:
                        raise ExtentError(
                            "directory exceeds "
                            f"--max-blocks-per-directory={max_blocks_per_directory}"
                        )
                    physical = extent.physical_block + within_extent
                    block = pread_exact(fd, BLOCK_SIZE, block_offset(physical))
                    stats.data_blocks_read += 1
                    blocks_read += 1
                    found, malformed = parse_directory_block(
                        block, parent_inode, logical, physical, include_dot
                    )
                    if malformed:
                        # HTree index blocks are not ordinary dirent streams.
                        # Valid entries parsed before an index payload remain useful.
                        stats.malformed_blocks += 1
                    for entry in found:
                        stats.entries += 1
                        yield entry
            stats.directories_scanned += 1
        except (KeyError, TypeError, ValueError, OSError, ExtentError) as error:
            stats.directories_failed += 1
            print(
                f"warning: directory candidate {candidate.get('inode', '?')}: {error}",
                file=sys.stderr,
            )


def write_entries(
    entries: Iterable[DirectoryEntry], output: TextIO, output_format: str
) -> int:
    count = 0
    writer: csv.DictWriter | None = None
    for entry in entries:
        row = asdict(entry)
        if output_format == "jsonl":
            print(json.dumps(row, ensure_ascii=True), file=output)
        else:
            if writer is None:
                writer = csv.DictWriter(output, fieldnames=list(row))
                writer.writeheader()
            writer.writerow(row)
        count += 1
    return count


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "candidates",
        type=Path,
        nargs="+",
        help="one or more JSONL reports produced by scan_inode_tables.py",
    )
    parser.add_argument("--image", type=Path, default=Path("backup.img"))
    parser.add_argument("--format", choices=("jsonl", "csv"), default="jsonl")
    parser.add_argument(
        "--output",
        type=Path,
        help="write mappings here; without this option they go to stdout",
    )
    parser.add_argument(
        "--include-dot",
        action="store_true",
        help="include the '.' and '..' directory records",
    )
    parser.add_argument("--max-blocks-per-directory", type=int, default=65_536)
    parser.add_argument("--max-extent-nodes", type=int, default=65_536)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.max_blocks_per_directory < 1 or args.max_extent_nodes < 1:
        print("error: traversal limits must be positive", file=sys.stderr)
        return 2
    stats = Stats()
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(args.image, flags)
        try:
            candidates = load_candidates(args.candidates, stats)
            entries = scan_directories(
                fd,
                candidates,
                stats,
                args.include_dot,
                args.max_blocks_per_directory,
                args.max_extent_nodes,
            )
            if args.output:
                with args.output.open("w", encoding="utf-8", newline="") as output:
                    count = write_entries(entries, output, args.format)
            else:
                count = write_entries(entries, sys.stdout, args.format)
        finally:
            os.close(fd)
        print(f"total directory entries: {count}", file=sys.stderr)
        print(
            "scan summary: "
            f"candidate_lines={stats.candidate_lines} "
            f"directory_candidates={stats.directory_candidates} "
            f"directories_scanned={stats.directories_scanned} "
            f"directories_failed={stats.directories_failed} "
            f"extent_nodes_read={stats.extent_nodes_read} "
            f"data_blocks_read={stats.data_blocks_read} "
            f"malformed_or_index_blocks={stats.malformed_blocks}",
            file=sys.stderr,
        )
        return 0
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
