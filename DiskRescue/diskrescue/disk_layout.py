import ctypes
import json
import os
import struct
import subprocess
import uuid
from ctypes import wintypes
from typing import Any


def _hidden_subprocess_options() -> dict[str, Any]:
    if os.name != "nt":
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    return {
        "startupinfo": startupinfo,
        "creationflags": subprocess.CREATE_NO_WINDOW,
    }


def _run_powershell_json(command: str, timeout: int = 25) -> list[dict[str, Any]]:
    proc = subprocess.run(
        [
            "powershell.exe", "-NoLogo", "-NoProfile",
            "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-Command", command,
        ],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        **_hidden_subprocess_options(),
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"退出码 {proc.returncode}"
        raise RuntimeError(detail)
    try:
        data = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"PowerShell JSON 解析失败：{exc}") from exc
    if data is None:
        return []
    return data if isinstance(data, list) else [data]


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def list_windows_disks() -> list[dict[str, Any]]:
    """Enumerate physical disks through Windows Storage, independent of SMART support."""
    command = (
        "Get-Disk | Select-Object Number,FriendlyName,SerialNumber,UniqueId,Guid,Path,Location,Size,"
        "PartitionStyle,IsBoot,IsSystem,BusType,OperationalStatus,IsOffline,"
        "IsReadOnly,LogicalSectorSize,PhysicalSectorSize | ConvertTo-Json -Depth 4 -Compress"
    )
    try:
        rows = _run_powershell_json(command)
        return sorted(rows, key=lambda item: _as_int(item.get("Number"), 999999))
    except Exception as storage_error:
        # CIM is a fallback for older Windows/WinPE builds without the Storage cmdlets.
        cim_command = (
            "Get-CimInstance Win32_DiskDrive | Select-Object Index,DeviceID,PNPDeviceID,Model,"
            "SerialNumber,Size,InterfaceType,Status | ConvertTo-Json -Depth 3 -Compress"
        )
        try:
            rows = _run_powershell_json(cim_command)
        except Exception as cim_error:
            raise RuntimeError(
                f"Windows 磁盘枚举失败。Get-Disk：{storage_error}；Win32_DiskDrive：{cim_error}"
            ) from cim_error
        normalized = []
        for row in rows:
            number = _as_int(row.get("Index"), -1)
            if number < 0:
                continue
            normalized.append({
                "Number": number,
                "FriendlyName": row.get("Model") or "",
                "SerialNumber": row.get("SerialNumber") or "",
                "UniqueId": row.get("PNPDeviceID") or "",
                "Guid": "",
                "Path": row.get("DeviceID") or "",
                "Location": "",
                "PNPDeviceID": row.get("PNPDeviceID") or "",
                "Size": _as_int(row.get("Size")),
                "PartitionStyle": "Unknown",
                "BusType": row.get("InterfaceType") or "Unknown",
                "OperationalStatus": row.get("Status") or "Unknown",
                "IsOffline": False,
                "IsReadOnly": False,
                "LogicalSectorSize": 512,
                "PhysicalSectorSize": 512,
                "DeviceID": row.get("DeviceID") or f"\\\\.\\PhysicalDrive{number}",
                "_inventory_source": "Win32_DiskDrive",
            })
        return sorted(normalized, key=lambda item: item["Number"])


def _describe_pnp_veto(veto_type: int, veto_name: str = "") -> str:
    """Translate PNP_VETO_TYPE without treating every veto name as a process."""
    descriptions = {
        0: ("Windows 未说明具体拒绝原因", "拒绝标识"),
        1: ("旧式设备不支持安全移除", "设备实例"),
        2: ("设备仍有一个待完成的关闭操作", "设备实例"),
        3: ("Windows 应用程序否决了移除请求", "应用程序模块"),
        4: ("Windows 服务否决了移除请求", "服务名称"),
        5: (
            "Windows 检测到未关闭的设备句柄（系统没有提供占用进程名称）",
            "关联设备实例",
        ),
        6: ("设备自身拒绝了移除请求", "设备实例"),
        7: ("驱动程序拒绝了移除请求", "驱动程序名称"),
        8: ("设备不支持此移除请求", "设备实例"),
        9: ("设备供电不足，无法完成移除", "拒绝标识"),
        10: ("设备不能被禁用或移除", "设备实例"),
        11: ("旧式驱动程序阻止了移除请求", "服务名称"),
        12: ("当前进程权限不足，无法移除设备", "拒绝标识"),
        13: ("设备已经被移除", "拒绝标识"),
    }
    reason, name_label = descriptions.get(
        int(veto_type), ("Windows 返回了未知的 PnP 拒绝类型", "拒绝标识")
    )
    name = str(veto_name or "").strip()
    return f"{reason}；{name_label}：{name}" if name else reason


