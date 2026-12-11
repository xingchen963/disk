"""Bounded, read-only filesystem identification.

A positive match is a format candidate, not a filesystem integrity check.
This module never mounts, replays journals, decrypts, repairs, or writes.
"""
from __future__ import annotations

import struct
from dataclasses import asdict
from typing import Callable

from .capabilities import get_filesystem_capabilities

ReadAt = Callable[[int, int], bytes]
HEAD_PROBE_BYTES = 128 * 1024
MAX_PROBE_BYTES = 1024 * 1024
UFS_MAGIC_OFFSET = 1372
ZFS_RING_OFFSET = 128 * 1024
ZFS_RING_SIZE = 128 * 1024
ZFS_UBERBLOCK_MAGIC = 0x00BAB10C


def _u16(data: bytes, offset: int, endian: str = "<") -> int:
    return struct.unpack_from(endian + "H", data, offset)[0]


def _u32(data: bytes, offset: int, endian: str = "<") -> int:
    return struct.unpack_from(endian + "I", data, offset)[0]


def _u64(data: bytes, offset: int, endian: str = "<") -> int:
    return struct.unpack_from(endian + "Q", data, offset)[0]


def _power_of_two(value: int) -> bool:
    return value > 0 and (value & (value - 1)) == 0


def _read_bounded(read_at: ReadAt, size: int, offset: int, length: int) -> bytes:
    if offset < 0 or length <= 0 or length > MAX_PROBE_BYTES:
        return b""
    if offset + length > size:
        return b""
    try:
        data = read_at(offset, length)
    except (OSError, ValueError, TypeError):
        return b""
    return bytes(data[:length]) if data is not None else b""


def _candidate(
    name: str,
    evidence: str,
    *,
    confidence: str = "medium",
    validation: str = "signature_only",
    warnings: tuple[str, ...] = (),
) -> dict:
    return {
        "filesystem": name,
        "evidence": evidence,
        "confidence": confidence,
        "validation": validation,
        "warnings": list(warnings),
    }


