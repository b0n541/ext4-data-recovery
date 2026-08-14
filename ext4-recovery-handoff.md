# ext4 Recovery Handoff — `backup.img`

_Last updated: 2026-08-07_

## 1. Goal and safety constraints

Goal: recover as much as possible from a ~5 TB HDD whose beginning was overwritten by Ubuntu Startup Disk Creator.

Work **only on the raw image** (`backup.img`), never on the original HDD.

Important safety rules:

- Do not write to the original HDD.
- Do not mount the original HDD or the master image read/write.
- Do not run destructive/repairing commands such as `e2fsck -y` against the master image.
- Any future filesystem reconstruction should be done on a disposable copy, sparse clone, or overlay.
- The GPT/ISO9660 structures currently visible at the beginning of the image belong to the Ubuntu installer overwrite, not to the original filesystem.

---

## 2. Original disk / image facts

Known from the recovery session:

- Raw image: `backup.img`
- Image was created with `dd` and is uncompressed.
- Image size observed: **5,000,947,302,400 bytes** (~4.55 TiB).
- Original disk had one Linux partition, `/dev/sda1`.
- Original filesystem was ext4.
- Original volume label: **`backup`**.
- Contents included photos, MP3s, videos, and Déjà Dup-style backup data.
- The beginning of the disk was overwritten by an Ubuntu installer image.
- Current beginning of the image identifies as ISO9660, label `Ubuntu 24.04.4 LTS amd64`, with an installer GPT.
- The Ubuntu data occupies roughly the first several GiB. Treat the first **8 GiB** as unsafe when choosing metadata to inspect, even though the obvious installer partition was around 6.2 GiB.

TestDisk independently suggested an original Linux partition beginning around sector **2048**.

---

## 3. Recovered ext4 backup superblock

A custom scanner searched for `0xEF53` and validated candidate ext4 superblocks using multiple fields.

The important valid candidate is at absolute image offset:

```text
SUPERBLOCK_OFFSET = 2,097,153,048,576
hex               = 0x1e848100000
```

Decoded values:

```text
UUID             = b5441c12-40ff-40be-b00b-6b7338f46579
Volume label     = backup
Revision         = 1
Block size       = 4096
Total blocks     = 1,220,934,144
Total inodes     = 152,616,960
Inode size       = 256
first_data_block = 0
log_block_size   = 2
blocks_per_group = 32768
inodes_per_group = 4096
Journal inode    = 8
Descriptor size  = 0
First meta_bg    = 0
State            = 0x0
Errors behavior  = 1
Mount count      = 0
Max mounts       = 65535
```

`Descriptor size = 0` means the filesystem uses the legacy **32-byte group descriptor** size. The filesystem does not have the ext4 `64BIT` incompat feature.

### Feature masks

```text
feature_compat   = 0x0000003c
feature_incompat = 0x00000242
feature_ro       = 0x0000007b
```

Decoded features:

```text
compat:
  HAS_JOURNAL
  EXT_ATTR
  RESIZE_INODE
  DIR_INDEX

incompat:
  FILETYPE
  EXTENTS
  FLEX_BG

ro-compatible:
  SPARSE_SUPER
  LARGE_FILE
  HUGE_FILE
  GDT_CSUM
  DIR_NLINK
  EXTRA_ISIZE
```

These values were re-run and confirmed after discovering that one earlier diagnostic accidentally decoded `gdt.bin` as though it were a superblock.

---

## 4. Filesystem geometry

Constants to use from now on:

```python
FS_START = 1_048_576
BLOCK_SIZE = 4096
BLOCKS_PER_GROUP = 32_768
INODES_PER_GROUP = 4096
INODE_SIZE = 256
GROUP_DESC_SIZE = 32
```

Derived values:

```text
block-group size = 32768 * 4096
                 = 134,217,728 bytes
                 = 128 MiB

inode table per group = 4096 * 256
                      = 1,048,576 bytes
                      = 256 filesystem blocks
```

The filesystem contains approximately **37,260 block groups**.

The filesystem byte size from the superblock is:

```text
1,220,934,144 * 4096
= 5,000,946,253,824 bytes
```

Adding the recovered filesystem start:

```text
1,048,576 + 5,000,946,253,824
= 5,000,947,302,400 bytes
```

This exactly matches the observed size of `backup.img`. This is one of the strongest consistency checks that the recovered superblock belongs to the original filesystem.

---

## 5. Why `FS_START = 1,048,576` is effectively confirmed

