"""Read-only transaction preflight and partition-table metadata backups."""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
from dataclasses import dataclass
from typing import Any, Callable

from .models import OperationStatus, OperationType, PartitionLayout
from .operations import PlannedOperation

BACKUP_FORMAT_VERSION = 1
MAX_BACKUP_BYTES = 64 * 1024 * 1024
MAX_BACKUP_DOCUMENT_BYTES = 96 * 1024 * 1024


class TransactionSafetyError(ValueError):
    """A transaction precondition or metadata-backup invariant was not met."""


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class TransactionPreflight:
    """Read-only preflight result. Passing does not authorize disk writes."""

    passed: bool
    blockers: tuple[str, ...]
    warnings: tuple[str, ...]
    disk_path: str
    layout_fingerprint: str

    @property
    def execution_enabled(self) -> bool:
        return False


def verify_transaction_preflight(
    layout: PartitionLayout,
    plan: PlannedOperation,
    *,
    source_layout: PartitionLayout | None = None,
) -> TransactionPreflight:
    """Recheck disk identity, layout fingerprint and target bounds without I/O."""
    blockers: list[str] = []
    warnings: list[str] = []

    if not isinstance(layout, PartitionLayout):
        return TransactionPreflight(
            False, ("a fresh normalized target layout is required",), (), "", ""
        )
    if not isinstance(plan, PlannedOperation):
        return TransactionPreflight(
            False, ("a valid planned operation is required",),
            (), layout.disk.device_path, layout.layout_fingerprint
        )

    fingerprint = layout.layout_fingerprint
    if not layout.geometry_verified:
        blockers.append("partition-table geometry is not verified")
    try:
        layout_errors = layout.validate()
    except Exception as exc:
        layout_errors = [f"layout validation raised {type(exc).__name__}: {exc}"]
    blockers.extend(f"layout validation: {error}" for error in layout_errors)

    if plan.status not in (OperationStatus.PLANNED, OperationStatus.VALIDATED):
        blockers.append(f"operation status {plan.status.value!r} is not eligible for preflight")
    if plan.disk_path.strip().casefold() != layout.disk.device_path.strip().casefold():
        blockers.append("planned device path does not match the freshly selected target device")

    expected_serial = str(plan.metadata.get("disk_serial") or "").strip()
    current_serial = str(layout.disk.serial or "").strip()
    if expected_serial and (
        not current_serial or expected_serial.casefold() != current_serial.casefold()
    ):
        blockers.append("physical-disk serial number does not match the operation plan")

    expected_fingerprint = str(
        plan.metadata.get("target_layout_fingerprint")
        or plan.metadata.get("expected_layout_fingerprint")
        or ""
    ).strip()
    if not expected_fingerprint:
        blockers.append("operation plan does not contain an expected target layout fingerprint")
    elif expected_fingerprint != fingerprint:
        blockers.append("target layout fingerprint changed; discard and rebuild the operation plan")

    source_fingerprint = str(plan.metadata.get("source_layout_fingerprint") or "").strip()
    if plan.operation is OperationType.COPY:
        if not source_fingerprint:
            blockers.append("copy plan is missing its expected source layout fingerprint")
        if source_layout is None:
            blockers.append("a fresh source layout is required to validate this copy operation")
    if source_fingerprint and source_layout is not None:
            if not source_layout.geometry_verified:
                blockers.append("source partition-table geometry is not verified")
            try:
                source_errors = source_layout.validate()
            except Exception as exc:
                source_errors = [f"source layout validation raised {type(exc).__name__}: {exc}"]
            blockers.extend(f"source layout validation: {error}" for error in source_errors)
            if source_layout.layout_fingerprint != source_fingerprint:
                blockers.append("source layout fingerprint changed; rebuild the copy plan")
            expected_path = str(plan.metadata.get("source_device_path") or "").strip()
            if expected_path and expected_path.casefold() != source_layout.disk.device_path.strip().casefold():
                blockers.append("copy source device path does not match the planned source")
            expected_source_serial = str(plan.metadata.get("source_serial") or "").strip()
            actual_source_serial = str(source_layout.disk.serial or "").strip()
            if expected_source_serial and (
                not actual_source_serial
                or expected_source_serial.casefold() != actual_source_serial.casefold()
            ):
                blockers.append("copy source serial number does not match the planned source")

    partition_layout = source_layout if plan.operation is OperationType.COPY else layout
    missing = [
        number for number in plan.source_partition_numbers
        if partition_layout is not None
        and not any(part.number == number for part in partition_layout.partitions)
    ]
    if missing:
        blockers.append(
            "planned source partition(s) no longer exist: "
            + ", ".join(str(number) for number in missing)
        )

    start, size = plan.target_start_bytes, plan.target_size_bytes
    if (start is None) != (size is None):
        blockers.append("operation target range is incomplete")
    elif start is not None and size is not None:
        sector = layout.disk.logical_sector_size
        if start < 0 or size <= 0 or start + size > layout.disk.size_bytes:
            blockers.append("operation target range is outside the target disk")
        if sector <= 0 or start % sector or size % sector:
            blockers.append("operation target range is not logically sector-aligned")
        if plan.operation in (OperationType.CREATE, OperationType.COPY):
            try:
                free_extents = layout.free_extents()
            except (TypeError, ValueError) as exc:
                blockers.append(f"cannot recalculate target free space: {exc}")
            else:
                if not any(
                    start >= item.start_bytes and start + size <= item.end_bytes_exclusive
                    for item in free_extents
                ):
                    blockers.append("operation target is no longer inside one verified free extent")

    range_required = {
        OperationType.CREATE, OperationType.DELETE, OperationType.RESIZE,
        OperationType.MOVE, OperationType.MERGE, OperationType.SPLIT,
        OperationType.COPY,
    }
    if plan.operation in range_required and (start is None or size is None):
        blockers.append("operation requires a complete target byte range")

    unique_blockers = tuple(dict.fromkeys(blockers))
    if not unique_blockers:
        warnings.append(
            "Read-only preflight passed. Device locking, table serialization, "
            "write execution and read-back verification are not implemented."
        )
    return TransactionPreflight(
        not unique_blockers, unique_blockers, tuple(warnings),
        layout.disk.device_path, fingerprint
    )


