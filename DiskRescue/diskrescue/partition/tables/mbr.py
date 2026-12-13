"""Strict read-only MBR and EBR parser with bounded chain traversal."""
from __future__ import annotations

import struct
from typing import Any, Mapping

EXTENDED_TYPES = {0x05, 0x0F, 0x85}
MAX_LOGICAL_PARTITIONS = 128
MBR_ENTRY_OFFSET = 446
MBR_SIGNATURE_OFFSET = 510


def _extent(start_bytes: int, size_bytes: int) -> dict[str, int]:
    return {"start_bytes": start_bytes, "size_bytes": size_bytes}


def _read_entry(sector: bytes, slot: int) -> dict[str, int]:
    offset = MBR_ENTRY_OFFSET + slot * 16
    entry = sector[offset:offset + 16]
    if len(entry) != 16:
        return {"boot": 0, "type": 0, "start_lba": 0, "sectors": 0}
    start_lba, sectors = struct.unpack_from("<II", entry, 8)
    return {
        "boot": entry[0],
        "type": entry[4],
        "start_lba": start_lba,
        "sectors": sectors,
    }


def _make_partition(
    number: int,
    item: Mapping[str, int],
    start_lba: int,
    sector_size: int,
    type_names: Mapping[int, str] | None,
    logical: bool,
) -> dict[str, Any]:
    part_type = int(item["type"])
    type_name = (
        (type_names or {}).get(part_type)
        or f"Unknown MBR type 0x{part_type:02X}"
    )
    return {
        "PartitionNumber": number,
        "Offset": start_lba * sector_size,
        "Size": int(item["sectors"]) * sector_size,
        "FirstLBA": start_lba,
        "LastLBA": start_lba + int(item["sectors"]) - 1,
        "PartitionTypeGuid": "",
        "PartitionTypeName": type_name,
        "MbrType": f"0x{part_type:02X}",
        "DriveLetter": "",
        "Type": "MBR",
        "IsLogical": logical,
        "IsHidden": part_type in {0x11, 0x14, 0x16, 0x17, 0x1B, 0x1C},
        "IsSystem": False,
        "IsBoot": int(item["boot"]) == 0x80,
        "NoDefaultDriveLetter": False,
        "IsReadOnly": False,
        "IsOffline": False,
        "_geometry_source": "EBR 逻辑分区" if logical else "MBR 主分区表",
    }