The backup superblock lies in ext4 block group:

```text
15625
```

because:

```python
GROUP_SIZE = 32768 * 4096

(2_097_153_048_576 - 1_048_576) // GROUP_SIZE
# 15625
```

and:

```text
15625 = 5^6
```

That is significant because the filesystem has `SPARSE_SUPER`; powers of 3, 5, and 7 are standard sparse-super backup groups.

Therefore the backup superblock at ~2 TiB is exactly where an ext4 sparse backup superblock is expected if the filesystem begins at:

```text
byte   1,048,576
sector 2,048   (512-byte sectors)
```

This also independently agrees with TestDisk.

### Critical address conversion

All block numbers stored in the GDT are relative to the **original filesystem start**, not to the location of the backup superblock.

Always use:

```python
def block_to_offset(block: int) -> int:
    return FS_START + block * BLOCK_SIZE
```

Do **not** use the backup-superblock offset as the base for filesystem block numbers.

---

## 6. Group Descriptor Table (GDT)

A GDT block was extracted immediately following the backup superblock and decoded as 32-byte descriptors.

The pattern is strongly consistent with ext4 `FLEX_BG`.

Representative entries:

```text
Grp     BlkBmp     InoBmp     InoTbl  FreeBlk  FreeIno  Dirs  Flg
  0       1025       1041       1057    27609     4085     2  0x00
  1       1026       1042       1313    31743     4096     0  0x03
  2       1027       1043       1569    32768     4096     0  0x03
  ...
 15       1040       1056       4897    32768     4096     0  0x03

 16     524288     524304     524320    28640     4096     0  0x01
 17     524289     524305     524576    32768     4096     0  0x03
 ...
 31     524303     524319     528160    32768     4096     0  0x03

 32    1048576    1048592    1048608    28640     4096     0  0x01
 33    1048577    1048593    1048864    32768     4096     0  0x03
 ...
 39    1048583    1048599    1050400    32768     4096     0  0x03
```

### FLEX_BG pattern

Every 16 groups, metadata is packed into a new flex group:

```text
group  0 start block =       0
group 16 start block =  524288
group 32 start block = 1048576
```

because:

```text
16 * 32768 = 524288
32 * 32768 = 1048576
```

For flex group 0, the first 16 block bitmaps occupy blocks 1025–1040, the inode bitmaps occupy 1041–1056, and the group inode tables begin at 1057 and continue in 256-block chunks.

This is highly coherent ext4 metadata rather than a random false-positive signature.

### Group descriptor flags

Relevant standard flags:

```text
0x01 = EXT4_BG_INODE_UNINIT
0x02 = EXT4_BG_BLOCK_UNINIT
0x04 = EXT4_BG_INODE_ZEROED
```

Thus a descriptor with `Flg=0x03` generally describes an unused/uninitialized group with both inode and block bitmap marked uninitialized.

When searching for surviving allocated inodes, prefer descriptors with:

```text
FreeIno < 4096
```

and where the inode-uninitialized flag (`0x01`) is not set.

---

## 7. Important correction: the earlier inode-table extraction used the wrong base

An earlier calculation incorrectly used:

```text
backup superblock location - 1024
```

as though the recovered superblock were the primary superblock.

That produced offsets around 2 TiB for group-0 structures. This was wrong because the recovered superblock is a **backup superblock in group 15625**.

The uploaded `inode_table.bin` extracted using that incorrect address was all-zero at inode #2, but that file does **not** represent the real group-0 inode table and should not be used as evidence about inode #2.

The correct formula is:

```python
absolute_offset = 1_048_576 + filesystem_block * 4096
```

---

## 8. Actual group-0 inode table and root inode

From the GDT:

```text
group 0 inode table block = 1057
```

Therefore the actual inode table begins at:

```python
1_048_576 + 1057 * 4096
# 5_378_048
```

So:

```text
group-0 inode table start = byte 5,378,048
inode-table size          = 1,048,576 bytes
inode-table end           = byte 6,426,624 (exclusive)
```

Ext4 inode #2 is the root directory `/`.

With 256-byte inodes, inode #2 begins at:

```text
5,378,048 + 256
= 5,378,304
```

This location is well inside the part of the disk overwritten by the Ubuntu image. Therefore the original root inode and group-0 inode table are **very likely overwritten**.

Important implication: backup superblocks and backup GDTs do **not** contain backup copies of inode tables. Later inode tables may survive, but inode #2 itself is not replicated by ext4 backup metadata.

---

## 9. Parser implementation currently known-good