@dataclass(frozen=True)
class BackupExtent:
    """One byte-exact metadata range captured from a verified partition table."""

    start_bytes: int
    size_bytes: int
    data: bytes
    sha256: str

    def verify(self) -> tuple[str, ...]:
        errors = []
        if self.start_bytes < 0 or self.size_bytes <= 0:
            errors.append("backup extent must have a non-negative start and positive size")
        if not isinstance(self.data, bytes):
            errors.append("backup extent data must be immutable bytes")
        elif len(self.data) != self.size_bytes:
            errors.append("backup extent byte length does not match its declared size")
        elif _sha256(self.data) != self.sha256:
            errors.append("backup extent SHA-256 mismatch")
        return tuple(errors)


@dataclass(frozen=True)
class PartitionTableBackup:
    """Portable metadata backup; it does not contain user file-system data."""

    device_path: str
    model: str
    serial: str
    disk_size_bytes: int
    logical_sector_size: int
    physical_sector_size: int
    table_type: str
    layout_fingerprint: str
    extents: tuple[BackupExtent, ...]
    manifest_sha256: str
    format_version: int = BACKUP_FORMAT_VERSION

    def _payload(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "device_identity": {
                "device_path": self.device_path,
                "model": self.model,
                "serial": self.serial,
                "disk_size_bytes": self.disk_size_bytes,
                "logical_sector_size": self.logical_sector_size,
                "physical_sector_size": self.physical_sector_size,
            },
            "table_type": self.table_type,
            "layout_fingerprint": self.layout_fingerprint,
            "extents": [
                {
                    "start_bytes": item.start_bytes,
                    "size_bytes": item.size_bytes,
                    "sha256": item.sha256,
                    "data_base64": base64.b64encode(item.data).decode("ascii"),
                }
                for item in self.extents
            ],
        }

    def verify(self) -> tuple[str, ...]:
        errors: list[str] = []
        if self.format_version != BACKUP_FORMAT_VERSION:
            errors.append("unsupported partition-table backup format version")
        if not self.device_path.strip():
            errors.append("backup device path is missing")
        if self.disk_size_bytes <= 0:
            errors.append("backup disk size must be positive")
        if (
            self.logical_sector_size <= 0
            or self.physical_sector_size <= 0
            or self.physical_sector_size % self.logical_sector_size
        ):
            errors.append("backup sector geometry is invalid")
        if self.disk_size_bytes % max(self.logical_sector_size, 1):
            errors.append("backup disk size is not logically sector-aligned")
        if len(self.layout_fingerprint) != 64:
            errors.append("backup layout fingerprint is invalid")
        if not self.extents:
            errors.append("backup contains no partition-table metadata extents")

        previous_end = -1
        total_bytes = 0
        for index, item in enumerate(sorted(self.extents, key=lambda part: part.start_bytes), 1):
            errors.extend(f"extent {index}: {error}" for error in item.verify())
            sector = max(self.logical_sector_size, 1)
            if item.start_bytes % sector or item.size_bytes % sector:
                errors.append(f"extent {index}: range is not sector-aligned")
            if item.start_bytes + item.size_bytes > self.disk_size_bytes:
                errors.append(f"extent {index}: range exceeds disk capacity")
            if item.start_bytes < previous_end:
                errors.append(f"extent {index}: overlaps another backup extent")
            previous_end = max(previous_end, item.start_bytes + item.size_bytes)
            total_bytes += max(0, item.size_bytes)
        if total_bytes > MAX_BACKUP_BYTES:
            errors.append("backup exceeds the configured metadata size limit")

        try:
            digest = _sha256(_canonical_json(self._payload()))
        except (TypeError, ValueError, binascii.Error):
            digest = ""
        if digest != self.manifest_sha256:
            errors.append("backup manifest SHA-256 mismatch")
        return tuple(dict.fromkeys(errors))

    def to_bytes(self) -> bytes:
        errors = self.verify()
        if errors:
            raise TransactionSafetyError("invalid partition-table backup: " + "; ".join(errors))
        encoded = _canonical_json({
            "payload": self._payload(),
            "manifest_sha256": self.manifest_sha256,
        })
        if len(encoded) > MAX_BACKUP_DOCUMENT_BYTES:
            raise TransactionSafetyError("serialized backup exceeds the document size limit")
        return encoded

    @classmethod
    def from_bytes(cls, document: bytes) -> "PartitionTableBackup":
        raw = bytes(document or b"")
        if not raw or len(raw) > MAX_BACKUP_DOCUMENT_BYTES:
            raise TransactionSafetyError("backup document is empty or exceeds the size limit")
        try:
            parsed = json.loads(raw.decode("utf-8"))
            payload = parsed["payload"]
            identity = payload["device_identity"]
            extents = tuple(
                BackupExtent(
                    start_bytes=int(item["start_bytes"]),
                    size_bytes=int(item["size_bytes"]),
                    data=base64.b64decode(item["data_base64"], validate=True),
                    sha256=str(item["sha256"]),
                )
                for item in payload["extents"]
            )
            backup = cls(
                device_path=str(identity["device_path"]),
                model=str(identity.get("model") or ""),
                serial=str(identity.get("serial") or ""),
                disk_size_bytes=int(identity["disk_size_bytes"]),
                logical_sector_size=int(identity["logical_sector_size"]),
                physical_sector_size=int(identity["physical_sector_size"]),
                table_type=str(payload["table_type"]),
                layout_fingerprint=str(payload["layout_fingerprint"]),
                extents=extents,
                manifest_sha256=str(parsed["manifest_sha256"]),
                format_version=int(payload["format_version"]),
            )
        except (
            UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError,
            ValueError, binascii.Error,
        ) as exc:
            raise TransactionSafetyError(f"backup document is malformed: {exc}") from exc
        errors = backup.verify()
        if errors:
            raise TransactionSafetyError("backup verification failed: " + "; ".join(errors))
        return backup


