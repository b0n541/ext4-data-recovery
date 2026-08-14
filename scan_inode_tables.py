#!/usr/bin/env python3
"""Read-only scanner for plausible ext4 inodes in backup.img.

The recovered backup GDT appears stale, so allocation counters and
EXT4_BG_INODE_UNINIT are deliberately *not* used to exclude groups.  The GDT is
used only to locate inode tables.  The image is opened with os.O_RDONLY and is
never modified.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import stat
import struct
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import BinaryIO, Iterable, Iterator, TextIO


FS_START = 1_048_576
BLOCK_SIZE = 4096
INODE_SIZE = 256
INODES_PER_GROUP = 4096
GROUP_DESC_SIZE = 32
TOTAL_BLOCKS = 1_220_934_144
EXT4_EXTENTS_FL = 0x0008_0000
EXTENT_MAGIC = 0xF30A

KNOWN_TYPES = {
    stat.S_IFREG: "file",
    stat.S_IFDIR: "directory",
    stat.S_IFLNK: "symlink",
    stat.S_IFCHR: "char-device",
    stat.S_IFBLK: "block-device",
    stat.S_IFIFO: "fifo",
    stat.S_IFSOCK: "socket",
}


def u16(buf: bytes, offset: int) -> int:
    return struct.unpack_from("<H", buf, offset)[0]


def u32(buf: bytes, offset: int) -> int:
    return struct.unpack_from("<I", buf, offset)[0]


@dataclass(frozen=True)
class GroupDescriptor:
    group: int
    inode_table_block: int
    free_inodes: int
    used_dirs: int
    flags: int


@dataclass(frozen=True)
class Extent:
    logical_block: int
    length: int
    physical_block: int
    unwritten: bool


@dataclass
class Candidate:
    inode: int
    group: int
    index_in_group: int
    image_offset: int
    kind: str
    mode: str
    links: int
    size: int
    blocks_512: int
    flags: str
    atime: int
    ctime: int
    mtime: int
    dtime: int
    extent_depth: int | None
    extent_entries: int | None
    extents: list[dict[str, int | bool]]
    directory_names: list[str]
    score: int
    reasons: list[str]


@dataclass
class ScanStats:
    groups_read: int = 0
    zero_tables: int = 0
    nonzero_tables: int = 0
    nonzero_inode_slots: int = 0
    nonzero_modes: int = 0
    extent_magics: int = 0
    candidates: int = 0


def parse_gdt(path: Path) -> list[GroupDescriptor]:
    data = path.read_bytes()
    if not data or len(data) % GROUP_DESC_SIZE:
        raise ValueError(
            f"{path}: size {len(data)} is not a nonzero multiple of "
            f"{GROUP_DESC_SIZE}"
        )
    descriptors = []
    for group, offset in enumerate(range(0, len(data), GROUP_DESC_SIZE)):
        entry = data[offset : offset + GROUP_DESC_SIZE]
        descriptors.append(
            GroupDescriptor(
                group=group,
                inode_table_block=u32(entry, 8),
                free_inodes=u16(entry, 14),
                used_dirs=u16(entry, 16),
                flags=u16(entry, 18),
            )
        )
    return descriptors


def parse_extent_root(block: bytes) -> tuple[int, int, list[Extent], list[str]]:
    """Parse and validate the extent header stored inside an inode.

    Only leaf extents (depth zero) are decoded here.  For indexed trees, the
    root header is still validated and reported, but child blocks are not
    followed by this first-pass scanner.
    """
    reasons: list[str] = []
    if len(block) != 60 or u16(block, 0) != EXTENT_MAGIC:
        raise ValueError("missing extent magic")
    entries, maximum, depth = u16(block, 2), u16(block, 4), u16(block, 6)
    root_capacity = (len(block) - 12) // 12
    if maximum == 0 or maximum > root_capacity:
        raise ValueError(f"invalid extent maximum {maximum}")
    if entries > maximum:
        raise ValueError(f"extent entries {entries} exceed maximum {maximum}")
    if depth > 5:
        raise ValueError(f"implausible extent depth {depth}")
    reasons.append(f"valid extent root (depth={depth}, entries={entries})")

    extents: list[Extent] = []
    if depth != 0:
        # Validate root index keys and child block numbers.
        last_logical = -1
        for n in range(entries):
            offset = 12 + n * 12
            logical = u32(block, offset)
            child = u32(block, offset + 4) | (u16(block, offset + 8) << 32)
            if logical <= last_logical or not (0 < child < TOTAL_BLOCKS):
                raise ValueError("invalid extent index entry")
            last_logical = logical
        return depth, entries, extents, reasons

    last_logical_end = 0
    for n in range(entries):
        offset = 12 + n * 12
        logical = u32(block, offset)
        encoded_length = u16(block, offset + 4)
        unwritten = encoded_length > 32768
        length = encoded_length - 32768 if unwritten else encoded_length
        physical = u32(block, offset + 8) | (u16(block, offset + 6) << 32)
        if length == 0:
            raise ValueError("zero-length extent")
        if n and logical < last_logical_end:
            raise ValueError("overlapping or unordered extents")
        if physical == 0 or physical + length > TOTAL_BLOCKS:
            raise ValueError("extent points outside filesystem")
        last_logical_end = logical + length
        extents.append(Extent(logical, length, physical, unwritten))
    if extents:
        reasons.append(f"{len(extents)} bounded leaf extent(s)")
    return depth, entries, extents, reasons


def plausible_timestamp(value: int, now: int) -> bool:
    # ext4 dates can predate the filesystem, so use a deliberately broad range.
    return 315_532_800 <= value <= now + 366 * 24 * 60 * 60  # 1980..next year


def parse_inode(
    raw: bytes,
    inode_number: int,
    group: int,
    index: int,
    image_offset: int,
    min_score: int,
    now: int,
) -> Candidate | None:
    mode = u16(raw, 0)
    file_type = stat.S_IFMT(mode)
    kind = KNOWN_TYPES.get(file_type)
    if kind is None:
        return None

    links = u16(raw, 26)
    size_lo = u32(raw, 4)
    size_high = u32(raw, 108) if file_type == stat.S_IFREG else 0
    size = size_lo | (size_high << 32)
    atime, ctime, mtime, dtime = (u32(raw, p) for p in (8, 12, 16, 20))
    blocks_512 = u32(raw, 28)
    flags = u32(raw, 32)
    reasons: list[str] = [f"valid inode type: {kind}"]
    score = 2

    if 0 < links <= 65_000:
        score += 1
        reasons.append("plausible nonzero link count")
    else:
        return None

    timestamps = (atime, ctime, mtime)
    plausible_times = sum(plausible_timestamp(value, now) for value in timestamps)
    if plausible_times >= 2:
        score += 2
        reasons.append(f"{plausible_times}/3 plausible timestamps")
    elif plausible_times == 1:
        score += 1
        reasons.append("1/3 plausible timestamps")

    if dtime == 0:
        score += 1
        reasons.append("not marked deleted")

    if kind == "directory" and size and size % BLOCK_SIZE == 0:
        score += 1
        reasons.append("directory size is block-aligned")
    elif kind == "file" and (size > 0 or blocks_512 > 0):
        score += 1
        reasons.append("file has nonzero size or allocated blocks")
    elif kind == "symlink" and 0 < size <= 4096:
        score += 1
        reasons.append("plausible symlink size")

    extent_depth: int | None = None
    extent_entries: int | None = None
    extents: list[Extent] = []
    if flags & EXT4_EXTENTS_FL:
        try:
            extent_depth, extent_entries, extents, extent_reasons = (
                parse_extent_root(raw[40:100])
            )
        except ValueError:
            return None
        score += 3
        reasons.extend(extent_reasons)
        if extents:
            score += 1
    elif kind in ("file", "directory") and size > 60:
        # This filesystem advertises EXTENTS. Large ordinary objects without a
        # valid extent root are much more likely to be random/stale bytes.
        return None

    if blocks_512 <= TOTAL_BLOCKS * (BLOCK_SIZE // 512):
        score += 1
        reasons.append("allocated-block count is bounded")
    else:
        return None

    if score < min_score:
        return None

    return Candidate(
        inode=inode_number,
        group=group,
        index_in_group=index,
        image_offset=image_offset,
        kind=kind,
        mode=f"0{mode:o}",
        links=links,
        size=size,
        blocks_512=blocks_512,
        flags=f"0x{flags:08x}",
        atime=atime,
        ctime=ctime,
        mtime=mtime,
        dtime=dtime,
        extent_depth=extent_depth,
        extent_entries=extent_entries,
        extents=[asdict(extent) for extent in extents],
        directory_names=[],
        score=score,
        reasons=reasons,
    )


def read_directory_names(fd: int, extents: list[dict[str, int | bool]]) -> list[str]:
    """Sample names from depth-zero directory extents, without following links."""
    names: list[str] = []
    # At most four blocks per candidate keeps probing bounded.
    remaining_blocks = 4
    for extent in extents:
        if remaining_blocks == 0 or extent["unwritten"]:
            break
        count = min(int(extent["length"]), remaining_blocks)
        offset = FS_START + int(extent["physical_block"]) * BLOCK_SIZE
        data = os.pread(fd, count * BLOCK_SIZE, offset)
        for block_start in range(0, len(data), BLOCK_SIZE):
            block = data[block_start : block_start + BLOCK_SIZE]
            cursor = 0
            while cursor + 8 <= len(block):
                inode = u32(block, cursor)
                record_length = u16(block, cursor + 4)
                name_length = block[cursor + 6]
                if (
                    record_length < 8
                    or record_length % 4
                    or cursor + record_length > len(block)
                    or name_length > record_length - 8
                ):
                    break
                if inode and name_length:
                    raw_name = block[cursor + 8 : cursor + 8 + name_length]
                    name = raw_name.decode("utf-8", errors="backslashreplace")
                    if name not in (".", ".."):
                        names.append(name)
                cursor += record_length
        remaining_blocks -= count
    return names[:100]


def scan(
    image: Path,
    descriptors: list[GroupDescriptor],
    start_group: int,
    end_group: int,
    group_step: int,
    min_score: int,
    inspect_directories: bool,
    progress: bool,
    stats: ScanStats,
    kinds: set[str] | None,
) -> Iterator[Candidate]:
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    fd = os.open(image, flags)
    try:
        image_size = os.fstat(fd).st_size
        now = int(dt.datetime.now(tz=dt.timezone.utc).timestamp())
        table_size = INODE_SIZE * INODES_PER_GROUP
        for group in range(start_group, end_group + 1, group_step):
            gd = descriptors[group]
            table_offset = FS_START + gd.inode_table_block * BLOCK_SIZE
            if table_offset < FS_START or table_offset + table_size > image_size:
                print(
                    f"warning: group {group}: inode table lies outside image",
                    file=sys.stderr,
                )
                continue
            raw_table = os.pread(fd, table_size, table_offset)
            if len(raw_table) != table_size:
                print(f"warning: short read for group {group}", file=sys.stderr)
                continue
            stats.groups_read += 1
            if not any(raw_table):
                stats.zero_tables += 1
                if progress:
                    print(
                        f"group {group}: zero-filled inode table; "
                        f"table offset {table_offset}",
                        file=sys.stderr,
                        flush=True,
                    )
                continue
            stats.nonzero_tables += 1
            hits = 0
            for index in range(INODES_PER_GROUP):
                offset = index * INODE_SIZE
                raw_inode = raw_table[offset : offset + INODE_SIZE]
                if any(raw_inode):
                    stats.nonzero_inode_slots += 1
                else:
                    continue
                if u16(raw_inode, 0):
                    stats.nonzero_modes += 1
                if raw_inode[40:42] == b"\x0a\xf3":
                    stats.extent_magics += 1
                inode_number = group * INODES_PER_GROUP + index + 1
                candidate = parse_inode(
                    raw_inode,
                    inode_number,
                    group,
                    index,
                    table_offset + offset,
                    min_score,
                    now,
                )
                if candidate is None:
                    continue
                if kinds is not None and candidate.kind not in kinds:
                    continue
                if inspect_directories and candidate.kind == "directory":
                    candidate.directory_names = read_directory_names(
                        fd, candidate.extents
                    )
                    if candidate.directory_names:
                        candidate.score += 2
                        candidate.reasons.append("valid-looking directory entries")
                hits += 1
                stats.candidates += 1
                yield candidate
            if progress:
                print(
                    f"group {group}: {hits} candidate(s); "
                    f"table offset {table_offset}",
                    file=sys.stderr,
                    flush=True,
                )
    finally:
        os.close(fd)


def candidate_row(candidate: Candidate) -> dict[str, object]:
    row = asdict(candidate)
    row["extents"] = json.dumps(row["extents"], separators=(",", ":"))
    row["directory_names"] = json.dumps(
        row["directory_names"], ensure_ascii=False, separators=(",", ":")
    )
    row["reasons"] = "; ".join(candidate.reasons)
    return row


def write_candidates(
    candidates: Iterable[Candidate],
    output: TextIO,
    output_format: str,
    compact: bool,
) -> int:
    count = 0
    writer: csv.DictWriter | None = None
    for candidate in candidates:
        if compact:
            value = {
                "inode": candidate.inode,
                "group": candidate.group,
                "index_in_group": candidate.index_in_group,
                "image_offset": candidate.image_offset,
                "kind": candidate.kind,
                "size": candidate.size,
                "flags": candidate.flags,
                "extent_depth": candidate.extent_depth,
                "extent_entries": candidate.extent_entries,
            }
        else:
            value = asdict(candidate)
        if output_format == "jsonl":
            print(json.dumps(value, ensure_ascii=False), file=output)
        else:
            row = value if compact else candidate_row(candidate)
            if writer is None:
                writer = csv.DictWriter(output, fieldnames=list(row))
                writer.writeheader()
            writer.writerow(row)
        count += 1
    return count


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", type=Path, default=Path("backup.img"))
    parser.add_argument("--gdt", type=Path, default=Path("gdt.bin"))
    parser.add_argument("--start-group", type=int, default=64)
    parser.add_argument("--end-group", type=int, default=127)
    parser.add_argument(
        "--group-step",
        type=int,
        default=1,
        help="scan every Nth group within the range (default: 1)",
    )
    parser.add_argument(
        "--min-score",
        type=int,
        default=8,
        help="minimum plausibility score (default: 8)",
    )
    parser.add_argument(
        "--inspect-directories",
        action="store_true",
        help="read up to four data blocks for depth-zero directory candidates",
    )
    parser.add_argument("--format", choices=("jsonl", "csv"), default="jsonl")
    parser.add_argument(
        "--kind",
        dest="kinds",
        action="append",
        choices=tuple(KNOWN_TYPES.values()),
        help="emit only this inode kind; may be repeated",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="omit fields not needed by scan_directory_entries.py",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="write report here; without this option results go to stdout",
    )
    parser.add_argument("--no-progress", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        descriptors = parse_gdt(args.gdt)
        if args.start_group < 0 or args.end_group < args.start_group:
            raise ValueError("invalid group range")
        if args.group_step < 1:
            raise ValueError("group-step must be at least 1")
        if args.end_group >= len(descriptors):
            raise ValueError(
                f"end group {args.end_group} exceeds saved GDT maximum "
                f"{len(descriptors) - 1}"
            )
        if not 0 <= args.min_score <= 12:
            raise ValueError("min-score must be between 0 and 12")

        stats = ScanStats()
        candidates = scan(
            args.image,
            descriptors,
            args.start_group,
            args.end_group,
            args.group_step,
            args.min_score,
            args.inspect_directories,
            not args.no_progress,
            stats,
            set(args.kinds) if args.kinds else None,
        )
        if args.output:
            # The image itself remains read-only; only this explicit report path
            # is created/truncated.
            with args.output.open("w", encoding="utf-8", newline="") as output:
                count = write_candidates(
                    candidates, output, args.format, args.compact
                )
        else:
            count = write_candidates(
                candidates, sys.stdout, args.format, args.compact
            )
        print(f"total candidates: {count}", file=sys.stderr)
        print(
            "scan summary: "
            f"groups_read={stats.groups_read} "
            f"zero_tables={stats.zero_tables} "
            f"nonzero_tables={stats.nonzero_tables} "
            f"nonzero_inode_slots={stats.nonzero_inode_slots} "
            f"nonzero_modes={stats.nonzero_modes} "
            f"extent_magics={stats.extent_magics}",
            file=sys.stderr,
        )
        return 0
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
