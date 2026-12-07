"""Strict read-only Apple Partition Map (APM) parser.

APM uses a Driver Descriptor Record (DDM) at block 0 and a sequence of
big-endian partition-map entries beginning at block 1. Each map entry occupies
one device block; the entry structure itself is at least 512 bytes.
"""
from __future__ import annotations

import struct
from typing import Any

DDM_SIGNATURE = b"ER"
MAP_SIGNATURE = b"PM"
ENTRY_MIN_SIZE = 512
MAX_MAP_ENTRIES = 4096
MAX_MAP_BYTES = 16 * 1024 * 1024

STATUS_VALID = 0x00000001
STATUS_ALLOCATED = 0x00000002
STATUS_IN_USE = 0x00000004
STATUS_READABLE = 0x00000010
STATUS_WRITABLE = 0x00000020
STATUS_STARTUP = 0x80000000


def _extent(start_bytes: int, size_bytes: int) -> dict[str, int]:
    return {"start_bytes": start_bytes, "size_bytes": size_bytes}


def _decode_name(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("mac_roman", errors="replace").strip()


def _decode_type(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()


def _base_result(style: str, warnings: list[str] | None = None) -> dict[str, Any]:
    return {
        "style": style,
        "partitions": [],
        "metadata": {
            "geometry_verified": False,
            "warnings": list(warnings or []),
            "metadata_extents": [],
        },
    }


def parse_apm(raw_disk, disk_size_bytes: int) -> dict[str, Any] | None:
    """Parse an APM DDM and all advertised partition-map entries.

    Candidate data partitions are returned when they can be bounded safely.
    geometry_verified is true only when the descriptor, complete map,
    repeated map counts, self-map extent, partition bounds and non-overlap
    checks all pass. No disk writes are performed.
    """
    try:
        disk_size = int(disk_size_bytes)
    except (TypeError, ValueError):
        return None
    if disk_size <= 0:
        return None

    ddm = raw_disk.read(0, ENTRY_MIN_SIZE)
    if len(ddm) < 2 or ddm[:2] != DDM_SIGNATURE:
        return None

    result = _base_result("Apple Partition Map（APM，结构异常）")
    warnings = result["metadata"]["warnings"]
    if len(ddm) < 8:
        warnings.append("APM Driver Descriptor Record is truncated")
        return result

    block_size = struct.unpack_from(">H", ddm, 2)[0]
    declared_blocks = struct.unpack_from(">I", ddm, 4)[0]
    result["metadata"].update({
        "block_size": block_size,
        "declared_disk_blocks": declared_blocks,
        "disk_size_bytes": disk_size,
    })

    if (
        block_size < ENTRY_MIN_SIZE
        or block_size > 65536
        or block_size & (block_size - 1)
    ):
        warnings.append("APM device block size is outside the supported power-of-two range")
        return result

    actual_blocks = disk_size // block_size
    if disk_size % block_size:
        warnings.append("disk capacity is not an exact multiple of the APM device block size")
    if actual_blocks <= 1:
        warnings.append("disk is too small to contain an APM partition map")
        return result

    if declared_blocks == 0:
        warnings.append("APM Driver Descriptor Record has a zero device block count")
        usable_blocks = actual_blocks
    elif declared_blocks > actual_blocks:
        warnings.append("APM declared device block count exceeds the physical disk capacity")
        usable_blocks = actual_blocks
    else:
        usable_blocks = declared_blocks
        if declared_blocks != actual_blocks:
            warnings.append("APM declared device block count differs from the physical disk capacity")

    first_entry_block = raw_disk.read(block_size, block_size)
    if len(first_entry_block) < ENTRY_MIN_SIZE or first_entry_block[:2] != MAP_SIGNATURE:
        warnings.append("APM partition-map entry signature is missing at device block 1")
        return result

    map_count = struct.unpack_from(">I", first_entry_block, 4)[0]
    result["metadata"]["map_entry_count"] = map_count
    if not 0 < map_count <= MAX_MAP_ENTRIES:
        warnings.append("APM partition-map entry count is zero or exceeds the parser limit")
        return result

    map_bytes = map_count * block_size
    if map_bytes > MAX_MAP_BYTES:
        warnings.append("APM partition map exceeds the parser memory limit")
        return result
    map_end_block = 1 + map_count
    if map_end_block > usable_blocks:
        warnings.append("APM partition map extends beyond the declared device bounds")
        return result

    map_data = raw_disk.read(block_size, map_bytes)
    if len(map_data) != map_bytes:
        warnings.append("APM partition map is truncated or unreadable")
        return result

    entries: list[dict[str, Any]] = []
    for index in range(map_count):
        block = map_data[index * block_size:(index + 1) * block_size]
        if len(block) < ENTRY_MIN_SIZE or block[:2] != MAP_SIGNATURE:
            warnings.append(f"APM entry {index + 1} has an invalid PM signature")
            continue

        reserved = struct.unpack_from(">H", block, 2)[0]
        entry_map_count = struct.unpack_from(">I", block, 4)[0]
        start_block, block_count = struct.unpack_from(">II", block, 8)
        name = _decode_name(block[16:48])
        part_type = _decode_type(block[48:80])
        status = struct.unpack_from(">I", block, 88)[0]

        entry = {
            "number": index + 1,
            "map_count": entry_map_count,
            "start_block": start_block,
            "block_count": block_count,
            "end_block": start_block + block_count,
            "name": name,
            "type": part_type,
            "status": status,
        }
        entries.append(entry)

        if reserved != 0:
            warnings.append(f"APM entry {index + 1} has a non-zero reserved signature pad")
        if entry_map_count != map_count:
            warnings.append(f"APM entry {index + 1} disagrees with the partition-map entry count")
        if not (status & STATUS_VALID):
            warnings.append(f"APM entry {index + 1} is not marked valid")
        if start_block == 0 or block_count == 0:
            warnings.append(f"APM entry {index + 1} has an empty or zero-based partition extent")
            continue
        if entry["end_block"] > usable_blocks:
            warnings.append(f"APM entry {index + 1} exceeds the declared device bounds")
            continue
        if part_type.casefold() != "apple_partition_map" and start_block < map_end_block:
            warnings.append(f"APM entry {index + 1} overlaps the partition-map metadata area")

    map_entries = [
        item for item in entries
        if item["type"].casefold() == "apple_partition_map"
    ]
    map_entry_valid = (
        len(map_entries) == 1
        and map_entries[0]["start_block"] <= 1
        and map_entries[0]["end_block"] >= map_end_block
    )
    if not map_entry_valid:
        warnings.append(
            "APM self-map entry is missing, duplicated, or does not cover the complete partition map"
        )

    bounded_entries = [
        item for item in entries
        if item["block_count"] > 0 and item["start_block"] > 0
        and item["end_block"] <= usable_blocks
        and item["type"].casefold() != "apple_partition_map"
    ]
    ordered = sorted(bounded_entries, key=lambda item: (item["start_block"], item["number"]))
    previous_end = map_end_block
    previous_number = None
    for item in ordered:
        if item["start_block"] < previous_end:
            warnings.append(
                f"APM entry {item['number']} overlaps a previous partition"
                + (f" (entry {previous_number})" if previous_number is not None else "")
            )
        previous_end = max(previous_end, item["end_block"])
        previous_number = item["number"]

    partitions: list[dict[str, Any]] = []
    free_entry_count = 0
    for item in entries:
        part_type = item["type"]
        normalized_type = part_type.casefold()
        if normalized_type == "apple_partition_map":
            continue
        if normalized_type == "apple_free":
            free_entry_count += 1
            continue
        if (
            item["block_count"] <= 0
            or item["start_block"] <= 0
            or item["end_block"] > usable_blocks
        ):
            continue
        partitions.append({
            "PartitionNumber": item["number"],
            "Offset": item["start_block"] * block_size,
            "Size": item["block_count"] * block_size,
            "FirstLBA": item["start_block"],
            "LastLBA": item["end_block"] - 1,
            "PartitionTypeGuid": "",
            "PartitionTypeName": part_type or "Apple 分区",
            "PartitionName": item["name"],
            "APMStatus": item["status"],
            "DriveLetter": "",
            "Type": "APM",
            "IsHidden": False,
            "IsSystem": False,
            "IsBoot": bool(item["status"] & STATUS_STARTUP),
            "NoDefaultDriveLetter": False,
            "IsReadOnly": bool(item["status"] & STATUS_READABLE)
                          and not bool(item["status"] & STATUS_WRITABLE),
            "IsOffline": False,
            "_geometry_source": "Apple Partition Map 原始分区表",
        })

    metadata_extents = [
        _extent(0, block_size),
        _extent(block_size, map_bytes),
    ]
    metadata = result["metadata"]
    metadata.update({
        "geometry_verified": not warnings,
        "block_size": block_size,
        "actual_disk_blocks": actual_blocks,
        "usable_start_bytes": map_end_block * block_size,
        "usable_end_bytes": usable_blocks * block_size,
        "metadata_extents": metadata_extents,
        "apm_map_partition_valid": map_entry_valid,
        "free_entry_count": free_entry_count,
        "partition_entry_count": len(entries),
    })
    result["partitions"] = partitions
    if warnings:
        result["style"] = "Apple Partition Map（APM，结构异常）"
    else:
        result["style"] = "Apple Partition Map（APM）"
    return result