def capture_partition_table_backup(
    layout: PartitionLayout,
    read_at: Callable[[int, int], bytes],
    *,
    max_backup_bytes: int = MAX_BACKUP_BYTES,
) -> PartitionTableBackup:
    """Capture parser-identified metadata extents through a read-only callback.

    Captures only partition-table metadata such as GPT headers/entry arrays or
    MBR/EBR sectors. It does not back up file-system contents or user files.
    """
    if not isinstance(layout, PartitionLayout):
        raise TransactionSafetyError("a normalized partition layout is required")
    if not layout.geometry_verified:
        raise TransactionSafetyError("unverified partition-table geometry cannot be backed up for a transaction")
    errors = layout.validate()
    if errors:
        raise TransactionSafetyError("invalid partition layout: " + "; ".join(errors))
    if not callable(read_at):
        raise TransactionSafetyError("a read-only metadata reader is required")
    if not layout.metadata_extents:
        raise TransactionSafetyError("the parser did not provide partition-table metadata extents")

    ranges = sorted(layout.metadata_extents, key=lambda item: (item.start_bytes, item.size_bytes))
    sector = layout.disk.logical_sector_size
    total_bytes = sum(item.size_bytes for item in ranges)
    limit = min(max(1, int(max_backup_bytes)), MAX_BACKUP_BYTES)
    if total_bytes <= 0 or total_bytes > limit:
        raise TransactionSafetyError(
            f"partition-table metadata size {total_bytes} exceeds backup limit {limit}"
        )

    records: list[BackupExtent] = []
    previous_end = -1
    for index, extent in enumerate(ranges, start=1):
        start, size = int(extent.start_bytes), int(extent.size_bytes)
        end = start + size
        if start < 0 or size <= 0 or end > layout.disk.size_bytes:
            raise TransactionSafetyError(f"metadata extent {index} is outside disk bounds")
        if start % sector or size % sector:
            raise TransactionSafetyError(f"metadata extent {index} is not sector-aligned")
        if start < previous_end:
            raise TransactionSafetyError(f"metadata extent {index} overlaps another metadata extent")
        previous_end = end
        try:
            data = read_at(start, size)
        except Exception as exc:
            raise TransactionSafetyError(
                f"read failed for metadata extent {index} at byte offset {start}: {exc}"
            ) from exc
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TransactionSafetyError(f"metadata reader returned a non-byte result for extent {index}")
        payload = bytes(data)
        if len(payload) != size:
            raise TransactionSafetyError(
                f"short read for metadata extent {index}: expected {size} bytes, got {len(payload)}"
            )
        records.append(BackupExtent(start, size, payload, _sha256(payload)))

    disk = layout.disk
    backup_without_digest = PartitionTableBackup(
        device_path=disk.device_path,
        model=disk.model,
        serial=disk.serial,
        disk_size_bytes=disk.size_bytes,
        logical_sector_size=disk.logical_sector_size,
        physical_sector_size=disk.physical_sector_size,
        table_type=layout.table_type.value,
        layout_fingerprint=layout.layout_fingerprint,
        extents=tuple(records),
        manifest_sha256="",
    )
    backup = PartitionTableBackup(
        device_path=backup_without_digest.device_path,
        model=backup_without_digest.model,
        serial=backup_without_digest.serial,
        disk_size_bytes=backup_without_digest.disk_size_bytes,
        logical_sector_size=backup_without_digest.logical_sector_size,
        physical_sector_size=backup_without_digest.physical_sector_size,
        table_type=backup_without_digest.table_type,
        layout_fingerprint=backup_without_digest.layout_fingerprint,
        extents=backup_without_digest.extents,
        manifest_sha256=_sha256(_canonical_json(backup_without_digest._payload())),
    )
    backup_errors = backup.verify()
    if backup_errors:
        raise TransactionSafetyError("captured metadata backup failed verification: " + "; ".join(backup_errors))
    return backup