def _get_immediate_parent_devnode(cfgmgr, start_devinst: int):
    """Return the immediate PnP parent and its instance ID.

    Do not require CM_DEVCAP_REMOVABLE/EJECTSUPPORTED here: those capability
    bits describe different things and are not reliably exposed on every
    USB mass-storage parent. CM_Request_Device_Eject is the authority that
    decides whether this devnode can actually be safely removed.
    """
    get_parent = cfgmgr.CM_Get_Parent
    get_parent.argtypes = [
        ctypes.POINTER(wintypes.ULONG),
        wintypes.ULONG,
        wintypes.ULONG,
    ]
    get_parent.restype = wintypes.ULONG

    parent = wintypes.ULONG()
    result = int(get_parent(ctypes.byref(parent), wintypes.ULONG(start_devinst), 0))
    if result != 0:
        return None

    get_device_id = cfgmgr.CM_Get_Device_IDW
    get_device_id.argtypes = [
        wintypes.ULONG,
        wintypes.LPWSTR,
        wintypes.ULONG,
        wintypes.ULONG,
    ]
    get_device_id.restype = wintypes.ULONG

    instance_id_buffer = ctypes.create_unicode_buffer(1024)
    id_result = int(get_device_id(
        parent.value, instance_id_buffer, len(instance_id_buffer), 0
    ))
    instance_id = instance_id_buffer.value if id_result == 0 else ""
    return int(parent.value), instance_id

def safe_eject_windows_disk(disk_number: int) -> tuple[bool, str]:
    """Request safe removal on the immediate PnP parent of one physical disk."""
    if os.name != "nt":
        return False, "安全弹出仅支持 Windows。"
    try:
        number = int(disk_number)
    except (TypeError, ValueError):
        return False, "物理磁盘编号无效。"
    if number < 0:
        return False, "物理磁盘编号无效。"

    command = (
        f"$disk = Get-CimInstance Win32_DiskDrive -Filter 'Index = {number}'; "
        "if ($null -eq $disk -or [string]::IsNullOrWhiteSpace($disk.PNPDeviceID)) "
        "{ throw 'Windows 未能取得该磁盘的 PnP 设备实例 ID。' }; "
        "[pscustomobject]@{ PNPDeviceID = [string]$disk.PNPDeviceID } "
        "| ConvertTo-Json -Compress"
    )
    try:
        rows = _run_powershell_json(command, timeout=15)
    except Exception as exc:
        return False, f"无法查询磁盘设备实例：{exc}"
    if not rows or not rows[0].get("PNPDeviceID"):
        return False, "Windows 没有返回该磁盘的 PnP 设备实例 ID。"

    disk_instance_id = str(rows[0]["PNPDeviceID"]).strip()
    try:
        cfgmgr = ctypes.WinDLL("cfgmgr32", use_last_error=True)
        devinst = wintypes.ULONG()
        locate = cfgmgr.CM_Locate_DevNodeW
        locate.argtypes = [
            ctypes.POINTER(wintypes.ULONG),
            wintypes.LPWSTR,
            wintypes.ULONG,
        ]
        locate.restype = wintypes.ULONG
        result = int(locate(ctypes.byref(devinst), disk_instance_id, 0))
        if result != 0:
            return False, f"Windows 无法定位设备节点（错误码 0x{result:08X}）。"

        # For USBSTOR\Disk instances, request removal of the immediate
        # parent devnode (the USB device), not the storage-function child.
        # Do not filter by CM_DEVCAP_REMOVABLE: USB drivers do not expose
        # that capability consistently on every removable-storage topology.
        eject_node = _get_immediate_parent_devnode(cfgmgr, int(devinst.value))
        if eject_node is None:
            return False, (
                "Windows 无法取得该磁盘的直接父设备节点，未执行弹出。"
                f" 磁盘实例：{disk_instance_id}"
            )
        eject_devinst, eject_instance_id = eject_node

        request = cfgmgr.CM_Request_Device_EjectW
        request.argtypes = [
            wintypes.ULONG,
            ctypes.POINTER(ctypes.c_int),
            wintypes.LPWSTR,
            wintypes.ULONG,
            wintypes.ULONG,
        ]
        request.restype = wintypes.ULONG
        veto_type = ctypes.c_int(0)
        veto_name = ctypes.create_unicode_buffer(260)
        result = int(
            request(
                wintypes.ULONG(eject_devinst),
                ctypes.byref(veto_type),
                veto_name,
                len(veto_name),
                0,
            )
        )
        if result == 0:
            return True, (
                "Windows 已接受安全弹出请求，可以移除该设备。"
                + (f" 设备节点：{eject_instance_id}" if eject_instance_id else "")
            )
        if result == 0x00000017:
            detail = _describe_pnp_veto(veto_type.value, veto_name.value)
            target = f"；请求的直接父设备节点：{eject_instance_id}" if eject_instance_id else ""
            return False, f"Windows 拒绝安全弹出：{detail}{target}"
        detail = _describe_pnp_veto(veto_type.value, veto_name.value)
        suffix = f"；PnP 信息：{detail}" if veto_name.value else ""
        return False, f"Windows 安全弹出失败（错误码 0x{result:08X}）{suffix}"
    except (AttributeError, OSError, TypeError, ValueError) as exc:
        return False, f"调用 Windows 设备管理接口失败：{exc}"

def _normal(value: Any) -> str:
    return "".join(ch for ch in str(value or "").upper() if ch.isalnum())