def _head_candidate(data: bytes, partition_size: int) -> dict | None:
    if not data:
        return None

    if len(data) >= 11 and data[3:9] == b"FVE-FS":
        return _candidate(
            "BitLocker 加密卷",
            "偏移 3 的 FVE-FS 卷引导签名",
            confidence="high",
            validation="header_signature",
            warnings=("仅确认 BitLocker 容器签名；未解密或验证卷内文件系统。",),
        )

    if len(data) >= 512 and data[3:11] == b"NTFS    ":
        bps, spc = _u16(data, 11), data[13]
        total_sectors = _u64(data, 40)
        valid = (
            bps in (512, 1024, 2048, 4096)
            and _power_of_two(spc)
            and spc <= 128
            and total_sectors > 0
            and total_sectors * bps <= max(partition_size, bps)
        )
        return _candidate(
            "NTFS",
            "NTFS OEM ID；" + ("BPB 扇区/簇几何合理" if valid else "仅 OEM ID"),
            confidence="high" if valid else "medium",
            validation="header_sanity_checked" if valid else "signature_only",
            warnings=() if valid else ("NTFS OEM ID 匹配，但 BPB 几何字段未通过基本合理性检查。",),
        )

    if len(data) >= 512 and data[3:11] == b"EXFAT   ":
        bps_shift, spc_shift, fats = data[108], data[109], data[110]
        volume_length = _u64(data, 72)
        fat_offset, fat_length = _u32(data, 80), _u32(data, 84)
        heap_offset, clusters = _u32(data, 88), _u32(data, 92)
        root_cluster = _u32(data, 96)
        valid = (
            data[11:64] == bytes(53)
            and data[510:512] == b"\x55\xaa"
            and 9 <= bps_shift <= 12
            and 0 <= spc_shift <= 25 - bps_shift
            and fats in (1, 2)
            and volume_length > 0
            and fat_offset > 0 and fat_length > 0
            and heap_offset >= fat_offset + fat_length * fats
            and clusters > 0
            and heap_offset + clusters * (1 << spc_shift) <= volume_length
            and 2 <= root_cluster <= clusters + 1
            and volume_length * (1 << bps_shift) <= max(partition_size, 1 << bps_shift)
        )
        return _candidate(
            "exFAT",
            "exFAT OEM ID；" + ("引导区 BPB 几何合理" if valid else "仅 OEM ID"),
            confidence="high" if valid else "medium",
            validation="header_sanity_checked" if valid else "signature_only",
            warnings=() if valid else ("exFAT OEM ID 匹配，但引导区结构未通过基本合理性检查。",),
        )

    if len(data) >= 7 and data[3:7] == b"ReFS":
        return _candidate(
            "ReFS（签名候选）", "偏移 3 的 ReFS 签名",
            confidence="medium", validation="signature_only",
            warnings=("ReFS 仅作签名候选识别；未解析 ReFS 元数据。",),
        )

    if len(data) >= 8 and data[:6] == b"LUKS\xba\xbe":
        version = _u16(data, 6)
        valid = version in (1, 2)
        return _candidate(
            "LUKS 加密容器", f"LUKS 魔数；头版本 {version}",
            confidence="high" if valid else "medium",
            validation="header_sanity_checked" if valid else "signature_only",
            warnings=("仅识别加密容器；不解密、不挂载。",),
        )

    if len(data) >= 1024 + 340 and _u16(data, 1080) == 0xEF53:
        revision = _u32(data, 1024 + 76)
        compat = _u32(data, 1024 + 92)
        incompat = _u32(data, 1024 + 96)
        ro_compat = _u32(data, 1024 + 100)
        blocks_low = _u32(data, 1024 + 4)
        log_block_size = _u32(data, 1024 + 24)
        blocks_per_group = _u32(data, 1024 + 32)
        inodes_per_group = _u32(data, 1024 + 40)
        blocks_high = _u32(data, 1024 + 336)
        block_size = 1024 << log_block_size if log_block_size <= 6 else 0
        blocks = blocks_low | (blocks_high << 32 if incompat & 0x80 else 0)
        geometry_ok = (
            revision <= 1 and block_size > 0 and blocks > 0
            and blocks_per_group > 0 and inodes_per_group > 0
            and blocks * block_size <= max(partition_size, block_size)
        )
        if revision == 0:
            name = "ext2"
        elif incompat & (0x40 | 0x80 | 0x200 | 0x4000) or ro_compat & (0x40 | 0x100 | 0x200):
            name = "ext4"
        elif compat & 0x04:
            name = "ext3"
        else:
            name = "ext 系列（版本待确认）"
        return _candidate(
            name,
            "ext 超级块魔数 0xEF53" + ("；超级块几何合理" if geometry_ok else ""),
            confidence="high" if geometry_ok else "medium",
            validation="header_sanity_checked" if geometry_ok else "signature_only",
            warnings=() if geometry_ok else ("ext 魔数匹配，但超级块几何字段未通过基本合理性检查。",),
        )

    if len(data) >= 112 and data[:4] == b"XFSB":
        block_size, data_blocks = _u32(data, 4, ">"), _u64(data, 8, ">")
        version = _u16(data, 100, ">")
        valid = (
            _power_of_two(block_size) and 512 <= block_size <= 65536
            and data_blocks > 0
            and data_blocks * block_size <= max(partition_size, block_size)
            and version > 0
        )
        return _candidate(
            "XFS",
            "XFSB 超级块魔数" + ("；块大小/容量字段合理" if valid else ""),
            confidence="high" if valid else "medium",
            validation="header_sanity_checked" if valid else "signature_only",
            warnings=() if valid else ("XFSB 匹配，但超级块几何字段未通过基本合理性检查。",),
        )

    btrfs_magic_offset = 0x10040
    if len(data) >= btrfs_magic_offset + 8 and data[btrfs_magic_offset:btrfs_magic_offset + 8] == b"_BHRfS_M":
        fsid = data[btrfs_magic_offset - 0x20:btrfs_magic_offset - 0x10]
        total_bytes = _u64(data, btrfs_magic_offset + 0x30) if len(data) >= btrfs_magic_offset + 0x38 else 0
        devices = _u64(data, btrfs_magic_offset + 0x48) if len(data) >= btrfs_magic_offset + 0x50 else 0
        sector_size = _u32(data, btrfs_magic_offset + 0x50) if len(data) >= btrfs_magic_offset + 0x54 else 0
        node_size = _u32(data, btrfs_magic_offset + 0x54) if len(data) >= btrfs_magic_offset + 0x58 else 0
        valid = (
            fsid != bytes(16) and total_bytes > 0
            and total_bytes <= max(partition_size, 1) and devices > 0
            and _power_of_two(sector_size) and 512 <= sector_size <= 65536
            and node_size >= sector_size and node_size <= 65536
            and node_size % sector_size == 0
        )
        return _candidate(
            "Btrfs",
            "Btrfs 超级块魔数 _BHRfS_M" + ("；超级块字段合理" if valid else ""),
            confidence="high" if valid else "medium",
            validation="header_sanity_checked" if valid else "signature_only",
            warnings=() if valid else ("Btrfs 魔数匹配；超级块校验和及完整元数据尚未验证。",),
        )

    if len(data) >= 48 and data[32:36] == b"NXSB":
        block_size, block_count = _u32(data, 36), _u64(data, 40)
        valid = (
            _power_of_two(block_size) and 4096 <= block_size <= 65536
            and block_count > 0
            and block_count * block_size <= max(partition_size, block_size)
        )
        return _candidate(
            "Apple APFS",
            "APFS 容器超级块 NXSB" + ("；块几何合理" if valid else ""),
            confidence="high" if valid else "medium",
            validation="header_sanity_checked" if valid else "signature_only",
            warnings=() if valid else ("APFS NXSB 匹配；容器结构和校验尚未解析。",),
        )

    if len(data) >= 1070 and data[1024:1026] in (b"H+", b"HX"):
        signature = data[1024:1026]
        version, block_size = _u16(data, 1026, ">"), _u32(data, 1064, ">")
        total_blocks = _u32(data, 1068, ">")
        valid = (
            version in (4, 5) and _power_of_two(block_size)
            and 512 <= block_size <= 1_048_576 and total_blocks > 0
            and total_blocks * block_size <= max(partition_size, block_size)
        )
        name = "Apple HFS+" if signature == b"H+" else "Apple HFSX"
        return _candidate(
            name,
            "HFS 卷头签名 " + signature.decode("ascii") + ("；卷块几何合理" if valid else ""),
            confidence="high" if valid else "medium",
            validation="header_sanity_checked" if valid else "signature_only",
            warnings=() if valid else ("HFS 卷头签名匹配；完整卷头和备用卷头校验由 HFS+ 读取器另行执行。",),
        )

    iso_offset = 16 * 2048
    if len(data) >= iso_offset + 7 and (
        data[iso_offset] == 1
        and data[iso_offset + 1:iso_offset + 6] == b"CD001"
        and data[iso_offset + 6] == 1
    ):
        return _candidate("ISO 9660", "LBA 16 主卷描述符 CD001", confidence="high", validation="header_sanity_checked")

    udf_offset = 32768
    if len(data) >= udf_offset + 2048 + 7:
        first_id = data[udf_offset + 1:udf_offset + 6]
        next_id = data[udf_offset + 2049:udf_offset + 2054]
        if first_id == b"BEA01" and next_id in (b"NSR02", b"NSR03"):
            return _candidate(
                "UDF", "UDF 卷识别序列 BEA01 + " + next_id.decode("ascii"),
                confidence="high", validation="header_sanity_checked",
            )

    if len(data) >= 544 and data[512:520] == b"LABELONE":
        label_type = data[536:544]
        valid = label_type == b"LVM2 001"
        return _candidate(
            "Linux LVM PV",
            "偏移 512 的 LABELONE 标签" + ("；类型 LVM2 001" if valid else ""),
            confidence="high" if valid else "medium",
            validation="header_sanity_checked" if valid else "signature_only",
            warnings=("仅识别 LVM 物理卷标签；未组装卷组或逻辑卷。",),
        )

    for page_size in (4096, 8192, 16384, 32768, 65536):
        marker_offset = page_size - 10
        if len(data) >= marker_offset + 10:
            marker = data[marker_offset:marker_offset + 10]
            if marker in (b"SWAPSPACE2", b"SWAP-SPACE"):
                return _candidate(
                    "Linux Swap", f"页大小 {page_size} 字节处的 Swap 尾部签名",
                    confidence="high", validation="header_signature",
                )

    if len(data) >= 512 and data[510:512] == b"\x55\xaa":
        bps, spc = _u16(data, 11), data[13]
        reserved, fats = _u16(data, 14), data[16]
        root_entries = _u16(data, 17)
        total_sectors = _u16(data, 19) or _u32(data, 32)
        fat_sectors = _u16(data, 22) or _u32(data, 36)
        valid_bpb = (
            bps in (512, 1024, 2048, 4096) and _power_of_two(spc)
            and spc <= 128 and reserved > 0 and fats in (1, 2)
            and total_sectors > 0 and fat_sectors > 0
            and total_sectors * bps <= max(partition_size, bps)
        )
        if valid_bpb:
            root_sectors = (root_entries * 32 + bps - 1) // bps
            data_sectors = total_sectors - (reserved + fats * fat_sectors + root_sectors)
            clusters = data_sectors // spc if data_sectors > 0 else 0
            name = "FAT12" if clusters < 4085 else "FAT16" if clusters < 65525 else "FAT32"
            return _candidate(
                name, "FAT BPB；引导签名、扇区/簇大小及 FAT 几何合理",
                confidence="high", validation="header_sanity_checked",
            )

    if len(data) >= 90 and data[82:90] == b"FAT32   ":
        name = "FAT32"
    elif len(data) >= 62 and data[54:62] == b"FAT16   ":
        name = "FAT16"
    elif len(data) >= 62 and data[54:62] == b"FAT12   ":
        name = "FAT12"
    else:
        name = ""
    if name:
        return _candidate(
            name, "FAT 引导扇区文本标记（BPB 几何未验证）",
            confidence="medium", validation="signature_only",
            warnings=("FAT 文本标记存在，但不能据此确认卷几何或完整性。",),
        )
    return None


