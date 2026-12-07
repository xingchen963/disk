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

    if warnings:
        shown = warnings[:5]
        warning_text = "；".join(shown)
        if len(warnings) > len(shown):
            warning_text += f"；另有 {len(warnings) - len(shown)} 项警告"
        state += f"；警告：{warning_text}"
    elif verified is False:
        state += "；解析器未提供具体警告，请检查原始扇区读取状态和分区表类型支持情况"
    return state