def verify_backup_matches_layout(
    backup: PartitionTableBackup,
    layout: PartitionLayout,
) -> tuple[str, ...]:
    """Ensure a metadata backup belongs to exactly the supplied disk layout."""
    errors = list(backup.verify())
    if backup.device_path.casefold() != layout.disk.device_path.casefold():
        errors.append("backup device path does not match the selected disk")
    if backup.serial.strip().casefold() != layout.disk.serial.strip().casefold():
        errors.append("backup disk serial does not match the selected disk")
    if backup.disk_size_bytes != layout.disk.size_bytes:
        errors.append("backup disk capacity does not match the selected disk")
    if backup.logical_sector_size != layout.disk.logical_sector_size:
        errors.append("backup logical sector size does not match the selected disk")
    if backup.physical_sector_size != layout.disk.physical_sector_size:
        errors.append("backup physical sector size does not match the selected disk")
    if backup.table_type != layout.table_type.value:
        errors.append("backup partition-table type does not match the selected disk")
    if backup.layout_fingerprint != layout.layout_fingerprint:
        errors.append("backup layout fingerprint does not match the selected layout")
    expected = sorted((item.start_bytes, item.size_bytes) for item in layout.metadata_extents)
    actual = sorted((item.start_bytes, item.size_bytes) for item in backup.extents)
    if actual != expected:
        errors.append("backup metadata extent list does not match the current parser result")
    return tuple(dict.fromkeys(errors))