def _probe_ufs(read_at: ReadAt, size: int) -> dict | None:
    for offset in (8192, 65536, 262144, 0):
        if offset + UFS_MAGIC_OFFSET + 4 > size:
            continue
        superblock = _read_bounded(read_at, size, offset, UFS_MAGIC_OFFSET + 4)
        if len(superblock) < UFS_MAGIC_OFFSET + 4:
            continue
        magic = superblock[UFS_MAGIC_OFFSET:UFS_MAGIC_OFFSET + 4]
        values = {int.from_bytes(magic, "little"), int.from_bytes(magic, "big")}
        if values.intersection({0x00011954, 0x0F242697}):
            return _candidate(
                "UFS1/FFS",
                f"UFS1/FFS 超级块魔数；分区内偏移 {offset + UFS_MAGIC_OFFSET}",
                warnings=("仅验证 UFS1/FFS 魔数位置；未解析 cylinder group 或目录。",),
            )
        if 0x19540119 in values:
            return _candidate(
                "UFS2/FFS",
                f"UFS2/FFS 超级块魔数；分区内偏移 {offset + UFS_MAGIC_OFFSET}",
                warnings=("仅验证 UFS2/FFS 魔数位置；未解析 cylinder group 或目录。",),
            )
    return None


def _probe_zfs(read_at: ReadAt, size: int) -> dict | None:
    if size < 1024 * 1024:
        return None
    labels = (0, 256 * 1024, max(size - 512 * 1024, 0), max(size - 256 * 1024, 0))
    for label_offset in dict.fromkeys(labels):
        ring_offset = label_offset + ZFS_RING_OFFSET
        length = min(ZFS_RING_SIZE, max(size - ring_offset, 0))
        ring = _read_bounded(read_at, size, ring_offset, length)
        if len(ring) < 1024:
            continue
        for slot in range(0, len(ring) - 31, 1024):
            magic = ring[slot:slot + 8]
            little, big = int.from_bytes(magic, "little"), int.from_bytes(magic, "big")
            if little != ZFS_UBERBLOCK_MAGIC and big != ZFS_UBERBLOCK_MAGIC:
                continue
            endian = "little" if little == ZFS_UBERBLOCK_MAGIC else "big"
            version = int.from_bytes(ring[slot + 8:slot + 16], endian)
            txg = int.from_bytes(ring[slot + 16:slot + 24], endian)
            if 1 <= version <= 5000 and txg > 0:
                return _candidate(
                    "ZFS",
                    f"ZFS vdev 标签 Uberblock 魔数；标签偏移 {label_offset}，环内偏移 {slot}",
                    warnings=("已找到合理的 Uberblock 候选；未验证校验和、池配置或 vdev 拓扑。",),
                )
    return None


