"""Strict read-only BSD disklabel parser for classic little-endian layouts.

The parser recognises the common BSD DISKMAGIC pair, bounded partition arrays,
and the XOR checksum used by BSD disklabel implementations. It does not write
labels and does not attempt to infer an unknown disklabel variant.
"""
from __future__ import annotations

import struct
from typing import Any

DISKMAGIC = 0x82564557
MAGIC2_OFFSET = 132
CHECKSUM_OFFSET = 136
NPARTITIONS_OFFSET = 138
PARTITIONS_OFFSET = 148
PARTITION_ENTRY_SIZE = 16
MAX_PARTITIONS = 52
MIN_SECTOR_SIZE = 512
MAX_SECTOR_SIZE = 65536
MAX_LABEL_BYTES = PARTITIONS_OFFSET + MAX_PARTITIONS * PARTITION_ENTRY_SIZE

BSD_FILESYSTEM_TYPES = {
    0: "unused",
    1: "swap",
    2: "Version 6",
    3: "Version 7",
    4: "System V",
    5: "4.1BSD",
    6: "Eighth Edition",
    7: "4.2BSD",
    8: "MSDOS",
    9: "4.4LFS",
    10: "unknown",
    11: "HPFS",
    12: "ISO9660",
    13: "boot",
    14: "vinum",
    15: "raid",
    16: "Filecore",
    17: "EXT2FS",
    18: "NTFS",
    20: "ccd",
    21: "jfs",
    22: "HAMMER",
    23: "HAMMER2",
    24: "UDF",
    26: "EFS",
    28: "ZFS",
}


def _extent(start_bytes: int, size_bytes: int) -> dict[str, int]:
    return {"start_bytes": start_bytes, "size_bytes": size_bytes}


def _xor_checksum(data: bytes, endian: str) -> int:
    if len(data) % 2:
        return -1
    value = 0
    for offset in range(0, len(data), 2):
        value ^= struct.unpack_from(endian + "H", data, offset)[0]
    return value


def _decode_text(data: bytes) -> str:
    return data.split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()


def _result(label_offset: int, warnings: list[str] | None = None) -> dict[str, Any]:
    return {
        "style": "BSD Disklabel（结构异常）",
        "partitions": [],
        "metadata": {
            "geometry_verified": False,
            "warnings": list(warnings or []),
            "label_offset_bytes": label_offset,
            "metadata_extents": [],
        },
    }


def _candidate_offsets(logical_sector_size: int) -> list[int]:
    # FreeBSD/NetBSD conventionally place the label at block 1, offset 0.
    # Older BSD implementations may place it in block 0 at a controller-
    # specific offset (commonly 64 bytes). Keep this probe list deliberately
    # short; a magic hit still must pass all structural checks.
    offsets = [64, 128, 0x1C0, logical_sector_size, logical_sector_size + 64]
    return list(dict.fromkeys(offset for offset in offsets if offset >= 0))