The validated superblock parser used these offsets:

```python
def check_superblock(sb):
    magic = le16(sb, 56)
    if magic != 0xEF53:
        return None

    inodes = le32(sb, 0)
    blocks_lo = le32(sb, 4)
    log_block_size = le32(sb, 24)
    blocks_per_group = le32(sb, 32)
    inodes_per_group = le32(sb, 40)
    rev = le32(sb, 76)
    inode_size = le16(sb, 88)

    if inodes == 0 or blocks_lo == 0:
        return None
    if log_block_size > 6:
        return None

    blocksize = 1024 << log_block_size

    if blocksize not in (1024, 2048, 4096, 8192, 16384, 32768, 65536):
        return None

    if inode_size not in (128, 256, 512, 1024, 2048, 4096):
        return None

    if blocks_per_group == 0 or inodes_per_group == 0:
        return None
    if rev > 2:
        return None

    fs_uuid = uuid.UUID(bytes=sb[104:120])

    return {
        "blocksize": blocksize,
        "inodes": inodes,
        "blocks": blocks_lo,
        "blocks_per_group": blocks_per_group,
        "inodes_per_group": inodes_per_group,
        "inode_size": inode_size,
        "revision": rev,
        "uuid": str(fs_uuid),
    }
```

Additional validated field offsets:

```python
first_data_block = le32(sb, 20)   # 0x14
log_block_size   = le32(sb, 24)   # 0x18
blocks_per_group = le32(sb, 32)   # 0x20
inodes_per_group = le32(sb, 40)   # 0x28

feature_compat   = le32(sb, 92)   # 0x5c
feature_incompat = le32(sb, 96)   # 0x60
feature_ro       = le32(sb, 100)  # 0x64
```

A diagnostic once printed:

```text
blocks_per_group = 1026
inodes_per_group = 1313
log_block_size   = 0
```

Those were not real superblock values: the code was accidentally reading the beginning of `gdt.bin`. The numbers `1026` and `1313` correspond directly to group-1 GDT fields, which exposed the buffer mix-up.

---

## 10. Recommended next IDE step

Do **not** reconstruct the filesystem yet.

First prove that inode metadata beyond the Ubuntu overwrite survives.

The first `gdt.bin` block contains:

```text
4096 / 32 = 128 group descriptors
```

so groups **0–127** can already be inspected from that file.

### Step A — find an allocated inode group safely beyond the overwrite

Scan descriptors roughly in groups **64–127** (or preferably 80–127 for additional margin) and look for a group satisfying:

```python
free_inodes < INODES_PER_GROUP
```

and preferably:

```python
(flags & 0x01) == 0
```

Example selection code conceptually:

```python
for group_no, gd in enumerate(descriptors):
    if group_no < 80:
        continue

    has_allocated_inodes = gd.free_inodes < INODES_PER_GROUP
    inode_table_initialized = (gd.flags & 0x01) == 0

    if has_allocated_inodes and inode_table_initialized:
        print(group_no, gd)
```

Do not blindly choose group 96 if its descriptor says all 4096 inodes are free; choose a group whose GDT metadata indicates actual allocated inodes.

### Step B — calculate the selected inode-table offset

For a selected descriptor:

```python
FS_START = 1_048_576
BLOCK_SIZE = 4096
INODE_SIZE = 256
INODES_PER_GROUP = 4096


def block_to_offset(block: int) -> int:
    return FS_START + block * BLOCK_SIZE

inode_table_offset = block_to_offset(gd.inode_table)
print(inode_table_offset)
```

### Step C — extract the inode table from `backup.img`

One full group's inode table is exactly 1 MiB:

```text
4096 inodes * 256 bytes = 1,048,576 bytes
```

Example read-only extraction:

```bash
dd if=backup.img \
   bs=1 \
   skip=<inode_table_offset> \
   count=1048576 \
   of=inode_table_group_<N>.bin \
   status=progress
```

Or initially extract only a few 4096-byte blocks if the goal is just structural validation.

### Step D — decode allocated inodes

For each 256-byte inode, validate at least:

- `i_mode` / file type and permissions
- `i_links_count`
- `i_size_lo` (+ high size where applicable)
- timestamps
- `i_blocks_lo`
- `i_flags`
- the 60-byte `i_block` area
- for extent-based inodes, extent header magic `0xF30A`

Since this filesystem has the `EXTENTS` incompat feature, ordinary files/directories are expected to use extent trees frequently.