def parse_mbr(
    raw_disk,
    sector_size: int,
    disk_size_bytes: int,
    type_names: Mapping[int, str] | None = None,
) -> dict[str, Any] | None:
    """Parse an MBR and its EBR chain without performing any disk writes.

    Candidate partitions are retained when possible, but geometry_verified is
    false whenever a structural or bounds anomaly is found.
    """
    if sector_size < 512 or disk_size_bytes <= 0 or disk_size_bytes % sector_size:
        return None
    total_lbas = disk_size_bytes // sector_size
    if total_lbas < 2:
        return None

    first_sector = raw_disk.read(0, sector_size)
    if len(first_sector) < 512 or first_sector[MBR_SIGNATURE_OFFSET:MBR_SIGNATURE_OFFSET + 2] != b"\x55\xAA":
        return None

    partitions: list[dict[str, Any]] = []
    warnings: list[str] = []
    primary_extents: list[tuple[int, int, int]] = []
    extended_containers: list[tuple[int, int, int]] = []
    metadata_extents = [_extent(0, sector_size)]

    for slot in range(4):
        item = _read_entry(first_sector, slot)
        part_type = item["type"]
        start_lba = item["start_lba"]
        sectors = item["sectors"]
        boot = item["boot"]
        if part_type == 0:
            if boot or start_lba or sectors:
                warnings.append(f"MBR entry {slot + 1} is empty but contains non-zero fields")
            continue
        if sectors == 0:
            warnings.append(f"MBR entry {slot + 1} has a partition type but zero sectors")
            continue
        if boot not in (0x00, 0x80):
            warnings.append(f"MBR entry {slot + 1} has an invalid boot indicator")
        end_lba = start_lba + sectors
        if start_lba < 1 or end_lba > total_lbas or end_lba <= start_lba:
            warnings.append(f"MBR entry {slot + 1} lies outside the disk")
            continue
        if part_type in EXTENDED_TYPES:
            extended_containers.append((start_lba, end_lba, slot + 1))
            continue
        if part_type == 0xEE:
            warnings.append("protective MBR entry found without a verified GPT")
            continue
        partitions.append(
            _make_partition(slot + 1, item, start_lba, sector_size, type_names, False)
        )
        primary_extents.append((start_lba, end_lba, slot + 1))

    if len(extended_containers) > 1:
        warnings.append("MBR contains more than one extended partition")
    extended = extended_containers[0] if extended_containers else None

    for start, end, number in primary_extents:
        for ext_start, ext_end, ext_number in extended_containers:
            if start < ext_end and ext_start < end:
                warnings.append(
                    f"primary partition {number} overlaps extended partition {ext_number}"
                )

    for index, (start, end, number) in enumerate(primary_extents):
        for other_start, other_end, other_number in primary_extents[index + 1:]:
            if start < other_end and other_start < end:
                warnings.append(f"primary partitions {number} and {other_number} overlap")

    logical_number = 5
    if extended is not None:
        base_lba, extended_end_lba, extended_number = extended
        current_ebr_lba = base_lba
        visited_ebr_lbas: set[int] = set()
        ebr_count = 0
        chain_open = True

        while chain_open:
            if current_ebr_lba in visited_ebr_lbas:
                warnings.append(f"EBR chain loop detected at LBA {current_ebr_lba}")
                break
            if not base_lba <= current_ebr_lba < extended_end_lba:
                warnings.append(f"EBR at LBA {current_ebr_lba} lies outside the extended partition")
                break
            if ebr_count >= MAX_LOGICAL_PARTITIONS:
                warnings.append("EBR chain exceeds the 128 logical-partition safety limit")
                break

            visited_ebr_lbas.add(current_ebr_lba)
            ebr_count += 1
            metadata_extents.append(_extent(current_ebr_lba * sector_size, sector_size))
            ebr = raw_disk.read(current_ebr_lba * sector_size, sector_size)
            if len(ebr) < 512 or ebr[MBR_SIGNATURE_OFFSET:MBR_SIGNATURE_OFFSET + 2] != b"\x55\xAA":
                warnings.append(f"EBR at LBA {current_ebr_lba} has an invalid signature or is unreadable")
                break

            first = _read_entry(ebr, 0)
            link = _read_entry(ebr, 1)
            for slot in (2, 3):
                extra = _read_entry(ebr, slot)
                if extra["type"] or extra["boot"] or extra["start_lba"] or extra["sectors"]:
                    warnings.append(
                        f"EBR at LBA {current_ebr_lba} uses unsupported entry slot {slot + 1}"
                    )

            if first["type"] == 0:
                if first["boot"] or first["start_lba"] or first["sectors"]:
                    warnings.append(f"EBR at LBA {current_ebr_lba} has malformed empty data entry")
            elif first["type"] in EXTENDED_TYPES:
                warnings.append(f"EBR at LBA {current_ebr_lba} nests an extended partition")
            elif first["sectors"] == 0:
                warnings.append(f"EBR at LBA {current_ebr_lba} has a zero-length logical partition")
            else:
                if first["boot"] not in (0x00, 0x80):
                    warnings.append(f"EBR at LBA {current_ebr_lba} has an invalid boot indicator")
                relative_start = first["start_lba"]
                logical_start = current_ebr_lba + relative_start
                logical_end = logical_start + first["sectors"]
                if (
                    relative_start == 0
                    or logical_start < base_lba
                    or logical_end > extended_end_lba
                    or logical_end > total_lbas
                    or logical_end <= logical_start
                ):
                    warnings.append(
                        f"logical partition {logical_number} lies outside the extended partition"
                    )
                else:
                    partitions.append(
                        _make_partition(
                            logical_number, first, logical_start, sector_size,
                            type_names, True,
                        )
                    )
                    logical_number += 1

            link_is_empty = (
                link["type"] == 0
                and link["boot"] == 0
                and link["start_lba"] == 0
                and link["sectors"] == 0
            )
            if link_is_empty:
                chain_open = False
                continue
            if link["type"] not in EXTENDED_TYPES or link["sectors"] == 0:
                warnings.append(f"EBR at LBA {current_ebr_lba} has an invalid next-link entry")
                break
            if link["boot"] not in (0x00, 0x80):
                warnings.append(f"EBR at LBA {current_ebr_lba} link has an invalid boot indicator")
            next_ebr_lba = base_lba + link["start_lba"]
            link_end_lba = next_ebr_lba + link["sectors"]
            if (
                next_ebr_lba < base_lba
                or next_ebr_lba >= extended_end_lba
                or link_end_lba > extended_end_lba
                or link_end_lba <= next_ebr_lba
            ):
                warnings.append(f"EBR at LBA {current_ebr_lba} points outside the extended partition")
                break
            if next_ebr_lba in visited_ebr_lbas:
                warnings.append(f"EBR chain loop detected at LBA {next_ebr_lba}")
                break
            current_ebr_lba = next_ebr_lba

    partitions.sort(key=lambda part: (part["FirstLBA"], part["PartitionNumber"]))
    previous_end = -1
    previous_number = None
    for part in partitions:
        start = int(part["FirstLBA"])
        end = int(part["LastLBA"]) + 1
        if start < previous_end:
            warnings.append(
                f"partition {part['PartitionNumber']} overlaps partition {previous_number}"
            )
        previous_end = max(previous_end, end)
        previous_number = part["PartitionNumber"]

    ebr_lbas = {
        extent["start_bytes"] // sector_size
        for extent in metadata_extents[1:]
    }
    for part in partitions:
        if part.get("IsLogical") and any(
            int(part["FirstLBA"]) <= ebr_lba <= int(part["LastLBA"])
            for ebr_lba in ebr_lbas
        ):
            warnings.append(
                f"logical partition {part['PartitionNumber']} overlaps an EBR metadata sector"
            )

    geometry_verified = not warnings
    if geometry_verified:
        style = "MBR"
    else:
        style = "MBR（结构异常）"

    metadata = {
        "geometry_verified": geometry_verified,
        "mbr_signature_valid": True,
        "total_lbas": total_lbas,
        "usable_start_bytes": sector_size,
        "usable_end_bytes": disk_size_bytes,
        "primary_partition_count": len(primary_extents),
        "extended_partitions": [
            {"start_lba": start, "end_lba_exclusive": end, "partition_number": number}
            for start, end, number in extended_containers
        ],
        "logical_partition_count": sum(bool(part.get("IsLogical")) for part in partitions),
        "ebr_count": len(ebr_lbas),
        "metadata_extents": metadata_extents,
        "warnings": warnings,
    }
    return {"style": style, "partitions": partitions, "metadata": metadata}
