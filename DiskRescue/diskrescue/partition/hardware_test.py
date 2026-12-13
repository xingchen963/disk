"""Read-only physical-disk validation for the designated DiskRescue test drive.

The command verifies one Windows PhysicalDrive identity, reads only the
partition-table metadata extents reported by the existing parser, re-reads
those extents to detect unstable results, and exports a checksummed metadata
backup to a caller-selected path on a different mounted volume.
No physical-disk write API is used.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any, Callable

from ..disk_layout import _RawDisk, get_disk_layout, list_windows_disks
from .models import (
    DiskIdentity,
    FreeExtent,
    Partition,
    PartitionLayout,
    PartitionRole,
    PartitionTableType,
)
from .recovery_simulation import simulate_gpt_backup_restore
from .transaction import (
    PartitionTableBackup,
    TransactionSafetyError,
    capture_partition_table_backup,
    verify_backup_matches_layout,
)

TARGET_DISK_NUMBER = 2
TARGET_MODEL = "ST3000DM001-1ER166"
MIN_TARGET_CAPACITY = 2_900_000_000_000
MAX_TARGET_CAPACITY = 3_100_000_000_000


class HardwareValidationError(RuntimeError):
    """The live physical disk is not the expected safe test target."""


def _normalized_token(value: Any) -> str:
    return "".join(character for character in str(value or "").casefold() if character.isalnum())


def _verify_target_identity(
    number: int,
    model: str,
    serial: str,
    size_bytes: int,
    bus_type: str,
    partition_style: str,
    expected_serial: str = "",
) -> None:
    if int(number) != TARGET_DISK_NUMBER:
        raise HardwareValidationError(
            f"拒绝测试：目标必须是 Windows 磁盘 {TARGET_DISK_NUMBER}，当前为磁盘 {number}。"
        )
    expected = _normalized_token(TARGET_MODEL)
    observed = _normalized_token(model)
    if expected not in observed:
        raise HardwareValidationError(
            f"拒绝测试：型号不匹配。期望 {TARGET_MODEL}，系统报告 {model or '未知'}。"
        )
    if not MIN_TARGET_CAPACITY <= int(size_bytes) <= MAX_TARGET_CAPACITY:
        raise HardwareValidationError(
            f"拒绝测试：容量 {int(size_bytes)} 字节不在指定 3 TB 硬盘的安全识别范围内。"
        )
    if str(bus_type or "").strip().casefold() != "usb":
        raise HardwareValidationError(
            f"拒绝测试：总线类型不是 USB，系统报告 {bus_type or '未知'}。"
        )
    if not str(partition_style or "").strip().casefold().startswith("gpt"):
        raise HardwareValidationError(
            f"拒绝测试：预期 GPT 分区表，系统报告 {partition_style or '未知'}。"
        )
    if expected_serial:
        if not serial or str(serial).strip().casefold() != expected_serial.strip().casefold():
            raise HardwareValidationError("拒绝测试：磁盘序列号与用户指定值不一致。")


def _partition_table_type(style: str) -> PartitionTableType:
    value = str(style or "").strip().casefold()
    if value.startswith("gpt"):
        return PartitionTableType.GPT
    if value.startswith("mbr"):
        return PartitionTableType.MBR
    if "apm" in value or "apple partition" in value:
        return PartitionTableType.APM
    if "bsd" in value or "disklabel" in value:
        return PartitionTableType.BSD_DISKLABEL
    if "vtoc" in value or "solaris" in value:
        return PartitionTableType.SOLARIS_VTOC
    return PartitionTableType.UNKNOWN


def _partition_role(row: dict[str, Any]) -> PartitionRole:
    guid = str(row.get("PartitionTypeGuid") or row.get("GptType") or "").strip().casefold()
    name = str(row.get("PartitionTypeName") or "").casefold()
    if guid == "c12a7328-f81f-11d2-ba4b-00a0c93ec93b" or "efi system" in name:
        return PartitionRole.EFI_SYSTEM
    if guid == "e3c9e316-0b5c-4db8-817d-f92df00215ae" or "microsoft reserved" in name:
        return PartitionRole.MICROSOFT_RESERVED
    if guid == "de94bba4-06d1-4d40-a16a-bfd50179d6ac" or "recovery" in name:
        return PartitionRole.RECOVERY
    if "swap" in name:
        return PartitionRole.SWAP
    if "lvm" in name:
        return PartitionRole.LVM
    if "raid" in name:
        return PartitionRole.RAID
    return PartitionRole.DATA


def build_verified_layout(snapshot: dict[str, Any]) -> PartitionLayout:
    """Convert one get_disk_layout result to the core byte-based model."""
    metadata = snapshot.get("partition_table_metadata") or {}
    if not isinstance(metadata, dict):
        raise HardwareValidationError("分区表解析器未返回有效元数据。")

    number = int(snapshot.get("disk_number", -1))
    if number != TARGET_DISK_NUMBER:
        raise HardwareValidationError("分区扫描结果与指定 PhysicalDrive 编号不一致。")

    size_bytes = int(snapshot.get("disk_size") or 0)
    logical_sector = int(snapshot.get("logical_sector_size") or 0)
    physical_sector = int(snapshot.get("physical_sector_size") or 0)
    model = str(snapshot.get("friendly_name") or "")
    serial = str(snapshot.get("serial_number") or "")
    bus_type = str(snapshot.get("bus_type") or "")
    style = str(snapshot.get("partition_table_style") or "")
    table_type = _partition_table_type(style)

    if table_type is not PartitionTableType.GPT:
        raise HardwareValidationError("本次实机验证仅接受已识别的 GPT 分区表。")
    if not bool(snapshot.get("geometry_verified")):
        warnings = snapshot.get("partition_warnings") or []
        detail = "；".join(str(item) for item in warnings[:5])
        raise HardwareValidationError(
            "GPT 几何尚未通过主备份表验证，拒绝生成实机备份。"
            + (f"解析警告：{detail}" if detail else "")
        )

    usable_start = snapshot.get("usable_start_bytes")
    usable_end = snapshot.get("usable_end_bytes")
    if usable_start is None or usable_end is None:
        raise HardwareValidationError("GPT 解析结果缺少可用边界。")

    metadata_rows = snapshot.get("metadata_extents")
    if metadata_rows is None:
        metadata_rows = metadata.get("metadata_extents")
    if not metadata_rows:
        raise HardwareValidationError("GPT 解析器没有提供备份所需的元数据范围。")

    metadata_extents = [
        FreeExtent(int(item["start_bytes"]), int(item["size_bytes"]))
        for item in metadata_rows
    ]

    disk = DiskIdentity(
        device_path=fr"\\.\PhysicalDrive{number}",
        model=model,
        serial=serial,
        size_bytes=size_bytes,
        logical_sector_size=logical_sector,
        physical_sector_size=physical_sector,
        bus_type=bus_type,
        platform="windows",
    )

    partitions: list[Partition] = []
    for index, row in enumerate(snapshot.get("partitions") or [], start=1):
        if not isinstance(row, dict) or row.get("IsContainer") or row.get("IsNestedPartition"):
            continue
        part_size = int(row.get("Size") or 0)
        if part_size <= 0:
            continue
        drive = str(row.get("DriveLetter") or "").strip().rstrip(":")
        paths = row.get("AccessPaths") or []
        if isinstance(paths, str):
            paths = [paths]
        mount_candidates = ([f"{drive}:\\"] if drive else []) + [
            str(path).strip() for path in paths if str(path).strip()
        ]
        mounts_list = []
        seen_mounts = set()
        for mount_path in mount_candidates:
            normalized_mount = mount_path.rstrip("\\/").casefold()
            if normalized_mount and normalized_mount not in seen_mounts:
                seen_mounts.add(normalized_mount)
                mounts_list.append(mount_path)
        mounts = tuple(mounts_list)
        flags = tuple(
            name for key, name in (
                ("IsBoot", "boot"),
                ("IsSystem", "system"),
                ("IsHidden", "hidden"),
                ("IsReadOnly", "read_only"),
                ("IsOffline", "offline"),
            ) if row.get(key)
        )
        partitions.append(Partition(
            number=int(row.get("PartitionNumber") or index),
            start_bytes=int(row.get("Offset") or 0),
            size_bytes=part_size,
            table_type=table_type,
            role=_partition_role(row),
            type_id=str(row.get("PartitionTypeGuid") or row.get("MbrType") or ""),
            unique_id=str(row.get("PartitionUniqueGuid") or ""),
            name=str(row.get("PartitionName") or ""),
            filesystem=str(row.get("FileSystem") or row.get("DetectedFileSystem") or ""),
            filesystem_label=str(row.get("FileSystemLabel") or ""),
            mount_points=mounts,
            flags=flags,
            attributes={
                "is_boot": bool(row.get("IsBoot")),
                "is_system": bool(row.get("IsSystem")),
                "is_mounted": bool(mounts),
            },
        ))

    entry_count = metadata.get("entry_count")
    return PartitionLayout(
        disk=disk,
        table_type=table_type,
        partitions=partitions,
        warnings=[str(item) for item in snapshot.get("partition_warnings") or []],
        source=str(snapshot.get("partition_table_source") or "raw"),
        usable_start_bytes=int(usable_start),
        usable_end_bytes=int(usable_end),
        metadata_extents=metadata_extents,
        geometry_verified=True,
        max_partition_entries=int(entry_count) if entry_count else None,
    )


def _write_backup_exclusive(output_path: str | os.PathLike[str], backup: PartitionTableBackup,
                            forbidden_drive_letters: set[str]) -> Path:
    destination = Path(output_path).expanduser()
    if not destination.is_absolute():
        raise HardwareValidationError("备份输出路径必须是绝对路径，避免误写到测试盘。")
    drive = destination.drive.rstrip(":").upper()
    if os.name == "nt" and not drive:
        raise HardwareValidationError(
            "备份输出必须位于具有明确盘符的本地卷，拒绝使用无法核对的路径。"
        )
    if drive and drive in forbidden_drive_letters:
        raise HardwareValidationError(
            f"拒绝保存备份：输出位置位于测试盘挂载卷 {drive}: 上。"
        )
    destination.parent.mkdir(parents=True, exist_ok=True)
    payload = backup.to_bytes()
    try:
        with destination.open("xb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError as exc:
        raise HardwareValidationError(
            f"备份文件已存在，拒绝覆盖：{destination}"
        ) from exc
    except Exception:
        try:
            destination.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return destination


def run_read_only_physical_disk_test(
    *,
    output_path: str | os.PathLike[str],
    expected_serial: str = "",
    inventory_reader: Callable[[], list[dict[str, Any]]] = list_windows_disks,
    layout_reader: Callable[..., dict[str, Any]] = get_disk_layout,
    raw_disk_factory: Callable[[int], Any] = _RawDisk,
) -> dict[str, Any]:
    """Verify the designated physical disk and create an external metadata backup."""
    inventory = inventory_reader()
    matches = [
        row for row in inventory
        if int(row.get("Number", -1)) == TARGET_DISK_NUMBER
    ]
    if len(matches) != 1:
        raise HardwareValidationError(
            f"Windows 磁盘清单中没有唯一的磁盘 {TARGET_DISK_NUMBER}。"
        )

    first = matches[0]
    first_model = str(first.get("FriendlyName") or first.get("Model") or "")
    first_serial = str(first.get("SerialNumber") or "")
    first_size = int(first.get("Size") or 0)
    first_bus = str(first.get("BusType") or "")
    first_style = str(first.get("PartitionStyle") or "")
    stable_identity_fields = ("SerialNumber", "UniqueId", "Guid", "Path")
    first_stable_identity = {
        key: str(first.get(key) or "").strip()
        for key in stable_identity_fields
        if str(first.get(key) or "").strip()
    }
    if not first_stable_identity:
        raise HardwareValidationError(
            "Windows 未提供磁盘序列号、UniqueId、磁盘 GUID 或设备路径，"
            "无法对 3 TB 测试盘进行二次身份确认。"
        )
    _verify_target_identity(
        TARGET_DISK_NUMBER, first_model, first_serial, first_size,
        first_bus, first_style, expected_serial,
    )

    snapshot = layout_reader(
        serial=first_serial,
        model=first_model,
        capacity_bytes=first_size,
        disk_number=TARGET_DISK_NUMBER,
    )
    if snapshot.get("error"):
        raise HardwareValidationError(str(snapshot["error"]))
    layout = build_verified_layout(snapshot)
    if (
        layout.disk.serial.strip().casefold() != first_serial.strip().casefold()
        or layout.disk.size_bytes != first_size
        or _normalized_token(layout.disk.model) != _normalized_token(first_model)
    ):
        raise HardwareValidationError("分区布局读取结果的设备身份与 Windows 磁盘清单不一致。")

    _verify_target_identity(
        TARGET_DISK_NUMBER,
        layout.disk.model,
        layout.disk.serial,
        layout.disk.size_bytes,
        layout.disk.bus_type,
        snapshot.get("partition_style") or snapshot.get("partition_table_style") or "",
        expected_serial,
    )

    raw_disk = raw_disk_factory(TARGET_DISK_NUMBER)
    if getattr(raw_disk, "handle", None) is None:
        error = getattr(raw_disk, "error", "") or "Windows 未返回底层错误详情。"
        raise HardwareValidationError(f"无法只读打开物理磁盘：{error}")

    try:
        backup = capture_partition_table_backup(layout, raw_disk.read)
        # Read every metadata range a second time. A changed or unstable read
        # invalidates the result instead of exporting a questionable backup.
        for extent in backup.extents:
            reread = raw_disk.read(extent.start_bytes, extent.size_bytes)
            if not isinstance(reread, bytes) or reread != extent.data:
                raise HardwareValidationError(
                    f"分区表元数据在重复读取时发生变化：偏移 {extent.start_bytes}。"
                )
        raw_read_error = str(getattr(raw_disk, "error", "") or "")
        if raw_read_error:
            raise HardwareValidationError("物理磁盘读取报告错误：" + raw_read_error)
    finally:
        raw_disk.close()

    # Re-enumerate and reparse after the backup. The result must still belong
    # to the same device and exact layout that was read before the backup.
    final_inventory = inventory_reader()
    final_matches = [
        row for row in final_inventory
        if int(row.get("Number", -1)) == TARGET_DISK_NUMBER
    ]
    if len(final_matches) != 1:
        raise HardwareValidationError("备份期间磁盘 2 已从 Windows 磁盘清单中消失或变得不唯一。")
    final = final_matches[0]
    for key, expected_value in first_stable_identity.items():
        observed_value = str(final.get(key) or "").strip()
        if not observed_value or observed_value.casefold() != expected_value.casefold():
            raise HardwareValidationError(
                f"备份期间磁盘身份字段 {key} 发生变化，拒绝保存备份。"
            )
    _verify_target_identity(
        TARGET_DISK_NUMBER,
        str(final.get("FriendlyName") or final.get("Model") or ""),
        str(final.get("SerialNumber") or ""),
        int(final.get("Size") or 0),
        str(final.get("BusType") or ""),
        str(final.get("PartitionStyle") or ""),
        expected_serial,
    )

    final_snapshot = layout_reader(
        serial=str(final.get("SerialNumber") or ""),
        model=str(final.get("FriendlyName") or final.get("Model") or ""),
        capacity_bytes=int(final.get("Size") or 0),
        disk_number=TARGET_DISK_NUMBER,
    )
    if final_snapshot.get("error"):
        raise HardwareValidationError("备份后重新读取分区表失败：" + str(final_snapshot["error"]))
    final_layout = build_verified_layout(final_snapshot)
    mismatches = verify_backup_matches_layout(backup, final_layout)
    if mismatches:
        raise HardwareValidationError(
            "备份期间磁盘身份或分区布局发生变化： " + "；".join(mismatches)
        )

    mounted_letters = {
        str(row.get("DriveLetter") or "").strip().rstrip(":").upper()
        for row in snapshot.get("partitions") or []
        if str(row.get("DriveLetter") or "").strip()
    }
    destination = _write_backup_exclusive(output_path, backup, mounted_letters)
    try:
        # Verify the actual file that reached the destination volume, not just
        # the in-memory object that was prepared before writing.
        stored_backup = PartitionTableBackup.from_bytes(destination.read_bytes())
        stored_mismatches = verify_backup_matches_layout(stored_backup, final_layout)
        if stored_mismatches:
            raise HardwareValidationError(
                "备份文件落盘后的设备/布局复验失败：" + "；".join(stored_mismatches)
            )
        if stored_backup != backup:
            raise HardwareValidationError("备份文件落盘后的内容与原始读取结果不一致。")
    except Exception as exc:
        try:
            destination.unlink(missing_ok=True)
        except OSError:
            pass
        if isinstance(exc, HardwareValidationError):
            raise
        raise HardwareValidationError(f"备份文件落盘后重新读取或校验失败：{exc}") from exc

    return {
        "result": "PASS",
        "test_mode": "READ_ONLY",
        "physical_disk_number": TARGET_DISK_NUMBER,
        "device_path": layout.disk.device_path,
        "model": layout.disk.model,
        "serial": layout.disk.serial,
        "windows_unique_id": str(first.get("UniqueId") or ""),
        "capacity_bytes": layout.disk.size_bytes,
        "capacity_tb_decimal": round(layout.disk.size_bytes / 1_000_000_000_000, 3),
        "capacity_gib": round(layout.disk.size_bytes / (1024 ** 3), 1),
        "bus_type": layout.disk.bus_type,
        "partition_table": layout.table_type.value,
        "geometry_verified": layout.geometry_verified,
        "partitions": [
            {
                "number": item.number,
                "start_bytes": item.start_bytes,
                "size_bytes": item.size_bytes,
                "filesystem": item.filesystem,
                "role": item.role.value,
                "mount_points": list(item.mount_points),
            }
            for item in layout.partitions
        ],
        "free_extents": [
            {"start_bytes": item.start_bytes, "size_bytes": item.size_bytes}
            for item in layout.free_extents()
        ],
        "backup": {
            "path": str(destination),
            "format_version": backup.format_version,
            "extent_count": len(backup.extents),
            "total_bytes": sum(item.size_bytes for item in backup.extents),
            "manifest_sha256": backup.manifest_sha256,
            "verified": not stored_backup.verify(),
            "readback_verified": True,
            "file_size_bytes": destination.stat().st_size,
            "extents": [
                {
                    "start_bytes": item.start_bytes,
                    "size_bytes": item.size_bytes,
                    "sha256": item.sha256,
                }
                for item in backup.extents
            ],
        },
        "physical_disk_write_attempted": False,
        "notes": [
            "Only parser-identified partition-table metadata was read.",
            "Backup file was created on a volume other than the test disk's mounted drive letters.",
            "No physical-disk write, restore, format, resize, create, or delete operation was performed.",
        ],
    }



def run_saved_backup_restore_simulation(
    backup_path: str | os.PathLike[str],
    *,
    inventory_reader: Callable[[], list[dict[str, Any]]] = list_windows_disks,
    layout_reader: Callable[..., dict[str, Any]] = get_disk_layout,
) -> dict[str, Any]:
    """Revalidate Disk 2 and simulate its saved GPT backup on sparse memory only."""
    source = Path(backup_path).expanduser()
    if not source.is_absolute():
        raise HardwareValidationError("备份文件路径必须是绝对路径。")
    if os.name == "nt" and not source.drive:
        raise HardwareValidationError("备份文件必须位于具有明确盘符的卷。")

    try:
        backup = PartitionTableBackup.from_bytes(source.read_bytes())
    except OSError as exc:
        raise HardwareValidationError(f"无法读取分区表备份文件：{exc}") from exc

    if not backup.serial.strip():
        raise HardwareValidationError("备份缺少磁盘序列号，无法确认其来源设备。")
    if backup.device_path.strip().casefold() != fr"\\.\PhysicalDrive{TARGET_DISK_NUMBER}".casefold():
        raise HardwareValidationError("备份设备路径不是指定的 Windows 磁盘 2。")

    inventory = inventory_reader()
    matches = [
        row for row in inventory
        if int(row.get("Number", -1)) == TARGET_DISK_NUMBER
    ]
    if len(matches) != 1:
        raise HardwareValidationError("Windows 磁盘清单中没有唯一的磁盘 2。")
    current = matches[0]
    model = str(current.get("FriendlyName") or current.get("Model") or "")
    serial = str(current.get("SerialNumber") or "")
    size_bytes = int(current.get("Size") or 0)
    bus_type = str(current.get("BusType") or "")
    style = str(current.get("PartitionStyle") or "")
    _verify_target_identity(
        TARGET_DISK_NUMBER,
        model,
        serial,
        size_bytes,
        bus_type,
        style,
        expected_serial=backup.serial,
    )
    if _normalized_token(model) != _normalized_token(backup.model):
        raise HardwareValidationError("当前磁盘型号与备份记录不一致。")
    if size_bytes != backup.disk_size_bytes:
        raise HardwareValidationError("当前磁盘容量与备份记录不一致。")
    if int(current.get("LogicalSectorSize") or 0) != backup.logical_sector_size:
        raise HardwareValidationError("当前磁盘逻辑扇区大小与备份记录不一致。")
    if int(current.get("PhysicalSectorSize") or 0) != backup.physical_sector_size:
        raise HardwareValidationError("当前磁盘物理扇区大小与备份记录不一致。")

    snapshot = layout_reader(
        serial=serial,
        model=model,
        capacity_bytes=size_bytes,
        disk_number=TARGET_DISK_NUMBER,
    )
    if snapshot.get("error"):
        raise HardwareValidationError("重新读取当前分区表失败：" + str(snapshot["error"]))
    layout = build_verified_layout(snapshot)

    mounted_letters = {
        str(row.get("DriveLetter") or "").strip().rstrip(":").upper()
        for row in snapshot.get("partitions") or []
        if str(row.get("DriveLetter") or "").strip()
    }
    backup_drive = source.drive.rstrip(":").upper()
    if backup_drive and backup_drive in mounted_letters:
        raise HardwareValidationError(
            f"备份文件位于测试盘自身的挂载卷 {backup_drive}:，拒绝将其作为外部备份使用。"
        )

    result = simulate_gpt_backup_restore(backup, layout)
    return {
        "result": result.result,
        "test_mode": "IN_MEMORY_RESTORE_SIMULATION",
        "physical_disk_number": TARGET_DISK_NUMBER,
        "device_path": layout.disk.device_path,
        "model": layout.disk.model,
        "serial": layout.disk.serial,
        "backup_path": str(source),
        "partition_table": backup.table_type,
        "disk_size_bytes": result.disk_size_bytes,
        "virtual_backend": result.backend,
        "restored_extent_count": result.restored_extent_count,
        "restored_metadata_bytes": result.restored_metadata_bytes,
        "checks": result.checks,
        "blockers": list(result.blockers),
        "warnings": list(result.warnings),
        "restored_partitions": list(result.restored_partitions),
        "physical_disk_write_attempted": result.physical_disk_write_attempted,
        "notes": [
            "The live physical disk was re-enumerated and its current layout was read-only revalidated.",
            "Backup metadata was reconstructed only in a sparse in-memory virtual disk.",
            "No partition-table metadata was written to the physical test disk.",
        ],
    }



def main() -> int:
    parser = argparse.ArgumentParser(
        description="DiskRescue read-only validation and in-memory GPT restore simulation for Disk 2."
    )
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument(
        "--output",
        help="Create a read-only metadata backup at this absolute path on a volume other than the test disk.",
    )
    modes.add_argument(
        "--simulate-backup",
        help="Revalidate Disk 2 and simulate this saved GPT backup on a sparse in-memory virtual disk.",
    )
    parser.add_argument(
        "--serial",
        default="",
        help="Optional exact disk serial number; applies only when creating a backup with --output.",
    )
    args = parser.parse_args()
    try:
        if args.output:
            report = run_read_only_physical_disk_test(
                output_path=args.output,
                expected_serial=args.serial,
            )
        else:
            report = run_saved_backup_restore_simulation(args.simulate_backup)
    except (HardwareValidationError, TransactionSafetyError, OSError, ValueError) as exc:
        print(json.dumps({
            "result": "BLOCKED",
            "test_mode": (
                "IN_MEMORY_RESTORE_SIMULATION"
                if args.simulate_backup else "READ_ONLY"
            ),
            "physical_disk_write_attempted": False,
            "error": str(exc),
        }, ensure_ascii=False, indent=2))
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("result") == "PASS" else 2


if __name__ == "__main__":
    raise SystemExit(main())