def parse_bsd_disklabel(
    raw_disk,
    disk_size_bytes: int,
    logical_sector_size: int = 512,
    label_offsets: list[int] | tuple[int, ...] | None = None,
    *,
    parent_start_bytes: int = 0,
    parent_size_bytes: int | None = None,
    offset_mode: str = "absolute",
    parent_partition_number: int | None = None,
) -> dict[str, Any] | None:
    """Parse a standalone or MBR-nested BSD disklabel without writing.

    FreeBSD disklabels with a zero-offset 'c' partition use offsets relative
    to the enclosing MBR slice. OpenBSD and NetBSD offsets are interpreted as
    absolute disk-sector offsets, matching the Linux BSD-subpartition reader.
    All nested entries are still constrained to the enclosing MBR extent.
    """
    try:
        disk_size = int(disk_size_bytes)
        logical_sector = int(logical_sector_size)
        parent_start = int(parent_start_bytes)
        parent_size = disk_size - parent_start if parent_size_bytes is None else int(parent_size_bytes)
    except (TypeError, ValueError):
        return None
    if disk_size <= 0 or logical_sector < MIN_SECTOR_SIZE or logical_sector > MAX_SECTOR_SIZE:
        return None
    if logical_sector & (logical_sector - 1):
        return None
    parent_end = parent_start + parent_size
    if (
        parent_start < 0 or parent_size <= 0 or parent_end > disk_size
        or parent_end <= parent_start or parent_start % logical_sector
    ):
        return None

    offsets = list(label_offsets) if label_offsets is not None else _candidate_offsets(logical_sector)
    found: list[dict[str, Any]] = []

    for candidate in offsets:
        try:
            label_offset = int(candidate)
        except (TypeError, ValueError):
            continue
        if (
            label_offset < parent_start
            or label_offset + PARTITIONS_OFFSET > parent_end
        ):
            continue

        header = raw_disk.read(label_offset, PARTITIONS_OFFSET)
        if len(header) < PARTITIONS_OFFSET:
            continue

        little_magic = struct.unpack_from("<I", header, 0)[0]
        big_magic = struct.unpack_from(">I", header, 0)[0]
        if little_magic == DISKMAGIC:
            endian = "<"
            byte_order = "little"
        elif big_magic == DISKMAGIC:
            endian = ">"
            byte_order = "big"
        else:
            continue

        result = _result(label_offset)
        warnings = result["metadata"]["warnings"]
        magic2 = struct.unpack_from(endian + "I", header, MAGIC2_OFFSET)[0]
        if magic2 != DISKMAGIC:
            # A single magic word in boot code is not enough to classify the
            # device as a disklabel; continue probing other known locations.
            continue

        label_sector_size = struct.unpack_from(endian + "I", header, 40)[0]
        npartitions = struct.unpack_from(endian + "H", header, NPARTITIONS_OFFSET)[0]
        version = struct.unpack_from(endian + "H", header, 114)[0]
        if (
            label_sector_size < MIN_SECTOR_SIZE
            or label_sector_size > MAX_SECTOR_SIZE
            or label_sector_size & (label_sector_size - 1)
        ):
            warnings.append("BSD disklabel sector size is outside the supported power-of-two range")
            found.append(result)
            continue
        if not 0 < npartitions <= MAX_PARTITIONS:
            warnings.append("BSD disklabel partition count is zero or exceeds the parser limit")
            found.append(result)
            continue
        if version not in {0, 1}:
            warnings.append(f"BSD disklabel version {version} is not supported")

        label_bytes = PARTITIONS_OFFSET + npartitions * PARTITION_ENTRY_SIZE
        if label_offset + label_bytes > parent_end:
            warnings.append("BSD disklabel partition array extends beyond its containing disk or slice")
            found.append(result)
            continue
        label = raw_disk.read(label_offset, label_bytes)
        if len(label) != label_bytes:
            warnings.append("BSD disklabel is truncated or unreadable")
            found.append(result)
            continue

        checksum = struct.unpack_from(endian + "H", label, CHECKSUM_OFFSET)[0]
        computed_checksum = _xor_checksum(label, endian)
        if computed_checksum != 0:
            warnings.append("BSD disklabel XOR checksum is invalid")

        if label_sector_size != logical_sector:
            warnings.append(
                "BSD disklabel sector size differs from the device logical sector size"
            )

        c_partition_offset = PARTITIONS_OFFSET + 2 * PARTITION_ENTRY_SIZE
        c_offset_low = struct.unpack_from(endian + "I", label, c_partition_offset + 4)[0]
        c_offset_high = (
            struct.unpack_from(endian + "H", label, c_partition_offset + 8)[0]
            if version == 1 else 0
        )
        c_partition_start = (c_offset_high << 32) | c_offset_low
        use_relative_offsets = bool(
            parent_start > 0 and offset_mode == "freebsd_auto"
            and c_partition_start == 0
        )
        total_sectors = (
            parent_size if use_relative_offsets else disk_size
        ) // label_sector_size
        disk_sectors_low = struct.unpack_from(endian + "I", label, 60)[0]
        disk_sectors_high = struct.unpack_from(endian + "H", label, 112)[0] if version == 1 else 0
        disk_sectors = (disk_sectors_high << 32) | disk_sectors_low
        if disk_sectors and disk_sectors > total_sectors:
            warnings.append("BSD disklabel declared disk size exceeds physical disk or FreeBSD slice capacity")
        if offset_mode not in {"absolute", "freebsd_auto"}:
            warnings.append(f"unknown BSD nested offset mode: {offset_mode}")

        partitions: list[dict[str, Any]] = []
        occupied: list[tuple[int, int, int]] = []
        for index in range(npartitions):
            entry_offset = PARTITIONS_OFFSET + index * PARTITION_ENTRY_SIZE
            size_low, start_low = struct.unpack_from(
                endian + "II", label, entry_offset
            )
            if version == 1:
                start_high, size_high = struct.unpack_from(
                    endian + "HH", label, entry_offset + 8
                )
                start_sector = (start_high << 32) | start_low
                size_sectors = (size_high << 32) | size_low
            else:
                start_sector = start_low
                size_sectors = size_low
            fstype = label[entry_offset + 12]
            if fstype == 0 or size_sectors == 0:
                continue

            end_sector = start_sector + size_sectors
            if end_sector < start_sector:
                warnings.append(f"BSD partition {index + 1} has an invalid sector extent")
                continue

            size_bytes = size_sectors * label_sector_size
            start_bytes = (
                parent_start + start_sector * label_sector_size
                if use_relative_offsets
                else start_sector * label_sector_size
            )
            end_bytes = start_bytes + size_bytes
            if (
                start_bytes < parent_start
                or end_bytes > parent_end
                or end_bytes <= start_bytes
            ):
                if parent_partition_number is None:
                    warnings.append(
                        f"BSD partition {index + 1} exceeds the physical disk capacity"
                    )
                else:
                    warnings.append(
                        f"BSD partition {index + 1} exceeds its containing MBR slice bounds"
                    )
                continue

            metadata_sector_start = (label_offset // logical_sector) * logical_sector
            metadata_sector_end = (
                (label_offset + label_bytes + logical_sector - 1)
                // logical_sector
            ) * logical_sector
            if start_bytes < metadata_sector_end and metadata_sector_start < start_bytes + size_bytes:
                warnings.append(
                    f"BSD partition {index + 1} overlaps the disklabel metadata sector"
                )
            occupied.append((start_bytes, start_bytes + size_bytes, index + 1))
            partitions.append({
                "PartitionNumber": index + 1,
                "BSDPartitionLetter": chr(ord("a") + index) if index < 26 else f"p{index}",
                "Offset": start_bytes,
                "Size": size_bytes,
                "FirstLBA": start_bytes // logical_sector,
                "LastLBA": (end_bytes - 1) // logical_sector,
                "PartitionTypeGuid": "",
                "PartitionTypeName": BSD_FILESYSTEM_TYPES.get(
                    fstype, f"BSD filesystem type {fstype}"
                ),
                "BSDFilesystemType": fstype,
                "DriveLetter": "",
                "Type": "BSD Disklabel",
                "IsLogical": False,
                "IsHidden": False,
                "IsSystem": False,
                "IsBoot": False,
                "NoDefaultDriveLetter": False,
                "IsReadOnly": False,
                "IsOffline": False,
                "_geometry_source": "BSD Disklabel 原始标签",
                "ParentPartitionNumber": parent_partition_number,
                "ParentPartitionType": "MBR BSD slice" if parent_partition_number is not None else "",
                "PartitionDepth": 1 if parent_partition_number is not None else 0,
                "PartitionDisplayNumber": (
                    f"{parent_partition_number}/{chr(ord('a') + index) if index < 26 else f'p{index}'}"
                    if parent_partition_number is not None
                    else chr(ord("a") + index) if index < 26 else f"p{index}"
                ),
            })

        ordered = sorted(occupied)
        previous_end = -1
        previous_number = None
        for start_bytes, end_bytes, partition_number in ordered:
            if start_bytes < previous_end:
                warnings.append(
                    f"BSD partition {partition_number} overlaps a previous partition"
                    + (
                        f" (partition {previous_number})"
                        if previous_number is not None else ""
                    )
                )
            previous_end = max(previous_end, end_bytes)
            previous_number = partition_number

        metadata_start = (label_offset // logical_sector) * logical_sector
        metadata_end = (
            (label_offset + label_bytes + logical_sector - 1) // logical_sector
        ) * logical_sector
        metadata = result["metadata"]
        metadata.update({
            "byte_order": byte_order,
            "nested": parent_partition_number is not None,
            "parent_start_bytes": parent_start if parent_partition_number is not None else None,
            "parent_size_bytes": parent_size if parent_partition_number is not None else None,
            "parent_partition_number": parent_partition_number,
            "partition_offsets_relative": use_relative_offsets,
            "version": version,
            "supports_64bit_partition_extents": version == 1,
            "label_sector_size": label_sector_size,
            "logical_sector_size": logical_sector,
            "partition_count": npartitions,
            "label_checksum": checksum,
            "computed_checksum": computed_checksum,
            "checksum_valid": computed_checksum == 0,
            "disk_type": struct.unpack_from(endian + "H", label, 4)[0],
            "disk_name": _decode_text(label[8:24]),
            "pack_name": _decode_text(label[24:40]),
            "declared_disk_sectors": disk_sectors,
            "label_bytes": label_bytes,
            "usable_start_bytes": metadata_end,
            "usable_end_bytes": parent_end,
            "metadata_extents": [
                _extent(metadata_start, metadata_end - metadata_start)
            ],
        })
        result["partitions"] = partitions
        if not warnings:
            result["style"] = "BSD Disklabel"
            metadata["geometry_verified"] = True
        found.append(result)

    if not found:
        return None
    if len(found) > 1:
        ambiguous = _result(-1, [
            "multiple BSD disklabel signatures were found; label selection is ambiguous"
        ])
        ambiguous["metadata"]["candidate_offsets"] = [
            item["metadata"]["label_offset_bytes"] for item in found
        ]
        return ambiguous
    return found[0]
