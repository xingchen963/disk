"""Strict read-only GPT parser with primary/backup CRC verification."""
from __future__ import annotations

import struct
import uuid
import zlib
from typing import Any, Callable

GPT_SIGNATURE = b"EFI PART"
GPT_HEADER_MIN_SIZE = 92
GPT_MAX_ENTRY_COUNT = 16384
GPT_MAX_ENTRY_ARRAY_BYTES = 8 * 1024 * 1024


def _extent(start_bytes: int, size_bytes: int) -> dict[str, int]:
    return {"start_bytes": start_bytes, "size_bytes": size_bytes}


def _read_copy(
    raw_disk,
    sector_size: int,
    disk_size_bytes: int,
    header_lba: int,
    type_name_resolver: Callable[[bytes], tuple[str, str]] | None,
) -> dict[str, Any]:
    total_lbas = disk_size_bytes // sector_size
    result: dict[str, Any] = {
        "header_lba": header_lba,
        "signature_found": False,
        "header_crc_valid": False,
        "entries_crc_valid": False,
        "valid": False,
        "warnings": [],
        "partitions": [],
        "metadata_extents": [],
    }
    if header_lba < 1 or header_lba >= total_lbas:
        result["warnings"].append("GPT header LBA lies outside the disk")
        return result

    header = raw_disk.read(header_lba * sector_size, sector_size)
    if len(header) < 8 or header[:8] != GPT_SIGNATURE:
        result["warnings"].append(f"GPT signature not found at LBA {header_lba}")
        return result
    result["signature_found"] = True
    if len(header) != sector_size or len(header) < GPT_HEADER_MIN_SIZE:
        result["warnings"].append("GPT header sector is truncated")
        return result

    revision = struct.unpack_from("<I", header, 8)[0]
    header_size = struct.unpack_from("<I", header, 12)[0]
    stored_header_crc = struct.unpack_from("<I", header, 16)[0]
    reserved = struct.unpack_from("<I", header, 20)[0]
    current_lba = struct.unpack_from("<Q", header, 24)[0]
    backup_lba = struct.unpack_from("<Q", header, 32)[0]
    first_usable_lba = struct.unpack_from("<Q", header, 40)[0]
    last_usable_lba = struct.unpack_from("<Q", header, 48)[0]
    disk_guid_raw = header[56:72]
    entries_lba = struct.unpack_from("<Q", header, 72)[0]
    entry_count = struct.unpack_from("<I", header, 80)[0]
    entry_size = struct.unpack_from("<I", header, 84)[0]
    stored_entries_crc = struct.unpack_from("<I", header, 88)[0]

    result.update({
        "revision": revision,
        "header_size": header_size,
        "current_lba": current_lba,
        "backup_lba": backup_lba,
        "first_usable_lba": first_usable_lba,
        "last_usable_lba": last_usable_lba,
        "entries_lba": entries_lba,
        "entry_count": entry_count,
        "entry_size": entry_size,
        "stored_header_crc32": stored_header_crc,
        "stored_entries_crc32": stored_entries_crc,
    })

    if not GPT_HEADER_MIN_SIZE <= header_size <= sector_size:
        result["warnings"].append("GPT header size is outside the supported range")
        return result
    if reserved != 0:
        result["warnings"].append("GPT reserved header field is non-zero")
        return result
    if current_lba != header_lba:
        result["warnings"].append("GPT current-LBA field does not match the header location")
        return result
    if backup_lba >= total_lbas or backup_lba == current_lba:
        result["warnings"].append("GPT backup-LBA field is invalid")
        return result
    if header_lba == 1 and backup_lba != total_lbas - 1:
        result["warnings"].append("primary GPT does not point to the final disk LBA as its backup")
        return result
    if header_lba == total_lbas - 1 and backup_lba != 1:
        result["warnings"].append("backup GPT does not point back to primary LBA 1")
        return result
    if first_usable_lba < 2 or last_usable_lba < first_usable_lba:
        result["warnings"].append("GPT usable-LBA range is invalid")
        return result
    if last_usable_lba >= total_lbas - 1:
        result["warnings"].append("GPT usable-LBA range reaches the backup header")
        return result
    if disk_guid_raw == bytes(16):
        result["warnings"].append("GPT disk GUID is zero")
        return result
    if not 0 < entry_count <= GPT_MAX_ENTRY_COUNT:
        result["warnings"].append("GPT partition entry count exceeds parser limits")
        return result
    if not 128 <= entry_size <= 4096 or entry_size % 8:
        result["warnings"].append("GPT partition entry size is invalid")
        return result

    header_copy = bytearray(header[:header_size])
    header_copy[16:20] = bytes(4)
    computed_header_crc = zlib.crc32(header_copy) & 0xFFFFFFFF
    result["computed_header_crc32"] = computed_header_crc
    if computed_header_crc != stored_header_crc:
        result["warnings"].append("GPT header CRC32 mismatch")
        return result
    result["header_crc_valid"] = True

    entry_bytes = entry_count * entry_size
    if entry_bytes > GPT_MAX_ENTRY_ARRAY_BYTES:
        result["warnings"].append("GPT partition entry array exceeds parser memory limit")
        return result
    entry_sector_count = (entry_bytes + sector_size - 1) // sector_size
    entries_end_lba = entries_lba + entry_sector_count
    if entries_lba < 2 or entries_end_lba > total_lbas:
        result["warnings"].append("GPT partition entry array lies outside the disk")
        return result
    if header_lba == 1 and entries_end_lba > first_usable_lba:
        result["warnings"].append("primary GPT entry array overlaps the usable-LBA range")
        return result
    if header_lba == total_lbas - 1 and (
        entries_lba <= last_usable_lba or entries_end_lba > header_lba
    ):
        result["warnings"].append("backup GPT entry array overlaps the usable range or header")
        return result

    entry_data = raw_disk.read(entries_lba * sector_size, entry_bytes)
    if len(entry_data) != entry_bytes:
        result["warnings"].append("GPT partition entry array is truncated")
        return result
    computed_entries_crc = zlib.crc32(entry_data) & 0xFFFFFFFF
    result["computed_entries_crc32"] = computed_entries_crc
    if computed_entries_crc != stored_entries_crc:
        result["warnings"].append("GPT partition entry array CRC32 mismatch")
        return result
    result["entries_crc_valid"] = True

    try:
        disk_guid = str(uuid.UUID(bytes_le=disk_guid_raw)).upper()
    except ValueError:
        result["warnings"].append("GPT disk GUID cannot be decoded")
        return result

    partitions: list[dict[str, Any]] = []
    geometry_warnings: list[str] = []
    seen_unique_guids: set[str] = set()
    for index in range(entry_count):
        entry = entry_data[index * entry_size:(index + 1) * entry_size]
        type_raw = entry[:16]
        if type_raw == bytes(16):
            continue
        unique_raw = entry[16:32]
        if unique_raw == bytes(16):
            geometry_warnings.append(f"GPT partition entry {index + 1} has a zero unique GUID")
            continue
        try:
            unique_guid = str(uuid.UUID(bytes_le=unique_raw)).upper()
        except ValueError:
            geometry_warnings.append(f"GPT partition entry {index + 1} has an invalid unique GUID")
            continue
        if unique_guid in seen_unique_guids:
            geometry_warnings.append(f"duplicate GPT unique GUID in partition entry {index + 1}")
            continue
        seen_unique_guids.add(unique_guid)

        first_lba = struct.unpack_from("<Q", entry, 32)[0]
        last_lba = struct.unpack_from("<Q", entry, 40)[0]
        attributes = struct.unpack_from("<Q", entry, 48)[0]
        if (
            last_lba < first_lba
            or first_lba < first_usable_lba
            or last_lba > last_usable_lba
        ):
            geometry_warnings.append(f"GPT partition entry {index + 1} has invalid usable-LBA bounds")
            continue

        try:
            if type_name_resolver is None:
                type_guid = str(uuid.UUID(bytes_le=type_raw)).upper()
                type_name = f"GPT type {type_guid}"
            else:
                type_guid, type_name = type_name_resolver(type_raw)
        except (ValueError, TypeError, AttributeError):
            geometry_warnings.append(f"GPT partition entry {index + 1} has an invalid type GUID")
            continue

        name_bytes = entry[56:128]
        name = name_bytes.decode("utf-16le", errors="replace").rstrip("\x00").strip()
        partitions.append({
            "PartitionNumber": index + 1,
            "Offset": first_lba * sector_size,
            "Size": (last_lba - first_lba + 1) * sector_size,
            "FirstLBA": first_lba,
            "LastLBA": last_lba,
            "PartitionTypeGuid": type_guid,
            "PartitionUniqueGuid": unique_guid,
            "PartitionTypeName": type_name,
            "PartitionName": name,
            "GptAttributes": attributes,
            "DriveLetter": "",
            "Type": "GPT",
            "IsHidden": bool(attributes & (1 << 62)),
            "IsSystem": False,
            "IsBoot": False,
            "NoDefaultDriveLetter": bool(attributes & (1 << 63)),
            "IsReadOnly": bool(attributes & (1 << 60)),
            "IsOffline": False,
            "_geometry_source": "GPT 原始分区表",
        })

    previous_end = first_usable_lba - 1
    for part in sorted(partitions, key=lambda item: item["FirstLBA"]):
        if part["FirstLBA"] <= previous_end:
            geometry_warnings.append(
                f"GPT partition {part['PartitionNumber']} overlaps a previous partition"
            )
        previous_end = max(previous_end, part["LastLBA"])

    entries_extent = _extent(entries_lba * sector_size, entry_bytes)
    result.update({
        "valid": not geometry_warnings,
        "disk_guid": disk_guid,
        "entry_data": entry_data,
        "partitions": partitions,
        "geometry_warnings": geometry_warnings,
        "metadata_extents": [
            _extent(header_lba * sector_size, sector_size),
            entries_extent,
        ],
    })
    return result