def _type_inference(partition_type_name: str) -> str:
    lowered = str(partition_type_name or "").casefold()
    if "swap" in lowered:
        return "Linux Swap（按分区类型推断，未验证卷内容）"
    if "lvm" in lowered:
        return "Linux LVM PV"
    if "raid" in lowered:
        return "RAID"
    return ""


def _validation_label(validation: str) -> str:
    return {
        "header_sanity_checked": "已检查头部/几何基本合理性；未执行文件系统完整性校验",
        "header_signature": "已识别卷头签名；未验证卷内全部元数据",
        "signature_only": "仅签名识别；未验证文件系统结构完整性",
        "partition_type_inference": "未读取到文件系统签名；不能确认卷内容",
        "windows_reported": "Windows 已识别卷文件系统；不等于文件系统完整性检查",
        "unknown": "没有可确认的文件系统签名",
    }.get(validation, "仅识别候选")


def _capability_payload(name: str, windows_mounted: bool) -> dict:
    canonical = "UFS" if str(name).startswith("UFS") else name
    capability = get_filesystem_capabilities(canonical)
    payload = asdict(capability)
    hfs_catalog = str(name).casefold() in {"apple hfs+", "apple hfsx"}
    payload.update({
        "windows_volume_browse": bool(windows_mounted),
        "metadata_read": bool(windows_mounted or hfs_catalog),
        "directory_browse": bool(windows_mounted or hfs_catalog),
        "file_content_read": bool(windows_mounted),
        "raw_file_content_read": False,
        "writable": capability.writable,
    })
    runtime_operations = (
        "signature_detection", "windows_volume_browse", "metadata_read",
        "directory_browse", "file_content_read", "raw_file_content_read",
        "check", "format", "resize", "shrink", "grow", "change_label",
        "clone", "repair", "decrypt", "file_recovery", "partition_write",
    )
    payload["supported_operations"] = [
        operation for operation in runtime_operations if payload.get(operation)
    ]
    return payload


