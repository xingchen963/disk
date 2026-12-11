"""Shared presentation helpers for partition-table validation state."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def format_partition_validation(layout: Mapping[str, Any] | None) -> str:
    """Format the parser's geometry trust state and a bounded warning list."""
    data = layout or {}
    metadata = data.get("partition_table_metadata")
    if not isinstance(metadata, Mapping):
        metadata = {}

    verified = data.get("geometry_verified")
    if verified is None:
        verified = metadata.get("geometry_verified")

    if verified is True:
        state = "原始分区表几何校验：已验证"
    elif verified is False:
        state = "原始分区表几何校验：未验证（异常或解析不完整）"
    else:
        state = "原始分区表几何校验：未提供验证结果"

    raw_warnings = data.get("partition_warnings") or metadata.get("warnings") or []
    if isinstance(raw_warnings, str):
        raw_warnings = [raw_warnings]
    warnings: list[str] = []
    seen: set[str] = set()
    for item in raw_warnings:
        text = str(item).strip()
        if text and text not in seen:
            seen.add(text)
            warnings.append(text)

    details: list[str] = []
    for key, label in (
        ("primary_header_crc_valid", "GPT 主表 Header CRC"),
        ("primary_entries_crc_valid", "GPT 主表分区项 CRC"),
        ("backup_header_crc_valid", "GPT 备份表 Header CRC"),
        ("backup_entries_crc_valid", "GPT 备份表分区项 CRC"),
        ("copies_consistent", "GPT 主备一致性"),
        ("protective_mbr_valid", "保护 MBR"),
    ):
        if key in metadata:
            details.append(f"{label}：{'通过' if metadata[key] else '异常'}")

    if "checksum_valid" in metadata:
        variant = metadata.get("variant")
        if variant in {"VTOC8", "VTOC16"}:
            details.append(
                f"Solaris {variant} XOR 校验："
                f"{'通过' if metadata['checksum_valid'] else '异常'}"
            )
            details.append(f"Solaris {variant} 版本：{metadata.get('version', '未知')}")
            details.append(
                f"Solaris {variant} 分区项：{metadata.get('partition_count', 0)}"
            )
            details.append(
                f"Solaris {variant} 标签偏移："
                f"{metadata.get('label_offset_bytes', '未知')} 字节"
            )
            details.append(
                f"Solaris {variant} 扇区大小："
                f"{metadata.get('sector_size_bytes', '未知')} 字节"
            )
            if metadata.get("volume_name"):
                details.append(f"Solaris {variant} 卷名：{metadata['volume_name']}")
            if metadata.get("partition_addressing"):
                details.append(f"Solaris {variant} 地址方式：{metadata['partition_addressing']}")
        else:
            details.append(
                f"BSD Disklabel XOR 校验：{'通过' if metadata['checksum_valid'] else '异常'}"
            )
            details.append(f"BSD Disklabel 版本：{metadata.get('version', '未知')}")
            details.append(
                f"BSD Disklabel 分区项：{metadata.get('partition_count', 0)}"
            )
            details.append(
                f"BSD Disklabel 标签偏移：{metadata.get('label_offset_bytes', '未知')} 字节"
            )
            details.append(
                f"BSD Disklabel 标签扇区：{metadata.get('label_sector_size', '未知')} 字节"
            )
            if metadata.get("disk_name"):
                details.append(f"BSD Disklabel 类型名：{metadata['disk_name']}")

    nested_tables = metadata.get("nested_partition_tables") or []
    if nested_tables:
        details.append(f"内嵌分区表：{len(nested_tables)} 个")
        details.append(f"内嵌子分区：{metadata.get('nested_partition_count', 0)} 个")
        for nested in nested_tables[:4]:
            parent_number = nested.get("parent_partition_number", "?")
            nested_style = nested.get("style", "未知")
            nested_state = "已验证" if nested.get("geometry_verified") else "未验证"
            details.append(
                f"MBR 分区 {parent_number} 内嵌表：{nested_style}（{nested_state}，"
                f"{nested.get('partition_count', 0)} 个子分区）"
            )
            nested_metadata = nested.get("metadata") or {}
            if "checksum_valid" in nested_metadata:
                details.append(
                    f"  内嵌 XOR 校验：{'通过' if nested_metadata['checksum_valid'] else '异常'}"
                )
            for warning in (nested.get("warnings") or [])[:2]:
                details.append(f"  内嵌警告：{warning}")
    if "ebr_count" in metadata:
        details.append(f"EBR 记录：{metadata.get('ebr_count', 0)}")
        details.append(f"逻辑分区：{metadata.get('logical_partition_count', 0)}")
    containers = metadata.get("extended_partitions") or []
    for index, container in enumerate(containers, start=1):
        details.append(
            f"扩展分区容器 {index}：LBA {container.get('start_lba')}–"
            f"{container.get('end_lba_exclusive')}（结束位置不包含在范围内）"
        )
    if details:
        state += "；" + "；".join(details)

    if warnings:
        shown = warnings[:5]
        warning_text = "；".join(shown)
        if len(warnings) > len(shown):
            warning_text += f"；另有 {len(warnings) - len(shown)} 项警告"
        state += f"；警告：{warning_text}"
    elif verified is False:
        state += "；解析器未提供具体警告，请检查原始扇区读取状态和分区表类型支持情况"
    return state