def parse_gpt(
    raw_disk,
    sector_size: int,
    disk_size_bytes: int,
    type_name_resolver: Callable[[bytes], tuple[str, str]] | None = None,
) -> dict[str, Any] | None:
    """Parse both GPT copies. A damaged copy can be inspected but is never write-safe."""
    if sector_size < 512 or disk_size_bytes <= 0 or disk_size_bytes % sector_size:
        return None
    total_lbas = disk_size_bytes // sector_size
    if total_lbas < 6:
        return None

    primary = _read_copy(
        raw_disk, sector_size, disk_size_bytes, 1, type_name_resolver
    )
    primary_valid = bool(primary.get("header_crc_valid") and primary.get("entries_crc_valid"))
    primary_error = "; ".join(primary.get("warnings", []))

    backup_candidates = []
    if primary.get("backup_lba") is not None:
        backup_candidates.append(int(primary["backup_lba"]))
    backup_candidates.append(total_lbas - 1)

    backup = None
    backup_error = ""
    tried: set[int] = set()
    for candidate in backup_candidates:
        if candidate in tried or candidate <= 1 or candidate >= total_lbas:
            continue
        tried.add(candidate)
        current = _read_copy(
            raw_disk, sector_size, disk_size_bytes, candidate, type_name_resolver
        )
        if current.get("header_crc_valid") and current.get("entries_crc_valid"):
            backup = current
            break
        if current.get("signature_found") or not backup_error:
            backup_error = "; ".join(current.get("warnings", []))

    primary_signature = bool(primary.get("signature_found"))
    backup_signature = bool(backup) or bool(backup_error and "signature not found" not in backup_error)
    mbr = raw_disk.read(0, min(sector_size, 512))
    protective_entries = []
    hybrid_entries = []
    expected_protective_size = min(total_lbas - 1, 0xFFFFFFFF)
    observed_protective_size_matches = False
    observed_protective_size_saturated = False
    if len(mbr) >= 512 and mbr[510:512] == b"\x55\xAA":
        for slot in range(4):
            entry = mbr[446 + slot * 16:462 + slot * 16]
            part_type = entry[4]
            if part_type == 0:
                continue
            if part_type == 0xEE:
                start_lba, sector_count = struct.unpack_from("<II", entry, 8)
                # UEFI specifies the exact disk size when it fits in 32 bits.
                # Some partitioning tools nevertheless write 0xFFFFFFFF on
                # smaller disks. Linux accepts that widespread compatibility
                # variant, so retain it as a warning rather than rejecting an
                # otherwise structurally valid protective MBR.
                if start_lba == 1 and (
                    sector_count == expected_protective_size
                    or sector_count == 0xFFFFFFFF
                ):
                    protective_entries.append(slot)
                    observed_protective_size_matches |= (
                        sector_count == expected_protective_size
                    )
                    observed_protective_size_saturated |= (
                        sector_count == 0xFFFFFFFF
                        and sector_count != expected_protective_size
                    )
            else:
                hybrid_entries.append(slot)
    protective_mbr_valid = len(protective_entries) == 1
    protective_mbr_size_matches_disk = (
        protective_mbr_valid and observed_protective_size_matches
    )
    protective_mbr_size_saturated = (
        protective_mbr_valid
        and observed_protective_size_saturated
        and not protective_mbr_size_matches_disk
    )
    protective_mbr_hybrid = protective_mbr_valid and bool(hybrid_entries)

    signature_found = primary_signature or backup_signature or protective_mbr_valid
    if not signature_found:
        return None

    primary_valid = bool(primary.get("header_crc_valid") and primary.get("entries_crc_valid")
                         and not primary.get("geometry_warnings"))
    backup_valid = bool(backup and backup.get("header_crc_valid")
                        and backup.get("entries_crc_valid") and not backup.get("geometry_warnings"))

    selected = primary if primary_valid else backup
    warnings: list[str] = []
    if primary_error:
        warnings.append("Primary GPT: " + primary_error)
    if backup_error:
        warnings.append("Backup GPT: " + backup_error)
    if not protective_mbr_valid:
        warnings.append("protective MBR is missing or invalid")
    if protective_mbr_size_saturated:
        warnings.append(
            "保护 MBR 的 SizeInLBA 使用 0xFFFFFFFF 饱和值，未精确匹配本盘容量；"
            "按常见分区工具兼容格式接受，分区边界仍以 GPT 主/备表为准。"
        )
    if protective_mbr_hybrid:
        warnings.append("hybrid MBR detected; automatic write planning is disabled")

    if selected is None:
        return {
            "style": "GPT（主备份表均无效）",
            "partitions": [],
            "metadata": {
                "geometry_verified": False,
                "warnings": warnings or ["GPT signatures detected but neither copy is valid"],
                "primary_header_crc_valid": bool(primary.get("header_crc_valid")),
                "primary_entries_crc_valid": bool(primary.get("entries_crc_valid")),
                "backup_header_crc_valid": bool(backup and backup.get("header_crc_valid")),
                "backup_entries_crc_valid": bool(backup and backup.get("entries_crc_valid")),
                "copies_consistent": False,
                "protective_mbr_valid": protective_mbr_valid,
                "protective_mbr_size_matches_disk": protective_mbr_size_matches_disk,
                "protective_mbr_size_saturated": protective_mbr_size_saturated,
                "metadata_extents": [_extent(0, sector_size)],
            },
        }

    copies_consistent = False
    if primary_valid and backup_valid:
        fields = (
            "disk_guid", "first_usable_lba", "last_usable_lba",
            "entry_count", "entry_size", "entry_data",
        )
        copies_consistent = all(primary.get(key) == backup.get(key) for key in fields)
        if not copies_consistent:
            warnings.append("primary and backup GPT copies contain different partition data")

    selected_geometry_valid = not selected.get("geometry_warnings")
    warnings.extend(selected.get("geometry_warnings", []))
    geometry_verified = bool(
        primary_valid and backup_valid and copies_consistent
        and protective_mbr_valid and not protective_mbr_hybrid
        and selected_geometry_valid
    )

    if geometry_verified:
        style = "GPT"
    elif primary_valid and not backup_valid:
        style = "GPT（主表有效，备份表异常）"
    elif not primary_valid and backup_valid:
        style = "GPT（主表损坏，使用备份表）"
    else:
        style = "GPT（主备份表不一致或保护 MBR 异常）"

    metadata_extents = [_extent(0, sector_size)]
    if primary_valid:
        metadata_extents.extend(primary.get("metadata_extents", []))
    if backup_valid:
        metadata_extents.extend(backup.get("metadata_extents", []))
    unique_extents = []
    seen = set()
    for item in metadata_extents:
        key = (item["start_bytes"], item["size_bytes"])
        if key not in seen:
            seen.add(key)
            unique_extents.append(item)

    metadata = {
        "geometry_verified": geometry_verified,
        "source_copy": "primary" if primary_valid else "backup",
        "disk_guid": selected.get("disk_guid", ""),
        "first_usable_lba": selected["first_usable_lba"],
        "last_usable_lba": selected["last_usable_lba"],
        "usable_start_bytes": selected["first_usable_lba"] * sector_size,
        "usable_end_bytes": (selected["last_usable_lba"] + 1) * sector_size,
        "entry_count": selected["entry_count"],
        "entry_size": selected["entry_size"],
        # Keep the independent CRC results separate from overall copy/layout
        # validity. A valid header CRC does not imply a valid entry-array CRC.
        "primary_header_crc_valid": bool(primary.get("header_crc_valid")),
        "primary_entries_crc_valid": bool(primary.get("entries_crc_valid")),
        "backup_header_crc_valid": bool(backup and backup.get("header_crc_valid")),
        "backup_entries_crc_valid": bool(backup and backup.get("entries_crc_valid")),
        "copies_consistent": copies_consistent,
        "protective_mbr_valid": protective_mbr_valid,
        "protective_mbr_size_matches_disk": protective_mbr_size_matches_disk,
        "protective_mbr_size_saturated": protective_mbr_size_saturated,
        "metadata_extents": unique_extents,
        "warnings": warnings,
    }
    return {"style": style, "partitions": selected.get("partitions", []), "metadata": metadata}
