"""Strict read-only Solaris VTOC8/VTOC16 parser.

The parser handles the two Sun disk-label layouts described by the Solaris
on-disk structures: legacy VTOC8 at byte offset 0, and VTOC16 at one logical
device sector. It validates the 512-byte label magic and XOR checksum before
trusting any slice geometry. It never writes to the device.
"""
from __future__ import annotations

import struct
from typing import Any

DKL_MAGIC = 0xDABE
VTOC_SANITY = 0x600DDEEE
LABEL_SIZE = 512
CHECKSUM_OFFSET = 510
MAGIC_OFFSET = 508

# Legacy VTOC8 (SunOS/Solaris): sector 0, CHS-based cylinder offsets.
V8_VERSION_OFFSET = 128
V8_VOLUME_OFFSET = 132
V8_NPARTS_OFFSET = 140
V8_TAGS_OFFSET = 142
V8_SANITY_OFFSET = 186
V8_NHEAD_OFFSET = 436
V8_NSECT_OFFSET = 438
V8_PARTITIONS_OFFSET = 444
V8_PARTITION_SIZE = 8
V8_PARTITION_LIMIT = 8

# VTOC16 (SVR4): sector 1, direct 32-bit sector offsets.
V16_SANITY_OFFSET = 12
V16_VERSION_OFFSET = 16
V16_VOLUME_OFFSET = 20
V16_SECTOR_SIZE_OFFSET = 28
V16_NPARTS_OFFSET = 30
V16_PARTITIONS_OFFSET = 72
V16_PARTITION_SIZE = 12
V16_PARTITION_LIMIT = 16
V16_NHEAD_OFFSET = 468
V16_NSECT_OFFSET = 472

MIN_SECTOR_SIZE = 512
MAX_SECTOR_SIZE = 65536

SOLARIS_TAG_NAMES = {
    0: "未分配",
    1: "引导",
    2: "根文件系统",
    3: "交换空间",
    4: "用户数据",
    5: "整盘备份（whole disk）",
    6: "stand",
    7: "var",
    8: "home",
    9: "交替扇区",
    10: "缓存",
    11: "保留",
}