def probe_partition_filesystem(
    read_at: ReadAt,
    partition_size: int,
    partition_type_name: str = "",
    *,
    windows_filesystem: str = "",
    windows_mounted: bool = False,
) -> dict:
    """Probe using bounded partition-relative reads. Windows volume info wins."""
    size = max(0, int(partition_size or 0))
    head = _read_bounded(read_at, size, 0, min(size, HEAD_PROBE_BYTES))
    raw = _head_candidate(head, size)
    if raw is None:
        raw = _probe_ufs(read_at, size)
    if raw is None:
        raw = _probe_zfs(read_at, size)

    windows_name = str(windows_filesystem or "").strip()
    warnings = list(raw.get("warnings", [])) if raw else []
    if windows_name:
        if raw and raw["filesystem"].casefold() != windows_name.casefold():
            warnings.append(
                f"Windows Get-Volume 报告 {windows_name}，原始扇区探测候选为 "
                f"{raw['filesystem']}；以 Windows 卷信息作为当前主结果。"
            )
        return {
            "filesystem": windows_name,
            "source": "windows_volume",
            "source_label": "Windows Get-Volume",
            "confidence": "high",
            "confidence_label": "高（Windows 已报告）",
            "validation": "windows_reported",
            "validation_label": _validation_label("windows_reported"),
            "evidence": ["Windows Get-Volume.FileSystem"],
            "raw_candidate": raw["filesystem"] if raw else "",
            "warnings": warnings,
            "capabilities": _capability_payload(windows_name, windows_mounted),
        }

    if raw:
        return {
            "filesystem": raw["filesystem"],
            "source": "raw_signature",
            "source_label": raw["evidence"],
            "confidence": raw["confidence"],
            "confidence_label": "高（头部字段基本合理）" if raw["confidence"] == "high" else "中（签名候选）",
            "validation": raw["validation"],
            "validation_label": _validation_label(raw["validation"]),
            "evidence": [raw["evidence"]],
            "raw_candidate": raw["filesystem"],
            "warnings": warnings,
            "capabilities": _capability_payload(raw["filesystem"], windows_mounted),
        }

    inferred = _type_inference(partition_type_name)
    if inferred:
        return {
            "filesystem": inferred,
            "source": "partition_type",
            "source_label": "GPT/MBR 分区类型推断（卷内容未验证）",
            "confidence": "low",
            "confidence_label": "低（仅分区类型推断）",
            "validation": "partition_type_inference",
            "validation_label": _validation_label("partition_type_inference"),
            "evidence": [str(partition_type_name)],
            "raw_candidate": "",
            "warnings": ["分区类型只能提示预期用途，不能证明实际文件系统。"],
            "capabilities": _capability_payload(inferred, windows_mounted),
        }

    return {
        "filesystem": "",
        "source": "unknown",
        "source_label": "未检测到已知文件系统签名",
        "confidence": "none",
        "confidence_label": "未识别",
        "validation": "unknown",
        "validation_label": _validation_label("unknown"),
        "evidence": [],
        "raw_candidate": "",
        "warnings": [],
        "capabilities": _capability_payload("", windows_mounted),
    }


def probe_filesystem_bytes(
    data: bytes,
    partition_type_name: str = "",
    *,
    partition_size: int | None = None,
) -> dict | None:
    payload = bytes(data or b"")
    size = len(payload) if partition_size is None else max(0, int(partition_size))

    def read_at(offset: int, length: int) -> bytes:
        return payload[offset:offset + length]

    result = probe_partition_filesystem(read_at, size, partition_type_name)
    return result if result.get("filesystem") else None
