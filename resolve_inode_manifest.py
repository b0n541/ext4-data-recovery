#!/usr/bin/env python3
"""Resolve ext4 directory mappings to inode metadata and partial paths.

This inventory stage opens backup.img strictly read-only.  It does not extract
file contents.  The resulting JSONL manifest records recoverable paths, inode
locations, sizes, timestamps, symlink targets, and complete extent lists.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import struct
import sys
from collections import defaultdict, deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable, Iterator

from scan_directory_entries import (
    BLOCK_SIZE,
    FS_START,
    TOTAL_BLOCKS,
    TOTAL_INODES,
    ExtentError,
    Stats as ExtentStats,
    pread_exact,
    walk_extent_tree,
)


INODE_SIZE = 256
INODES_PER_GROUP = 4096
GROUP_DESC_SIZE = 32
EXT4_EXTENTS_FL = 0x0008_0000

KINDS = {
    stat.S_IFREG: "file",
    stat.S_IFDIR: "directory",
    stat.S_IFLNK: "symlink",
    stat.S_IFCHR: "char-device",
    stat.S_IFBLK: "block-device",
    stat.S_IFIFO: "fifo",
    stat.S_IFSOCK: "socket",
}


def u16(data: bytes, offset: int) -> int:
    return struct.unpack_from("<H", data, offset)[0]


def u32(data: bytes, offset: int) -> int:
    return struct.unpack_from("<I", data, offset)[0]


@dataclass(frozen=True)
class Mapping:
    parent_inode: int
    child_inode: int
    name: str
    name_hex: str
    claimed_type: str


@dataclass
class ResolvedInode:
    inode: int
    inode_group: int
    index_in_group: int
    inode_image_offset: int
    kind: str
    mode: str
    uid: int
    gid: int
    links: int
    size: int
    blocks_512: int
    flags: str
    atime: int
    ctime: int
    mtime: int
    dtime: int
    extents: list[dict[str, int | bool]]
    symlink_target: str | None
    symlink_target_hex: str | None
    error: str | None


@dataclass
class ManifestRecord:
    path: str
    path_components_hex: list[str]
    parent_inode: int
    claimed_type: str
    type_matches: bool
    inode: int
    inode_group: int
    index_in_group: int
    inode_image_offset: int
    kind: str
    mode: str
    uid: int
    gid: int
    links: int
    size: int
    blocks_512: int
    flags: str
    atime: int
    ctime: int
    mtime: int
    dtime: int
    extents: list[dict[str, int | bool]]
    symlink_target: str | None
    symlink_target_hex: str | None
    error: str | None


def inode_size(raw: bytes, kind: str) -> int:
    low = u32(raw, 4)
    if kind == "file":
        return low | (u32(raw, 108) << 32)
    return low


def load_gdt(path: Path) -> bytes:
    data = path.read_bytes()
    if len(data) % GROUP_DESC_SIZE:
        raise ValueError(f"{path}: invalid GDT size {len(data)}")
    groups = (TOTAL_BLOCKS + 32768 - 1) // 32768
    if len(data) < groups * GROUP_DESC_SIZE:
        raise ValueError(
            f"{path}: contains {len(data) // GROUP_DESC_SIZE} descriptors; "
            f"{groups} are required"
        )
    return data


def inode_offset(gdt: bytes, inode: int, image_size: int) -> tuple[int, int, int]:
    if not 1 <= inode <= TOTAL_INODES:
        raise ValueError(f"inode {inode} is outside the filesystem")
    zero_based = inode - 1
    group = zero_based // INODES_PER_GROUP
    index = zero_based % INODES_PER_GROUP
    descriptor = group * GROUP_DESC_SIZE
    table_block = u32(gdt, descriptor + 8)
    if not 0 < table_block < TOTAL_BLOCKS:
        raise ValueError(f"inode {inode}: invalid inode-table block {table_block}")
    offset = FS_START + table_block * BLOCK_SIZE + index * INODE_SIZE
    if offset + INODE_SIZE > image_size:
        raise ValueError(f"inode {inode}: inode record lies outside image")
    return group, index, offset


def decode_bytes(raw: bytes) -> str:
    # JSON is emitted with ensure_ascii=True, preserving surrogate escapes.
    return raw.decode("utf-8", errors="surrogateescape")


def resolve_inode(
    fd: int,
    image_size: int,
    gdt: bytes,
    inode: int,
    extent_stats: ExtentStats,
) -> ResolvedInode:
    group, index, offset = inode_offset(gdt, inode, image_size)
    raw = pread_exact(fd, INODE_SIZE, offset)
    mode = u16(raw, 0)
    kind = KINDS.get(stat.S_IFMT(mode), "invalid")
    uid = u16(raw, 2) | (u16(raw, 120) << 16)
    gid = u16(raw, 24) | (u16(raw, 122) << 16)
    flags = u32(raw, 32)
    size = inode_size(raw, kind)
    extents: list[dict[str, int | bool]] = []
    symlink_target: str | None = None
    symlink_target_hex: str | None = None
    error: str | None = None

    try:
        if kind in ("file", "directory", "symlink") and flags & EXT4_EXTENTS_FL:
            found = walk_extent_tree(fd, raw[40:100], extent_stats, 65_536)
            extents = [asdict(extent) for extent in found]
        elif kind == "symlink" and size <= 60:
            target_raw = raw[40 : 40 + size]
            symlink_target = decode_bytes(target_raw)
            symlink_target_hex = target_raw.hex()
        elif kind in ("file", "directory") and size:
            error = "allocated inode does not use extents"
        elif kind == "invalid":
            error = "invalid or zero inode mode"
    except (ExtentError, OSError, ValueError) as exc:
        error = str(exc)

    return ResolvedInode(
        inode=inode,
        inode_group=group,
        index_in_group=index,
        inode_image_offset=offset,
        kind=kind,
        mode=f"0{mode:o}",
        uid=uid,
        gid=gid,
        links=u16(raw, 26),
        size=size,
        blocks_512=u32(raw, 28),
        flags=f"0x{flags:08x}",
        atime=u32(raw, 8),
        ctime=u32(raw, 12),
        mtime=u32(raw, 16),
        dtime=u32(raw, 20),
        extents=extents,
        symlink_target=symlink_target,
        symlink_target_hex=symlink_target_hex,
        error=error,
    )


def load_mappings(paths: Iterable[Path]) -> list[Mapping]:
    mappings: list[Mapping] = []
    for path in paths:
        with path.open("r", encoding="utf-8") as source:
            for line_number, line in enumerate(source, 1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                    mappings.append(
                        Mapping(
                            parent_inode=int(row["parent_inode"]),
                            child_inode=int(row["child_inode"]),
                            name=str(row["name"]),
                            name_hex=str(row["name_hex"]),
                            claimed_type=str(row["file_type"]),
                        )
                    )
                except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                    raise ValueError(f"{path}:{line_number}: invalid mapping: {exc}")
    return mappings


def safe_display_component(name: str) -> str:
    # Paths in the manifest are descriptive, never used for host writes.
    return name.replace("\\", "\\\\").replace("/", "\\x2f")


def assign_paths(
    mappings: list[Mapping], max_paths_per_inode: int
) -> list[tuple[Mapping, str, list[str]]]:
    by_parent: dict[int, list[Mapping]] = defaultdict(list)
    parent_inodes: set[int] = set()
    child_directories: set[int] = set()
    for mapping in mappings:
        by_parent[mapping.parent_inode].append(mapping)
        parent_inodes.add(mapping.parent_inode)
        if mapping.claimed_type == "directory":
            child_directories.add(mapping.child_inode)

    roots = sorted(parent_inodes - child_directories)
    if not roots:
        roots = sorted(parent_inodes)
    paths: dict[int, list[tuple[str, list[str]]]] = {
        root: [(f"_inode_{root}", [])] for root in roots
    }
    queue = deque(roots)
    queued = set(roots)
    records: list[tuple[Mapping, str, list[str]]] = []
    seen_records: set[tuple[int, int, str, str]] = set()

    while queue:
        parent = queue.popleft()
        for parent_path, parent_hex in paths.get(parent, []):
            for mapping in by_parent.get(parent, []):
                component = safe_display_component(mapping.name)
                child_path = f"{parent_path}/{component}"
                child_hex = parent_hex + [mapping.name_hex]
                key = (mapping.parent_inode, mapping.child_inode, mapping.name_hex, child_path)
                if key in seen_records:
                    continue
                seen_records.add(key)
                records.append((mapping, child_path, child_hex))
                if mapping.claimed_type == "directory":
                    existing = paths.setdefault(mapping.child_inode, [])
                    value = (child_path, child_hex)
                    if value not in existing and len(existing) < max_paths_per_inode:
                        existing.append(value)
                        if mapping.child_inode not in queued:
                            queue.append(mapping.child_inode)
                            queued.add(mapping.child_inode)

    # Preserve disconnected fragments (including cycles) under inode roots.
    covered_parents = set(paths)
    for parent in sorted(parent_inodes - covered_parents):
        parent_path = f"_inode_{parent}"
        for mapping in by_parent[parent]:
            records.append(
                (
                    mapping,
                    f"{parent_path}/{safe_display_component(mapping.name)}",
                    [mapping.name_hex],
                )
            )
    return records


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mappings", type=Path, nargs="+")
    parser.add_argument("--image", type=Path, default=Path("backup.img"))
    parser.add_argument("--gdt", type=Path, default=Path("gdt-full.bin"))
    parser.add_argument("--output", type=Path, default=Path("inode-manifest.jsonl"))
    parser.add_argument("--max-paths-per-inode", type=int, default=16)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.max_paths_per_inode < 1:
        print("error: --max-paths-per-inode must be positive", file=sys.stderr)
        return 2
    try:
        mappings = load_mappings(args.mappings)
        gdt = load_gdt(args.gdt)
        path_records = assign_paths(mappings, args.max_paths_per_inode)
        unique_inodes = {mapping.child_inode for mapping, _, _ in path_records}
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        fd = os.open(args.image, flags)
        extent_stats = ExtentStats()
        resolved: dict[int, ResolvedInode] = {}
        try:
            image_size = os.fstat(fd).st_size
            for inode in sorted(unique_inodes):
                resolved[inode] = resolve_inode(
                    fd, image_size, gdt, inode, extent_stats
                )
        finally:
            os.close(fd)

        total_bytes = 0
        recoverable_files: set[int] = set()
        errors = 0
        mismatches = 0
        with args.output.open("w", encoding="utf-8") as output:
            for mapping, path, path_hex in path_records:
                inode = resolved[mapping.child_inode]
                type_matches = (
                    mapping.claimed_type == "unknown"
                    or mapping.claimed_type == inode.kind
                )
                if not type_matches:
                    mismatches += 1
                if inode.error:
                    errors += 1
                if inode.kind == "file" and not inode.error:
                    if inode.inode not in recoverable_files:
                        recoverable_files.add(inode.inode)
                        total_bytes += inode.size
                record = ManifestRecord(
                    path=path,
                    path_components_hex=path_hex,
                    parent_inode=mapping.parent_inode,
                    claimed_type=mapping.claimed_type,
                    type_matches=type_matches,
                    **asdict(inode),
                )
                print(json.dumps(asdict(record), ensure_ascii=True), file=output)

        print(f"mappings loaded: {len(mappings)}", file=sys.stderr)
        print(f"manifest records: {len(path_records)}", file=sys.stderr)
        print(f"unique child inodes resolved: {len(resolved)}", file=sys.stderr)
        print(f"recoverable unique files: {len(recoverable_files)}", file=sys.stderr)
        print(f"logical file bytes: {total_bytes}", file=sys.stderr)
        print(f"inode errors: {errors}", file=sys.stderr)
        print(f"directory-entry type mismatches: {mismatches}", file=sys.stderr)
        print(f"extent index blocks read: {extent_stats.extent_nodes_read}", file=sys.stderr)
        return 0
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