def _decode_text(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()


def _xor_checksum(label: bytes) -> int:
    """Return the big-endian XOR of all 256 16-bit words in the label."""
    if len(label) != LABEL_SIZE:
        return -1
    value = 0
    for offset in range(0, LABEL_SIZE, 2):
        value ^= struct.unpack_from(">H", label, offset)[0]
    return value


def _base_result(variant: str, label_offset: int) -> dict[str, Any]:
    return {
        "style": f"Solaris {variant}（结构异常）",
        "partitions": [],
        "metadata": {
            "geometry_verified": False,
            "warnings": [],
            "variant": variant,
            "label_offset_bytes": label_offset,
            "label_size_bytes": LABEL_SIZE,
            "metadata_extents": [
                {"start_bytes": label_offset, "size_bytes": LABEL_SIZE}
            ],
        },
    }


def _tag_name(tag: int) -> str:
    return SOLARIS_TAG_NAMES.get(tag, f"Solaris 分区标签 {tag}")


def _add_partition(
    *,
    partitions: list[dict[str, Any]],
    occupied: list[tuple[int, int, int]],
    warnings: list[str],
    index: int,
    start_sector: int,
    size_sectors: int,
    sector_size: int,
    tag: int,
    flags: int,
    total_sectors: int,
    variant: str,
    parent_start_bytes: int = 0,
) -> None:
    if size_sectors == 0:
        return

    end_sector = start_sector + size_sectors
    if end_sector < start_sector or end_sector > total_sectors:
        warnings.append(
            f"Solaris slice s{index} extends beyond the physical disk capacity"
        )
        return

    # Solaris tag 5 is the conventional whole-disk/back-up slice, not a
    # separately allocatable data slice. Validate its range, then omit it
    # from the ordinary data partition list.
    if tag == 5:
        return

    start_bytes = parent_start_bytes + start_sector * sector_size
    size_bytes = size_sectors * sector_size
    occupied.append((start_bytes, start_bytes + size_bytes, index + 1))
    partitions.append({
        "PartitionNumber": index + 1,
        "SolarisSlice": f"s{index}",
        "Offset": start_bytes,
        "Size": size_bytes,
        "FirstLBA": start_bytes // sector_size,
        "LastLBA": (start_bytes + size_bytes - 1) // sector_size,
        "PartitionTypeGuid": "",
        "PartitionTypeName": _tag_name(tag),
        "SolarisTag": tag,
        "SolarisFlags": flags,
        "DriveLetter": "",
        "Type": f"Solaris {variant}",
        "IsLogical": False,
        "IsHidden": False,
        "IsSystem": tag in {1, 2},
        "IsBoot": tag == 1,
        "NoDefaultDriveLetter": False,
        "IsReadOnly": False,
        "IsOffline": False,
        "_geometry_source": f"Solaris {variant} 原始磁盘标签",
    })


def _check_overlaps(
    occupied: list[tuple[int, int, int]], warnings: list[str]
) -> None:
    ordered = sorted(occupied)
    previous_end = -1
    previous_number: int | None = None
    for start, end, number in ordered:
        if start < previous_end:
            warnings.append(
                f"Solaris slice s{number} overlaps a previous slice"
                + (f" (slice s{previous_number})" if previous_number is not None else "")
            )
        previous_end = max(previous_end, end)
        previous_number = number


def _parse_vtoc8(
    label: bytes,
    label_offset: int,
    disk_size_bytes: int,
    logical_sector_size: int,
    parent_start_bytes: int = 0,
) -> dict[str, Any]:
    result = _base_result("VTOC8", label_offset)
    metadata = result["metadata"]
    warnings = metadata["warnings"]

    checksum = _xor_checksum(label)
    metadata.update({
        "checksum": struct.unpack_from(">H", label, CHECKSUM_OFFSET)[0],
        "computed_checksum": checksum,
        "checksum_valid": checksum == 0,
    })
    if checksum != 0:
        warnings.append("Solaris VTOC8 XOR checksum is invalid")

    version = struct.unpack_from(">I", label, V8_VERSION_OFFSET)[0]
    volume = _decode_text(label[V8_VOLUME_OFFSET:V8_VOLUME_OFFSET + 8])
    nparts = struct.unpack_from(">H", label, V8_NPARTS_OFFSET)[0]
    sanity = struct.unpack_from(">I", label, V8_SANITY_OFFSET)[0]
    nhead = struct.unpack_from(">H", label, V8_NHEAD_OFFSET)[0]
    nsect = struct.unpack_from(">H", label, V8_NSECT_OFFSET)[0]
    pcyl = struct.unpack_from(">H", label, 422)[0]
    ncyl = struct.unpack_from(">H", label, 432)[0]

    vtoc_fields_absent = version == 0 and sanity == 0 and nparts == 0
    if vtoc_fields_absent:
        # Very old Sun labels have the same 8 cylinder-based extent entries,
        # but no SVr4 VTOC tags. The legacy map remains parseable.
        partition_count = V8_PARTITION_LIMIT
    else:
        if sanity != VTOC_SANITY:
            warnings.append("Solaris VTOC8 sanity marker is invalid")
        if version != 1:
            warnings.append(f"Solaris VTOC8 version {version} is not supported")
        if not 0 < nparts <= V8_PARTITION_LIMIT:
            warnings.append("Solaris VTOC8 partition count is zero or exceeds 8 entries")
        partition_count = min(nparts, V8_PARTITION_LIMIT)

    if logical_sector_size < MIN_SECTOR_SIZE or logical_sector_size > MAX_SECTOR_SIZE:
        warnings.append("device logical sector size is outside the supported range")
        sector_size = MIN_SECTOR_SIZE
    else:
        sector_size = logical_sector_size

    if nhead == 0 or nsect == 0:
        warnings.append("Solaris VTOC8 has zero heads or sectors per track")
        sectors_per_cylinder = 0
    else:
        sectors_per_cylinder = nhead * nsect

    total_sectors = disk_size_bytes // sector_size
    partitions: list[dict[str, Any]] = []
    occupied: list[tuple[int, int, int]] = []
    for index in range(partition_count):
        entry_offset = V8_PARTITIONS_OFFSET + index * V8_PARTITION_SIZE
        start_cylinder, size_sectors = struct.unpack_from(">II", label, entry_offset)
        tag_offset = V8_TAGS_OFFSET + index * 4
        if vtoc_fields_absent:
            tag, flags = 0, 0
        else:
            tag, flags = struct.unpack_from(">HH", label, tag_offset)
        if size_sectors == 0:
            continue
        if sectors_per_cylinder == 0:
            continue
        start_sector = start_cylinder * sectors_per_cylinder
        _add_partition(
            partitions=partitions,
            occupied=occupied,
            warnings=warnings,
            index=index,
            start_sector=start_sector,
            size_sectors=size_sectors,
            sector_size=sector_size,
            tag=tag,
            flags=flags,
            total_sectors=total_sectors,
            variant="VTOC8",
            parent_start_bytes=parent_start_bytes,
        )

    _check_overlaps(occupied, warnings)
    metadata.update({
        "version": version,
        "sanity": sanity,
        "partition_count": partition_count,
        "declared_partition_count": nparts,
        "volume_name": volume,
        "sector_size_bytes": sector_size,
        "heads": nhead,
        "sectors_per_track": nsect,
        "sectors_per_cylinder": sectors_per_cylinder,
        "physical_cylinders": pcyl,
        "data_cylinders": ncyl,
        "legacy_vtoc_fields_absent": vtoc_fields_absent,
        "partition_addressing": "start cylinder × heads × sectors per track",
        "metadata_extents": [
            {"start_bytes": label_offset, "size_bytes": max(LABEL_SIZE, sector_size)}
        ],
    })
    if label_offset + max(LABEL_SIZE, sector_size) > disk_size_bytes:
        warnings.append("Solaris VTOC8 label sector extends beyond the physical disk")
    result["partitions"] = partitions
    if not warnings:
        result["style"] = "Solaris VTOC8"
        metadata["geometry_verified"] = True
    return result


def _parse_vtoc16(
    label: bytes,
    label_offset: int,
    disk_size_bytes: int,
    logical_sector_size: int,
    parent_start_bytes: int = 0,
) -> dict[str, Any]:
    result = _base_result("VTOC16", label_offset)
    metadata = result["metadata"]
    warnings = metadata["warnings"]

    checksum = _xor_checksum(label)
    metadata.update({
        "checksum": struct.unpack_from(">H", label, CHECKSUM_OFFSET)[0],
        "computed_checksum": checksum,
        "checksum_valid": checksum == 0,
    })
    if checksum != 0:
        warnings.append("Solaris VTOC16 XOR checksum is invalid")

    sanity = struct.unpack_from(">I", label, V16_SANITY_OFFSET)[0]
    version = struct.unpack_from(">I", label, V16_VERSION_OFFSET)[0]
    volume = _decode_text(label[V16_VOLUME_OFFSET:V16_VOLUME_OFFSET + 8])
    label_sector_size = struct.unpack_from(">H", label, V16_SECTOR_SIZE_OFFSET)[0]
    nparts = struct.unpack_from(">H", label, V16_NPARTS_OFFSET)[0]
    nhead = struct.unpack_from(">I", label, V16_NHEAD_OFFSET)[0]
    nsect = struct.unpack_from(">I", label, V16_NSECT_OFFSET)[0]

    if sanity != VTOC_SANITY:
        warnings.append("Solaris VTOC16 sanity marker is invalid")
    if version != 1:
        warnings.append(f"Solaris VTOC16 version {version} is not supported")
    if not 0 < nparts <= V16_PARTITION_LIMIT:
        warnings.append("Solaris VTOC16 partition count is zero or exceeds 16 entries")
    partition_count = min(nparts, V16_PARTITION_LIMIT)

    if (
        label_sector_size < MIN_SECTOR_SIZE
        or label_sector_size > MAX_SECTOR_SIZE
        or label_sector_size & (label_sector_size - 1)
    ):
        warnings.append("Solaris VTOC16 sector size is outside the supported power-of-two range")
        sector_size = logical_sector_size
    else:
        sector_size = label_sector_size
        if label_sector_size != logical_sector_size:
            warnings.append(
                "Solaris VTOC16 sector size differs from the device logical sector size"
            )

    total_sectors = disk_size_bytes // sector_size
    partitions: list[dict[str, Any]] = []
    occupied: list[tuple[int, int, int]] = []
    for index in range(partition_count):
        entry_offset = V16_PARTITIONS_OFFSET + index * V16_PARTITION_SIZE
        tag, flags, start_sector, size_sectors = struct.unpack_from(
            ">HHII", label, entry_offset
        )
        _add_partition(
            partitions=partitions,
            occupied=occupied,
            warnings=warnings,
            index=index,
            start_sector=start_sector,
            size_sectors=size_sectors,
            sector_size=sector_size,
            tag=tag,
            flags=flags,
            total_sectors=total_sectors,
            variant="VTOC16",
            parent_start_bytes=parent_start_bytes,
        )

    _check_overlaps(occupied, warnings)
    metadata.update({
        "version": version,
        "sanity": sanity,
        "partition_count": partition_count,
        "declared_partition_count": nparts,
        "volume_name": volume,
        "sector_size_bytes": sector_size,
        "heads": nhead,
        "sectors_per_track": nsect,
        "partition_addressing": "absolute sector offsets",
        "metadata_extents": [
            {"start_bytes": label_offset, "size_bytes": max(LABEL_SIZE, sector_size)}
        ],
    })
    if label_offset + max(LABEL_SIZE, sector_size) > disk_size_bytes:
        warnings.append("Solaris VTOC16 label sector extends beyond the physical disk")
    result["partitions"] = partitions
    if not warnings:
        result["style"] = "Solaris VTOC16"
        metadata["geometry_verified"] = True
    return result


def parse_solaris_vtoc(
    raw_disk,
    disk_size_bytes: int,
    logical_sector_size: int = 512,
    label_offsets: list[int] | tuple[int, ...] | None = None,
    *,
    parent_start_bytes: int = 0,
    parent_size_bytes: int | None = None,
    parent_partition_number: int | None = None,
) -> dict[str, Any] | None:
    """Parse standalone or MBR-embedded VTOC8/VTOC16 labels read-only.

    VTOC8 is probed at the virtual-disk start; VTOC16 is probed one logical
    device sector after it. When parent bounds are supplied, all VTOC slice
    offsets are interpreted within that MBR Solaris partition and translated
    back to absolute disk byte offsets.
    """
    try:
        disk_size = int(disk_size_bytes)
        logical_sector = int(logical_sector_size)
        parent_start = int(parent_start_bytes)
        parent_size = disk_size - parent_start if parent_size_bytes is None else int(parent_size_bytes)
    except (TypeError, ValueError):
        return None
    if disk_size < LABEL_SIZE or logical_sector < MIN_SECTOR_SIZE:
        return None
    if logical_sector & (logical_sector - 1) or logical_sector > MAX_SECTOR_SIZE:
        return None
    parent_end = parent_start + parent_size
    if (
        parent_start < 0 or parent_size < LABEL_SIZE
        or parent_end > disk_size or parent_end <= parent_start
        or parent_start % logical_sector
    ):
        return None

    if label_offsets is None:
        if parent_partition_number is not None:
            # Solaris x86 stores pboot in sector 0 of the MBR slice and the
            # 512-byte VTOC label in the following sector. The label schema
            # (VTOC8 vs VTOC16) is distinguished by its own fields, not by
            # assuming one particular schema from the physical offset.
            nested_label_offset = parent_start + logical_sector
            candidates = [
                (nested_label_offset, "VTOC16"),
                (nested_label_offset, "VTOC8"),
            ]
        else:
            candidates = [(parent_start, "VTOC8"), (parent_start + logical_sector, "VTOC16")]
    else:
        candidates = []
        for value in label_offsets:
            try:
                offset = int(value)
            except (TypeError, ValueError):
                continue
            if offset == parent_start:
                candidates.append((offset, "VTOC8"))
            elif offset == parent_start + logical_sector:
                if parent_partition_number is None:
                    candidates.append((offset, "VTOC16"))
                else:
                    candidates.extend([(offset, "VTOC16"), (offset, "VTOC8")])

    found: list[dict[str, Any]] = []
    for label_offset, variant in candidates:
        if label_offset < parent_start or label_offset + LABEL_SIZE > parent_end:
            continue
        label = raw_disk.read(label_offset, LABEL_SIZE)
        if len(label) != LABEL_SIZE:
            continue
        if struct.unpack_from(">H", label, MAGIC_OFFSET)[0] != DKL_MAGIC:
            continue
        if variant == "VTOC8":
            v8_version = struct.unpack_from(">I", label, V8_VERSION_OFFSET)[0]
            v8_nparts = struct.unpack_from(">H", label, V8_NPARTS_OFFSET)[0]
            v8_sanity = struct.unpack_from(">I", label, V8_SANITY_OFFSET)[0]
            v8_marked = v8_sanity == VTOC_SANITY
            v8_heads = struct.unpack_from(">H", label, V8_NHEAD_OFFSET)[0]
            v8_sectors_per_track = struct.unpack_from(">H", label, V8_NSECT_OFFSET)[0]
            v8_has_map = any(
                struct.unpack_from(">I", label, V8_PARTITIONS_OFFSET + index * V8_PARTITION_SIZE + 4)[0] > 0
                for index in range(V8_PARTITION_LIMIT)
            )
            v8_legacy = (
                v8_version == 0 and v8_sanity == 0 and v8_nparts == 0
                and v8_heads > 0 and v8_sectors_per_track > 0 and v8_has_map
            )
            if not (v8_marked or v8_legacy):
                continue
            parsed = _parse_vtoc8(
                label, label_offset, parent_size, logical_sector, parent_start
            )
        else:
            v16_sanity = struct.unpack_from(">I", label, V16_SANITY_OFFSET)[0]
            v16_version = struct.unpack_from(">I", label, V16_VERSION_OFFSET)[0]
            v16_nparts = struct.unpack_from(">H", label, V16_NPARTS_OFFSET)[0]
            if v16_sanity != VTOC_SANITY:
                continue
            parsed = _parse_vtoc16(
                label, label_offset, parent_size, logical_sector, parent_start
            )
        parsed["metadata"].update({
            "parent_start_bytes": parent_start,
            "parent_size_bytes": parent_size,
            "parent_partition_number": parent_partition_number,
            "nested": parent_partition_number is not None,
        })
        if parent_partition_number is not None:
            # Solaris x86 reserves one pboot sector followed by two sectors
            # for the VTOC label area; checksum covers the first 512 bytes.
            reserved_bytes = 3 * logical_sector
            if reserved_bytes > parent_size:
                parsed["metadata"]["warnings"].append(
                    "Solaris x86 pboot/VTOC reserved area exceeds the containing MBR slice"
                )
                parsed["metadata"]["geometry_verified"] = False
            else:
                parsed["metadata"]["x86_reserved_bytes"] = reserved_bytes
                parsed["metadata"]["metadata_extents"] = [{
                    "start_bytes": parent_start,
                    "size_bytes": reserved_bytes,
                }]
        for part in parsed["partitions"]:
            part["ParentPartitionNumber"] = parent_partition_number
            part["ParentPartitionType"] = "MBR Solaris"
            part["PartitionDepth"] = 1
            part["PartitionDisplayNumber"] = (
                f"{parent_partition_number}/{part['SolarisSlice']}"
                if parent_partition_number is not None else part["SolarisSlice"]
            )
        found.append(parsed)

    if not found:
        return None
    if len(found) > 1:
        ambiguous = _base_result("VTOC", -1)
        ambiguous["style"] = "Solaris VTOC（候选歧义）"
        ambiguous["metadata"]["warnings"].append(
            "both VTOC8 and VTOC16 label locations contain valid magic; selection is ambiguous"
        )
        ambiguous["metadata"]["candidate_offsets"] = [
            item["metadata"]["label_offset_bytes"] for item in found
        ]
        ambiguous["metadata"].update({
            "parent_start_bytes": parent_start,
            "parent_size_bytes": parent_size,
            "parent_partition_number": parent_partition_number,
            "nested": parent_partition_number is not None,
        })
        return ambiguous
    return found[0]