A convincing surviving inode should have mutually coherent mode, link count, size, timestamps and extent header rather than merely one plausible field.

---

## 11. What a successful later-group inode test would prove

If one or more later inode tables contain coherent allocated inodes, then:

- the backup superblock is useful, not merely syntactically valid;
- the backup GDT points to surviving original metadata;
- files and directories whose inode metadata resides beyond the overwritten region may be recoverable with metadata, names, timestamps and extents;
- metadata-oriented recovery remains preferable to raw file carving.

However, because the original root inode (#2) is almost certainly overwritten, full restoration of the original directory hierarchy cannot be assumed. Surviving directory inodes and directory data blocks may still permit substantial reconstruction.

---

## 12. If groups 80–127 contain no allocated inodes

Do not conclude that inode metadata is gone.

The first 4096-byte GDT block represents only groups 0–127. There are ~37,260 groups in the filesystem.

With 32-byte descriptors:

```text
128 descriptors per 4096-byte GDT block
```

The complete descriptor table needs approximately:

```text
37,260 * 32 = 1,192,320 bytes
ceil(1,192,320 / 4096) = 292 blocks
```

The backup GDT copy following the recovered backup superblock can therefore be decoded across additional GDT blocks to locate later groups with allocated inodes.

Before making assumptions about exact reserved-GDT layout or performing reconstruction, validate the relevant descriptor blocks and their checksums.

---

## 13. Recovery strategy from here

Current recommended order:

1. **Preserve master image unchanged.**
2. Decode enough of the backup GDT to find groups with surviving allocated inodes beyond the overwrite.
3. Extract and validate several such inode tables.
4. Decode a sample of regular-file and directory inodes and their extents.
5. Follow those extents into directory/data blocks and verify actual filenames/content.
6. Only after the metadata path is proven, consider constructing a disposable working filesystem image with restored primary superblock/GDT metadata.
7. If using `e2fsck`, `debugfs`, or similar repair/reconstruction tools, use only a copy/overlay and inspect proposed changes before accepting them.
8. Keep raw carving tools such as PhotoRec as a fallback; carving can recover content but normally loses original names and directory structure.

---

## 14. Current confidence / conclusions

### Strongly established

- The original filesystem was ext4 and labeled `backup`.
- The recovered superblock at `2,097,153,048,576` is a genuine backup superblock from that filesystem.
- Block size is 4096.
- Blocks/group is 32768.
- Inodes/group is 4096.
- Inode size is 256.
- The filesystem uses `FLEX_BG`, `EXTENTS`, `SPARSE_SUPER`, `GDT_CSUM`, etc.
- The recovered GDT is internally coherent.
- Original filesystem start is **1,048,576 bytes / sector 2048**.
- The filesystem's calculated end exactly matches the raw disk image size.
- Primary superblock/GDT and group-0 inode table reside in the overwritten region.
- The earlier ~2 TiB inode-table extraction used an incorrect base and must be ignored for group-0 analysis.

### Likely but still to be tested

- Later inode tables survived because most of the 5 TB disk was not overwritten.
- Many file data extents survived.
- Some directory metadata and names can probably be recovered from later inode/directory blocks.

### Not yet established

- How much of the original directory tree can be reconstructed.
- Which later groups contain useful allocated inodes.
- Whether surviving directory inodes provide enough links to rebuild hierarchy despite losing inode #2.
- Whether an `e2fsck`-assisted reconstruction will be useful or whether a custom metadata walker will be safer/easier.

---

## 15. Minimal constants block for the IDE project

```python
IMAGE = "backup.img"

IMAGE_SIZE = 5_000_947_302_400
FS_START = 1_048_576

SUPERBLOCK_OFFSET = 2_097_153_048_576
SUPERBLOCK_GROUP = 15_625

BLOCK_SIZE = 4096
BLOCKS_PER_GROUP = 32_768
INODES_PER_GROUP = 4096
INODE_SIZE = 256
GROUP_DESC_SIZE = 32

TOTAL_BLOCKS = 1_220_934_144
TOTAL_INODES = 152_616_960

FS_UUID = "b5441c12-40ff-40be-b00b-6b7338f46579"
VOLUME_LABEL = "backup"


def block_to_offset(block: int) -> int:
    return FS_START + block * BLOCK_SIZE


def group_start_block(group: int) -> int:
    return group * BLOCKS_PER_GROUP


def group_start_offset(group: int) -> int:
    return block_to_offset(group_start_block(group))
```

This constants block should be the basis for all further absolute-offset calculations.
