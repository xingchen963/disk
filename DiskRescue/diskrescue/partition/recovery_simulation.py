"""Sparse in-memory GPT restore simulation.

This module reconstructs partition-table metadata from a portable backup into a
sparse virtual disk, then runs the production GPT parser against that virtual
disk. It never opens or writes a physical device and never allocates the full
capacity of the represented disk.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .models import PartitionLayout, PartitionTableType
from .tables.gpt import parse_gpt
from .transaction import (
    PartitionTableBackup,
    TransactionSafetyError,
    verify_backup_matches_layout,
)


class GPTRecoverySimulationError(TransactionSafetyError):
    """The backup cannot safely be used for an in-memory GPT restore simulation."""


class _SparseMemoryDisk:
    """A zero-filled virtual disk backed only by the restored metadata ranges."""

    def __init__(self, size_bytes: int) -> None:
        if int(size_bytes) <= 0:
            raise ValueError("virtual disk size must be positive")
        self.size_bytes = int(size_bytes)
        self._segments: list[tuple[int, bytes]] = []
        self.physical_disk_write_attempted = False

    def restore_metadata_extent(self, start_bytes: int, data: bytes) -> None:
        """Copy one backup extent into sparse memory, never to an OS device."""
        start = int(start_bytes)
        payload = bytes(data)
        end = start + len(payload)
        if start < 0 or not payload or end > self.size_bytes:
            raise GPTRecoverySimulationError("virtual restore extent is outside disk bounds")
        for existing_start, existing_data in self._segments:
            existing_end = existing_start + len(existing_data)
            if start < existing_end and existing_start < end:
                raise GPTRecoverySimulationError("virtual restore extents overlap")
        self._segments.append((start, payload))
        self._segments.sort(key=lambda item: item[0])

    def read(self, offset: int, length: int) -> bytes:
        start = int(offset)
        count = int(length)
        if start < 0 or count < 0 or start + count > self.size_bytes:
            return b""
        output = bytearray(count)
        end = start + count
        for segment_start, payload in self._segments:
            segment_end = segment_start + len(payload)
            overlap_start = max(start, segment_start)
            overlap_end = min(end, segment_end)
            if overlap_start >= overlap_end:
                continue
            output_start = overlap_start - start
            payload_start = overlap_start - segment_start
            overlap_size = overlap_end - overlap_start
            output[output_start:output_start + overlap_size] = (
                payload[payload_start:payload_start + overlap_size]
            )
        return bytes(output)


@dataclass(frozen=True)
class GPTRecoverySimulationResult:
    """Verification report for one in-memory-only GPT metadata reconstruction."""

    passed: bool
    blockers: tuple[str, ...]
    warnings: tuple[str, ...]
    checks: dict[str, bool]
    disk_size_bytes: int
    restored_extent_count: int
    restored_metadata_bytes: int
    restored_partitions: tuple[dict[str, Any], ...]
    parser_style: str
    physical_disk_write_attempted: bool = False
    backend: str = "sparse in-memory virtual disk"

    @property
    def result(self) -> str:
        return "PASS" if self.passed else "BLOCKED"


def _guid_token(value: Any) -> str:
    return str(value or "").strip().strip("{}").casefold()


def simulate_gpt_backup_restore(
    backup: PartitionTableBackup,
    source_layout: PartitionLayout,
) -> GPTRecoverySimulationResult:
    """Rebuild a GPT from backup bytes and verify it using the production parser.

    Preconditions are checked against the supplied source layout. Metadata is
    applied only to a private sparse-memory disk. The production parse_gpt
    parser then independently verifies both GPT headers, both entry-array
    CRCs, protective MBR, primary/backup consistency, and recovered partition
    extents. A successful result is not a physical restore or write test.
    """
    if not isinstance(backup, PartitionTableBackup):
        raise GPTRecoverySimulationError("a parsed partition-table backup is required")
    if not isinstance(source_layout, PartitionLayout):
        raise GPTRecoverySimulationError("the original normalized disk layout is required")
    if backup.table_type != PartitionTableType.GPT.value:
        raise GPTRecoverySimulationError(
            f"GPT restore simulation does not support {backup.table_type!r} backups"
        )
    if not source_layout.geometry_verified:
        raise GPTRecoverySimulationError("the source GPT layout is not verified")
    layout_errors = source_layout.validate()
    if layout_errors:
        raise GPTRecoverySimulationError(
            "the source GPT layout is invalid: " + "; ".join(layout_errors)
        )
    backup_errors = verify_backup_matches_layout(backup, source_layout)
    if backup_errors:
        raise GPTRecoverySimulationError(
            "backup does not match the source disk layout: " + "; ".join(backup_errors)
        )

    virtual_disk = _SparseMemoryDisk(backup.disk_size_bytes)
    for extent in backup.extents:
        extent_errors = extent.verify()
        if extent_errors:
            raise GPTRecoverySimulationError(
                "backup extent failed verification: " + "; ".join(extent_errors)
            )
        virtual_disk.restore_metadata_extent(extent.start_bytes, extent.data)

    readback_ok = all(
        virtual_disk.read(extent.start_bytes, extent.size_bytes) == extent.data
        for extent in backup.extents
    )
    parser_result = parse_gpt(
        virtual_disk,
        backup.logical_sector_size,
        backup.disk_size_bytes,
    )
    if parser_result is None:
        return GPTRecoverySimulationResult(
            passed=False,
            blockers=("restored metadata does not contain a recognizable GPT",),
            warnings=(),
            checks={"virtual_metadata_readback": readback_ok, "gpt_detected": False},
            disk_size_bytes=backup.disk_size_bytes,
            restored_extent_count=len(backup.extents),
            restored_metadata_bytes=sum(item.size_bytes for item in backup.extents),
            restored_partitions=(),
            parser_style="unrecognized",
            physical_disk_write_attempted=virtual_disk.physical_disk_write_attempted,
        )

    metadata = parser_result.get("metadata") or {}
    checks = {
        "virtual_metadata_readback": readback_ok,
        "gpt_detected": True,
        "primary_header_crc32": bool(metadata.get("primary_header_crc_valid")),
        "primary_entry_array_crc32": bool(metadata.get("primary_entries_crc_valid")),
        "backup_header_crc32": bool(metadata.get("backup_header_crc_valid")),
        "backup_entry_array_crc32": bool(metadata.get("backup_entries_crc_valid")),
        "protective_mbr": bool(metadata.get("protective_mbr_valid")),
        "primary_backup_consistency": bool(metadata.get("copies_consistent")),
        "geometry_verified": bool(metadata.get("geometry_verified")),
    }

    parser_extents = sorted(
        (int(item["start_bytes"]), int(item["size_bytes"]))
        for item in metadata.get("metadata_extents", [])
    )
    backup_extents = sorted(
        (int(item.start_bytes), int(item.size_bytes))
        for item in backup.extents
    )
    checks["metadata_extent_map"] = parser_extents == backup_extents

    recovered = parser_result.get("partitions") or []
    expected = sorted(source_layout.partitions, key=lambda item: item.number)
    actual_by_number = {
        int(item.get("PartitionNumber") or 0): item
        for item in recovered
    }
    partition_map_matches = len(actual_by_number) == len(expected)
    if partition_map_matches:
        for partition in expected:
            actual = actual_by_number.get(partition.number)
            if actual is None:
                partition_map_matches = False
                break
            if (
                int(actual.get("Offset") or 0) != partition.start_bytes
                or int(actual.get("Size") or 0) != partition.size_bytes
                or _guid_token(actual.get("PartitionTypeGuid")) != _guid_token(partition.type_id)
                or _guid_token(actual.get("PartitionUniqueGuid")) != _guid_token(partition.unique_id)
            ):
                partition_map_matches = False
                break
    checks["partition_count_and_geometry"] = partition_map_matches

    blockers = [
        f"{name} check failed"
        for name, passed in checks.items()
        if not passed
    ]
    warnings = tuple(str(item) for item in metadata.get("warnings", []))
    restored_partitions = tuple({
        "number": int(item.get("PartitionNumber") or 0),
        "start_bytes": int(item.get("Offset") or 0),
        "size_bytes": int(item.get("Size") or 0),
        "type_guid": str(item.get("PartitionTypeGuid") or ""),
        "unique_guid": str(item.get("PartitionUniqueGuid") or ""),
        "name": str(item.get("PartitionName") or ""),
    } for item in recovered)

    return GPTRecoverySimulationResult(
        passed=not blockers,
        blockers=tuple(blockers),
        warnings=warnings,
        checks=checks,
        disk_size_bytes=backup.disk_size_bytes,
        restored_extent_count=len(backup.extents),
        restored_metadata_bytes=sum(item.size_bytes for item in backup.extents),
        restored_partitions=restored_partitions,
        parser_style=str(parser_result.get("style") or ""),
        physical_disk_write_attempted=virtual_disk.physical_disk_write_attempted,
    )