def _same_model_capacity(disk: dict[str, Any], model: str, capacity_bytes: int) -> bool:
    disk_model = _normal(disk.get("FriendlyName"))
    wanted_model = _normal(model)
    disk_size = _as_int(disk.get("Size"))
    return bool(
        wanted_model and disk_model == wanted_model and capacity_bytes > 0
        and abs(disk_size - int(capacity_bytes)) <= max(64 * 1024 * 1024, int(capacity_bytes) // 100)
    )


GPT_TYPE_NAMES = {
    "C12A7328F81F11D2BA4B00A0C93EC93B": "EFI 系统分区",
    "E3C9E3160B5C4DB8817DF92DF00215AE": "Microsoft 保留分区（MSR）",
    "EBD0A0A2B9E5443387C068B6B72699C7": "Microsoft 基本数据分区",
    "DE94BBA406D14D40A16ABFD50179D6AC": "Windows 恢复分区",
    "21686148-6449-6E6F-744E-656564454649": "BIOS 启动分区",
    "0FC63DAF848347728E793D69D8477DE4": "Linux 文件系统分区",
    "0657FD6DA4AB43C484E50933C84B4F4F": "Linux Swap 分区",
    "E6D6D379F50744C2A23C238F2A3DF928": "Linux LVM 分区",
    "A19D880F05FC4D3BA006743F0F84911E": "Linux RAID 分区",
    "7C3457EF000011AAAA1100306543ECAC": "Apple APFS 容器分区",
    "48465300000011AAAA1100306543ECAC": "Apple HFS/HFS+ 分区",
    "53746F72616711AAAA1100306543ECAC": "Apple CoreStorage 加密逻辑卷",
    "426F6F74000011AAAA1100306543ECAC": "Apple 启动分区",
    "516E7CB46ECF11D68FF800022D09712B": "FreeBSD 数据分区",
    "516E7CB56ECF11D68FF800022D09712B": "FreeBSD Swap 分区",
    "9E1A2D38C6124316AA268B49521E5A8B": "ChromeOS 内核分区",
}


MBR_TYPE_NAMES = {
    0x01: "FAT12",
    0x04: "FAT16（小于 32MB）",
    0x06: "FAT16",
    0x07: "NTFS / exFAT / HPFS 类型",
    0x0B: "FAT32",
    0x0C: "FAT32 LBA",
    0x0E: "FAT16 LBA",
    0x11: "隐藏 FAT12",
    0x14: "隐藏 FAT16",
    0x16: "隐藏 FAT16",
    0x17: "隐藏 NTFS / HPFS",
    0x1B: "隐藏 FAT32",
    0x1C: "隐藏 FAT32 LBA",
    0x27: "Windows 恢复 / 隐藏分区",
    0x42: "Windows 动态磁盘",
    0x82: "Linux Swap / Solaris",
    0x83: "Linux 文件系统",
    0x85: "Linux 扩展分区",
    0x8E: "Linux LVM",
    0xA5: "FreeBSD",
    0xA6: "OpenBSD",
    0xA8: "Apple UFS",
    0xA9: "NetBSD",
    0xAB: "Apple 启动分区",
    0xAF: "Apple HFS/HFS+",
    0xBF: "Solaris x86 启动分区",
    0xEE: "GPT 保护分区",
    0xEF: "EFI 系统分区",
    0xFD: "Linux RAID",
}


def _guid_name(raw_guid: bytes) -> tuple[str, str]:
    try:
        guid = str(uuid.UUID(bytes_le=raw_guid)).upper()
    except (ValueError, AttributeError):
        return "", "未知 GPT 分区类型"
    compact = guid.replace("-", "")
    return guid, GPT_TYPE_NAMES.get(compact, GPT_TYPE_NAMES.get(guid, f"未知 GPT 类型 {guid}"))


def _parse_gpt(
    raw_disk,
    sector_size: int,
    disk_size_bytes: int | None = None,
) -> tuple[list[dict[str, Any]], str] | None:
    """Compatibility wrapper for the strict primary/backup GPT parser."""
    from .partition.tables.gpt import parse_gpt

    if disk_size_bytes is None:
        disk_size_bytes = getattr(raw_disk, "size_bytes", None)
        if disk_size_bytes is None and hasattr(raw_disk, "data"):
            disk_size_bytes = len(raw_disk.data)
    if not disk_size_bytes:
        return None
    parsed = parse_gpt(raw_disk, sector_size, int(disk_size_bytes), _guid_name)
    if parsed is None:
        return None
    return parsed["partitions"], parsed["style"]


def _mbr_partition(index: int, part_type: int, start_lba: int, sectors: int, sector_size: int, boot: int = 0) -> dict[str, Any]:
    return {
        "PartitionNumber": index,
        "Offset": start_lba * sector_size,
        "Size": sectors * sector_size,
        "PartitionTypeGuid": "",
        "PartitionTypeName": MBR_TYPE_NAMES.get(part_type, f"未知 MBR 类型 0x{part_type:02X}"),
        "MbrType": f"0x{part_type:02X}",
        "DriveLetter": "",
        "Type": "MBR",
        "IsHidden": part_type in {0x11, 0x14, 0x16, 0x17, 0x1B, 0x1C},
        "IsSystem": False,
        "IsBoot": boot == 0x80,
        "NoDefaultDriveLetter": False,
        "IsReadOnly": False,
        "IsOffline": False,
        "_geometry_source": "MBR 原始分区表",
    }


def _parse_mbr(
    raw_disk,
    sector_size: int,
    first_sector: bytes,
) -> tuple[list[dict[str, Any]], str] | None:
    """Compatibility wrapper around the strict MBR/EBR parser."""
    from .partition.tables.mbr import parse_mbr

    disk_size_bytes = getattr(raw_disk, "size_bytes", None)
    if disk_size_bytes is None and hasattr(raw_disk, "data"):
        disk_size_bytes = len(raw_disk.data)
    if not disk_size_bytes:
        return None
    parsed = parse_mbr(raw_disk, sector_size, int(disk_size_bytes), MBR_TYPE_NAMES)
    if parsed is None:
        return None
    return parsed["partitions"], parsed["style"]


def _parse_apm(
    raw_disk,
    first_sector: bytes,
    disk_size_bytes: int | None = None,
) -> tuple[list[dict[str, Any]], str] | None:
    """Compatibility wrapper around the strict APM parser."""
    from .partition.tables.apm import parse_apm

    if disk_size_bytes is None:
        disk_size_bytes = getattr(raw_disk, "size_bytes", None)
        if disk_size_bytes is None and hasattr(raw_disk, "data"):
            disk_size_bytes = len(raw_disk.data)
    if not disk_size_bytes:
        return None
    parsed = parse_apm(raw_disk, int(disk_size_bytes))
    if parsed is None:
        return None
    return parsed["partitions"], parsed["style"]


def _detect_partition_table(
    raw_disk, disk_row: dict[str, Any]
) -> tuple[str, list[dict[str, Any]], str, dict[str, Any]]:
    sector_size = _as_int(disk_row.get("LogicalSectorSize"), 512)
    if not (512 <= sector_size <= 65536):
        sector_size = 512
    disk_size_bytes = _as_int(disk_row.get("Size"))
    first = raw_disk.read(0, max(4096, sector_size))
    if not first:
        return (
            str(disk_row.get("PartitionStyle") or "未知"),
            [],
            raw_disk.error or "无法读取原始磁盘扇区",
            {"geometry_verified": False, "warnings": ["raw disk read failed"]},
        )

    from .partition.tables.gpt import parse_gpt

    gpt = parse_gpt(raw_disk, sector_size, disk_size_bytes, _guid_name)
    if gpt is not None:
        return (
            gpt["style"],
            gpt["partitions"],
            "GPT 主/备份表、Header CRC32 和分区项数组 CRC32",
            gpt["metadata"],
        )

    from .partition.tables.apm import parse_apm

    apm = parse_apm(raw_disk, disk_size_bytes)
    if apm is not None:
        return (
            apm["style"],
            apm["partitions"],
            "APM Driver Descriptor Record 与分区映射表",
            apm["metadata"],
        )

    from .partition.tables.bsd import parse_bsd_disklabel

    bsd = parse_bsd_disklabel(
        raw_disk,
        disk_size_bytes,
        sector_size,
    )
    if bsd is not None:
        return (
            bsd["style"],
            bsd["partitions"],
            "BSD Disklabel 双重魔数、XOR 校验与分区项边界",
            bsd["metadata"],
        )

    from .partition.tables.solaris_vtoc import parse_solaris_vtoc

    solaris = parse_solaris_vtoc(raw_disk, disk_size_bytes, sector_size)
    if solaris is not None:
        return (
            solaris["style"],
            solaris["partitions"],
            "Solaris VTOC8/VTOC16 标签魔数、整标签 XOR 校验与分区边界",
            solaris["metadata"],
        )

    from .partition.tables.mbr import parse_mbr

    mbr = parse_mbr(raw_disk, sector_size, disk_size_bytes, MBR_TYPE_NAMES)
    if mbr is not None:
        from .partition.tables.bsd import parse_bsd_disklabel
        from .partition.tables.solaris_vtoc import parse_solaris_vtoc

        nested_tables: list[dict[str, Any]] = []
        nested_children: list[dict[str, Any]] = []
        nested_warnings: list[str] = []

        for parent in list(mbr["partitions"]):
            try:
                mbr_type = int(str(parent.get("MbrType") or ""), 16)
            except ValueError:
                continue
            parent_start = _as_int(parent.get("Offset"), -1)
            parent_size = _as_int(parent.get("Size"))
            parent_number = _as_int(parent.get("PartitionNumber"))
            if parent_start < 0 or parent_size <= 0:
                continue

            parsed_nested = None
            if mbr_type in {0xA5, 0xA6, 0xA9}:
                # The BSD disklabel normally resides in block 1 of the MBR
                # slice. A few older labels may be offset within block 0.
                candidate_offsets = [
                    parent_start + sector_size,
                    parent_start + 64,
                    parent_start + 128,
                    parent_start + 0x1C0,
                    parent_start + sector_size + 64,
                ]
                parsed_nested = parse_bsd_disklabel(
                    raw_disk,
                    disk_size_bytes,
                    sector_size,
                    label_offsets=candidate_offsets,
                    parent_start_bytes=parent_start,
                    parent_size_bytes=parent_size,
                    offset_mode="freebsd_auto" if mbr_type == 0xA5 else "absolute",
                    parent_partition_number=parent_number,
                )
            elif mbr_type in {0x82, 0xBF}:
                # MBR type 0x82 is shared by Solaris/x86 and Linux swap.
                # Only a bounded VTOC magic + checksum candidate enables
                # nested parsing; the MBR type alone is not sufficient.
                parsed_nested = parse_solaris_vtoc(
                    raw_disk,
                    disk_size_bytes,
                    sector_size,
                    parent_start_bytes=parent_start,
                    parent_size_bytes=parent_size,
                    parent_partition_number=parent_number,
                )

            if parsed_nested is None:
                continue

            nested_metadata = parsed_nested["metadata"]
            nested_variant = (
                nested_metadata.get("variant")
                or ("BSD Disklabel" if mbr_type in {0xA5, 0xA6, 0xA9} else "Solaris VTOC")
            )
            verified_nested = nested_metadata.get("geometry_verified") is True

            # Nested disklabels occupy real sectors inside their parent MBR
            # slice; propagate those extents to the top-level layout so later
            # free-space planning cannot treat label/boot sectors as free.
            top_metadata_extents = mbr["metadata"].setdefault("metadata_extents", [])
            for extent in nested_metadata.get("metadata_extents") or []:
                candidate_extent = {
                    "start_bytes": _as_int(extent.get("start_bytes")),
                    "size_bytes": _as_int(extent.get("size_bytes")),
                }
                if candidate_extent not in top_metadata_extents:
                    top_metadata_extents.append(candidate_extent)
            top_metadata_extents.sort(key=lambda item: item["start_bytes"])
            nested_parts = parsed_nested.get("partitions") or []
            parent["NestedPartitionTable"] = parsed_nested["style"]
            parent["IsContainer"] = bool(nested_parts)
            if nested_parts:
                parent["PartitionTypeName"] = (
                    f"{parent.get('PartitionTypeName') or 'MBR 分区'}（{nested_variant} 容器）"
                )
            table_record = {
                "parent_partition_number": parent_number,
                "parent_start_bytes": parent_start,
                "parent_size_bytes": parent_size,
                "style": parsed_nested["style"],
                "geometry_verified": verified_nested,
                "partition_count": len(nested_parts),
                "warnings": list(nested_metadata.get("warnings") or []),
                "metadata": nested_metadata,
            }
            nested_tables.append(table_record)

            for child in nested_parts:
                child["PartitionTableStyle"] = f"{parsed_nested['style']}（嵌套）"
                child["IsNestedPartition"] = True
                child["ParentPartitionNumber"] = parent_number
                child["ParentPartitionType"] = parent.get("MbrType")
                if not verified_nested:
                    child["IsUnverifiedCandidate"] = True
                nested_children.append(child)

            if not verified_nested:
                for warning in nested_metadata.get("warnings") or ["nested partition metadata is unverified"]:
                    nested_warnings.append(
                        f"MBR 分区 {parent_number} 内嵌 {nested_variant}：{warning}"
                    )

        if nested_children:
            mbr["partitions"].extend(nested_children)
            mbr["partitions"].sort(
                key=lambda item: (
                    _as_int(item.get("Offset")),
                    1 if item.get("IsNestedPartition") else 0,
                    _as_int(item.get("PartitionNumber")),
                )
            )

        if nested_tables:
            mbr["metadata"]["nested_partition_tables"] = nested_tables
            mbr["metadata"]["nested_partition_count"] = sum(
                item["partition_count"] for item in nested_tables
            )
        if nested_warnings:
            mbr["metadata"]["geometry_verified"] = False
            mbr["metadata"]["warnings"].extend(nested_warnings)
            mbr["style"] = "MBR（结构异常）"

        return (
            mbr["style"],
            mbr["partitions"],
            "MBR 主分区表、EBR 逻辑分区链及可识别的内嵌 BSD/Solaris 分区表",
            mbr["metadata"],
        )

    windows_style = str(disk_row.get("PartitionStyle") or "RAW")
    if windows_style.upper() == "RAW":
        return (
            "RAW / 未识别",
            [],
            "Windows 与原始扇区均未识别常见分区表",
            {"geometry_verified": False, "warnings": []},
        )
    return (
        windows_style,
        [],
        "Windows Storage API",
        {"geometry_verified": False, "warnings": ["native parser unavailable"]},
    )


def _detect_filesystem(data: bytes, partition_type_name: str = "") -> tuple[str, str] | None:
    if not data:
        return None
    if len(data) >= 11 and data[3:9] == b"FVE-FS":
        return "BitLocker 加密卷", "分区引导扇区签名"
    if len(data) >= 11 and data[3:11] == b"NTFS    ":
        return "NTFS", "分区引导扇区签名"
    if len(data) >= 11 and data[3:11] == b"EXFAT   ":
        return "exFAT", "分区引导扇区签名"
    if len(data) >= 90 and data[82:90] == b"FAT32   ":
        return "FAT32", "FAT 引导扇区签名"
    if len(data) >= 62 and data[54:62] == b"FAT16   ":
        return "FAT16", "FAT 引导扇区签名"
    if len(data) >= 62 and data[54:62] == b"FAT12   ":
        return "FAT12", "FAT 引导扇区签名"
    if len(data) >= 7 and data[3:7] == b"ReFS":
        return "ReFS（签名候选）", "分区引导扇区签名"
    if data[:6] == b"LUKS\xBA\xBE":
        return "LUKS 加密容器", "LUKS 魔数"
    if len(data) >= 1024 + 58 and struct.unpack_from("<H", data, 1024 + 56)[0] == 0xEF53:
        rev = struct.unpack_from("<I", data, 1024 + 76)[0]
        compat = struct.unpack_from("<I", data, 1024 + 92)[0]
        incompat = struct.unpack_from("<I", data, 1024 + 96)[0]
        if rev == 0:
            fs = "ext2"
        elif incompat & 0x40:
            fs = "ext4"
        elif compat & 0x04:
            fs = "ext3"
        else:
            fs = "ext 系列（版本待确认）"
        return fs, "ext 超级块魔数"
    if data[:4] == b"XFSB":
        return "XFS", "XFS 超级块魔数"
    if len(data) > 0x10048 and data[0x10040:0x10048] == b"_BHRfS_M":
        return "Btrfs", "Btrfs 超级块魔数"
    if len(data) >= 36 and data[32:36] == b"NXSB":
        return "Apple APFS", "APFS 容器超级块魔数"
    if len(data) >= 1026 and data[1024:1026] == b"H+":
        return "Apple HFS+", "HFS+ 卷头签名"
    if len(data) >= 1026 and data[1024:1026] == b"HX":
        return "Apple HFSX", "HFSX 卷头签名"
    if len(data) >= 16 * 2048 + 6 and data[16 * 2048 + 1:16 * 2048 + 6] == b"CD001":
        return "ISO 9660", "光盘卷描述符签名"
    if len(data) >= 32768 + 6 and data[32768 + 1:32768 + 6] in {b"BEA01", b"NSR02", b"NSR03"}:
        return "UDF", "UDF 卷识别序列"
    if len(data) >= 520 and data[512:520] == b"LABELONE":
        return "Linux LVM PV", "LVM2 标签签名"
    for page_size in (4096, 8192, 16384, 32768, 65536):
        signature_at = page_size - 10
        if len(data) >= signature_at + 10 and data[signature_at:signature_at + 10] in {b"SWAPSPACE2", b"SWAP-SPACE"}:
            return "Linux Swap", "Swap 分区尾部签名"
    type_text = partition_type_name.casefold()
    if "swap" in type_text:
        return "Linux Swap（按分区类型推断）", "GPT/MBR 分区类型"
    if "lvm" in type_text:
        return "Linux LVM（按分区类型推断）", "GPT/MBR 分区类型"
    if "raid" in type_text:
        return "RAID 成员分区（按分区类型推断）", "GPT/MBR 分区类型"
    return None


class _RawDisk:
    """Minimal read-only handle to a physical disk; reads only requested metadata ranges."""
    def __init__(self, disk_number: int):
        self.handle = None
        self.error = ""
        self.kernel32 = None
        if os.name != "nt":
            self.error = "原始磁盘扇区读取仅在 Windows 上实现"
            return
        try:
            self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            self.kernel32.CreateFileW.argtypes = [
                wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE
            ]
            self.kernel32.CreateFileW.restype = ctypes.c_void_p
            self.kernel32.SetFilePointerEx.argtypes = [
                ctypes.c_void_p, ctypes.c_longlong,
                ctypes.POINTER(ctypes.c_longlong), wintypes.DWORD
            ]
            self.kernel32.SetFilePointerEx.restype = wintypes.BOOL
            self.kernel32.ReadFile.argtypes = [
                ctypes.c_void_p, wintypes.LPVOID, wintypes.DWORD,
                ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID
            ]
            self.kernel32.ReadFile.restype = wintypes.BOOL
            self.kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            self.kernel32.CloseHandle.restype = wintypes.BOOL

            path = f"\\\\.\\PhysicalDrive{disk_number}"
            handle = self.kernel32.CreateFileW(
                path, 0x80000000, 0x00000001 | 0x00000002,
                None, 3, 0x00000080, None
            )
            invalid = ctypes.c_void_p(-1).value
            if handle == invalid:
                code = ctypes.get_last_error()
                self.error = f"无法只读打开物理磁盘（Windows 错误 {code}；可能需要管理员权限）"
            else:
                self.handle = handle
        except Exception as exc:
            self.error = f"原始磁盘读取初始化失败：{exc}"

    def read(self, offset: int, length: int) -> bytes:
        if self.handle is None or length <= 0:
            return b""
        length = min(int(length), 8 * 1024 * 1024)
        new_position = ctypes.c_longlong()
        if not self.kernel32.SetFilePointerEx(
            self.handle, ctypes.c_longlong(max(0, int(offset))),
            ctypes.byref(new_position), 0
        ):
            self.error = f"定位磁盘扇区失败（Windows 错误 {ctypes.get_last_error()}）"
            return b""
        buffer = ctypes.create_string_buffer(length)
        received = wintypes.DWORD(0)
        if not self.kernel32.ReadFile(
            self.handle, buffer, length, ctypes.byref(received), None
        ):
            self.error = f"只读扇区读取失败（Windows 错误 {ctypes.get_last_error()}）"
            return b""
        return buffer.raw[:received.value]

    def close(self):
        if self.handle is not None and self.kernel32 is not None:
            self.kernel32.CloseHandle(self.handle)
            self.handle = None


def _merge_windows_partition(raw_part: dict[str, Any], windows_parts: list[dict[str, Any]]) -> dict[str, Any]:
    offset = _as_int(raw_part.get("Offset"), -1)
    size = _as_int(raw_part.get("Size"))
    match = None
    for candidate in windows_parts:
        candidate_offset = _as_int(candidate.get("Offset"), -2)
        if candidate_offset == offset and abs(_as_int(candidate.get("Size")) - size) <= 1024 * 1024:
            match = candidate
            break
    merged = dict(raw_part)
    if match:
        boolean_keys = {
            "IsHidden", "IsSystem", "IsBoot", "NoDefaultDriveLetter",
            "IsReadOnly", "IsOffline",
        }
        for key, value in match.items():
            if key in boolean_keys:
                merged[key] = bool(merged.get(key) or value)
            elif value not in (None, ""):
                merged[key] = value
        merged["Offset"] = offset
        merged["Size"] = size
        windows_parts.remove(match)
    return merged



def _reconcile_partition_sources(
    raw_parts: list[dict[str, Any]],
    windows_parts: list[dict[str, Any]],
    table_metadata: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Merge Windows volume metadata without silently trusting unmatched geometry."""
    metadata = dict(table_metadata)
    metadata["warnings"] = list(table_metadata.get("warnings", []))
    if not raw_parts:
        parts = [dict(item) for item in windows_parts]
        unmatched = parts
    else:
        remaining_windows = [dict(item) for item in windows_parts]
        parts = [
            _merge_windows_partition(part, remaining_windows)
            for part in raw_parts
        ]
        unmatched = remaining_windows
        parts.extend(remaining_windows)

    if unmatched:
        metadata["geometry_verified"] = False
        metadata["warnings"].append(
            "Windows Storage API returned partition entries that could not be matched "
            "to the raw partition-table parse; safe geometry verification is disabled"
        )
    return parts, metadata


def get_disk_layout(
    serial: str,
    model: str = "",
    capacity_bytes: int = 0,
    disk_number: int | None = None,
) -> dict[str, Any]:
    """Identify partition tables and file-system signatures without writing to disk."""
    try:
        disks = list_windows_disks()
    except Exception as exc:
        return {"error": f"读取 Windows 物理磁盘失败：{exc}", "partitions": []}

    if disk_number is not None:
        matches = [disk for disk in disks if _as_int(disk.get("Number"), -1) == int(disk_number)]
    else:
        matches = [disk for disk in disks if _same_model_capacity(disk, model, capacity_bytes)]
    if len(matches) != 1:
        reason = (
            "没有找到指定的 Windows 物理磁盘"
            if not matches else "多块 Windows 物理磁盘匹配，无法安全确定目标"
        )
        return {"error": reason + "；为防止显示错盘，未展示分区。", "partitions": []}

    selected = matches[0]
    number = _as_int(selected.get("Number"), -1)
    if number < 0:
        return {"error": "Windows 未提供有效的物理磁盘编号。", "partitions": []}

    try:
        windows_rows = _run_powershell_json(
            "Get-Partition | Select-Object DiskNumber,PartitionNumber,DriveLetter,AccessPaths,"
            "Type,Size,Offset,GptType,MbrType,IsHidden,IsSystem,IsBoot,NoDefaultDriveLetter,"
            "IsReadOnly,IsOffline | ConvertTo-Json -Depth 4 -Compress"
        )
        windows_parts = [row for row in windows_rows if _as_int(row.get("DiskNumber"), -1) == number]
    except Exception as exc:
        windows_parts = []
        partition_error = str(exc)
    else:
        partition_error = ""

    try:
        volumes = _run_powershell_json(
            "Get-Volume | Select-Object DriveLetter,Path,UniqueId,FileSystemLabel,FileSystem,"
            "Size,SizeRemaining,HealthStatus | ConvertTo-Json -Depth 3 -Compress"
        )
    except Exception as exc:
        volumes = []
        volume_error = str(exc)
    else:
        volume_error = ""

    volumes_by_key = {}
    for volume in volumes:
        for key in (volume.get("DriveLetter"), volume.get("Path"), volume.get("UniqueId")):
            normalized = _normal(key)
            if normalized:
                volumes_by_key[normalized] = volume

    raw_disk = _RawDisk(number)
    try:
        table_style, raw_parts, table_source, table_metadata = _detect_partition_table(raw_disk, selected)
        parts, table_metadata = _reconcile_partition_sources(
            raw_parts, windows_parts, table_metadata
        )

        disk_size = _as_int(selected.get("Size"))
        for part in parts:
            drive = str(part.get("DriveLetter") or "").strip().upper()
            access_paths = part.get("AccessPaths") or []
            if isinstance(access_paths, str):
                access_paths = [access_paths]
            volume = {}
            for key in [drive] + list(access_paths):
                normalized = _normal(key)
                if normalized and normalized in volumes_by_key:
                    volume = volumes_by_key[normalized]
                    break

            volume_size = volume.get("Size")
            remaining = volume.get("SizeRemaining")
            used = None
            if isinstance(volume_size, (int, float)) and isinstance(remaining, (int, float)):
                used = max(int(volume_size) - int(remaining), 0)

            partition_type_name = str(
                part.get("PartitionTypeName")
                or _partition_type_from_windows(part)
                or ""
            )
            offset = _as_int(part.get("Offset"))
            size = _as_int(part.get("Size"))
            detected = None
            if size > 0:
                probe = raw_disk.read(offset, min(size, 131072))
                detected = _detect_filesystem(probe, partition_type_name)

            windows_fs = str(volume.get("FileSystem") or "").strip()
            fs_name = windows_fs or (detected[0] if detected else "未识别 / 未挂载")
            fs_source = "Windows Get-Volume" if windows_fs else (detected[1] if detected else "未检测到已知签名")
            if not windows_fs and not detected and partition_type_name:
                inferred = _filesystem_from_partition_type(partition_type_name)
                if inferred:
                    fs_name = inferred
                    fs_source = "GPT/MBR 分区类型推断"

            part.update({
                "DiskNumber": number,
                "DriveLetter": drive,
                "AccessPaths": access_paths,
                "Offset": offset,
                "Size": size,
                "FileSystem": windows_fs,
                "DetectedFileSystem": fs_name,
                "FileSystemSource": fs_source,
                "FileSystemLabel": str(volume.get("FileSystemLabel") or part.get("PartitionName") or ""),
                "SizeRemaining": int(remaining) if isinstance(remaining, (int, float)) else None,
                "SizeUsed": used,
                "VolumeSize": int(volume_size) if isinstance(volume_size, (int, float)) else None,
                "HealthStatus": str(volume.get("HealthStatus") or ""),
                "PartitionTableStyle": table_style,
                "PartitionTypeName": partition_type_name or "未知分区类型",
                "IsHidden": bool(part.get("IsHidden")),
                "NoDefaultDriveLetter": bool(part.get("NoDefaultDriveLetter")),
                "IsReadOnly": bool(part.get("IsReadOnly")),
                "IsOffline": bool(part.get("IsOffline")) or bool(selected.get("IsOffline")),
            })

        parts.sort(key=lambda item: (_as_int(item.get("Offset")), _as_int(item.get("PartitionNumber"))))
        return {
            "disk_number": number,
            "friendly_name": selected.get("FriendlyName"),
            "serial_number": selected.get("SerialNumber"),
            "match_method": "Windows 物理磁盘编号" if disk_number is not None else "型号和容量（唯一匹配）",
            "partition_style": str(selected.get("PartitionStyle") or ""),
            "partition_table_style": table_style,
            "partition_table_source": table_source,
            "partition_table_metadata": table_metadata,
            "geometry_verified": bool(table_metadata.get("geometry_verified")),
            "usable_start_bytes": table_metadata.get("usable_start_bytes"),
            "usable_end_bytes": table_metadata.get("usable_end_bytes"),
            "metadata_extents": table_metadata.get("metadata_extents", []),
            "partition_warnings": table_metadata.get("warnings", []),
            "disk_size": disk_size,
            "logical_sector_size": _as_int(selected.get("LogicalSectorSize"), 512),
            "physical_sector_size": _as_int(selected.get("PhysicalSectorSize"), 512),
            "bus_type": str(selected.get("BusType") or ""),
            "operational_status": str(selected.get("OperationalStatus") or ""),
            "is_offline": bool(selected.get("IsOffline")),
            "is_read_only": bool(selected.get("IsReadOnly")),
            "partitions": parts,
            "partition_warning": partition_error,
            "volume_warning": volume_error,
            "raw_read_warning": raw_disk.error,
            "raw_read_available": raw_disk.handle is not None,
        }
    finally:
        raw_disk.close()


def _partition_type_from_windows(part: dict[str, Any]) -> str:
    gpt = _normal(part.get("GptType"))
    if gpt:
        return GPT_TYPE_NAMES.get(gpt, f"未知 GPT 类型 {part.get('GptType')}")
    mbr = str(part.get("MbrType") or "").strip().lower()
    try:
        code = int(mbr, 0) if mbr else 0
    except ValueError:
        try:
            code = int(mbr, 16)
        except ValueError:
            code = 0
    if code:
        return MBR_TYPE_NAMES.get(code, f"未知 MBR 类型 0x{code:02X}")
    type_name = str(part.get("Type") or "").strip()
    return type_name or "未知分区类型"


def _filesystem_from_partition_type(type_name: str) -> str:
    lowered = type_name.casefold()
    if "swap" in lowered:
        return "Linux Swap（类型推断，未验证卷内容）"
    if "lvm" in lowered:
        return "Linux LVM（类型推断，未验证卷内容）"
    if "raid" in lowered:
        return "RAID 成员分区（类型推断，未验证卷内容）"
    return ""
