"""GPT restore transactions restricted to explicit disposable virtual-disk backends.

The default backend is sparse memory. A second exact backend type is allowed only
for the opt-in Windows disposable-VHDX integration test. No generic disk writer,
physical-disk backend, or caller-supplied write callback is accepted.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import struct
import tempfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from .models import PartitionLayout, PartitionTableType
from .recovery_simulation import simulate_gpt_backup_restore
from .tables.gpt import parse_gpt
from .transaction import (
    BackupExtent,
    PartitionTableBackup,
    TransactionSafetyError,
)

GPT_SIGNATURE = b"EFI PART"
JOURNAL_PREPARED = "PREPARED"
JOURNAL_COMMITTED = "COMMITTED"
JOURNAL_ROLLED_BACK = "ROLLED_BACK"
JOURNAL_RECOVERY_REQUIRED = "RECOVERY_REQUIRED"


class VirtualDiskOnlyError(TransactionSafetyError):
    """Raised when a transaction is not targeting the in-memory test backend."""


class SparseMemoryVirtualDisk:
    """Sparse virtual disk for integration tests; it never opens an OS device."""

    def __init__(
        self,
        *,
        size_bytes: int,
        logical_sector_size: int,
        physical_sector_size: int,
        device_path: str,
        model: str,
        serial: str,
        initial_extents: Iterable[tuple[int, bytes]] = (),
        fail_on_write_numbers: Iterable[int] = (),
        partial_failure_bytes: int = 0,
    ) -> None:
        self.size_bytes = int(size_bytes)
        self.logical_sector_size = int(logical_sector_size)
        self.physical_sector_size = int(physical_sector_size)
        self.device_path = str(device_path)
        self.model = str(model)
        self.serial = str(serial)
        self.physical_disk_write_attempted = False
        self.write_log: list[tuple[int, int]] = []
        self.flush_count = 0
        self.fail_on_write_numbers = {int(item) for item in fail_on_write_numbers}
        self.partial_failure_bytes = max(0, int(partial_failure_bytes))
        self._segments: list[tuple[int, bytes]] = []
        self._write_attempts = 0
        self.transaction_lock = threading.RLock()

        if self.size_bytes <= 0 or self.logical_sector_size <= 0:
            raise ValueError("virtual disk and logical sector sizes must be positive")
        if self.physical_sector_size <= 0 or self.physical_sector_size % self.logical_sector_size:
            raise ValueError("virtual disk physical sector geometry is invalid")
        if self.size_bytes % self.logical_sector_size:
            raise ValueError("virtual disk capacity is not logically sector-aligned")
        if not self.device_path.strip() or not self.serial.strip():
            raise ValueError("virtual disk identity must include a path and serial")

        previous_end = -1
        for offset, payload in sorted(initial_extents, key=lambda item: int(item[0])):
            start = int(offset)
            data = bytes(payload)
            end = start + len(data)
            if start < 0 or not data or end > self.size_bytes:
                raise ValueError("initial virtual-disk extent is outside disk bounds")
            if start < previous_end:
                raise ValueError("initial virtual-disk extents overlap")
            self._segments.append((start, data))
            previous_end = end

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

    def write_at(self, offset: int, data: bytes) -> None:
        start = int(offset)
        payload = bytes(data)
        if not payload or start < 0 or start + len(payload) > self.size_bytes:
            raise ValueError("virtual write extent is empty or outside disk bounds")
        if start % self.logical_sector_size or len(payload) % self.logical_sector_size:
            raise ValueError("virtual write extent is not logically sector-aligned")

        self._write_attempts += 1
        self.write_log.append((start, len(payload)))
        if self._write_attempts in self.fail_on_write_numbers:
            partial = min(self.partial_failure_bytes, len(payload))
            if partial:
                self._segments.append((start, payload[:partial]))
            raise OSError(f"injected virtual write failure #{self._write_attempts}")
        self._segments.append((start, payload))

    def flush(self) -> None:
        self.flush_count += 1


@dataclass(frozen=True)
class GPTJournalExtent:
    """Pre-transaction bytes required to roll back one GPT metadata range."""

    start_bytes: int
    original_data: bytes
    original_sha256: str
    target_sha256: str


@dataclass
class GPTRestoreJournal:
    """In-memory write-ahead journal for one virtual GPT restore transaction."""

    transaction_id: str
    device_path: str
    model: str
    serial: str
    disk_size_bytes: int
    logical_sector_size: int
    physical_sector_size: int
    extents: tuple[GPTJournalExtent, ...]
    state: str = JOURNAL_PREPARED
    attempted_indices: tuple[int, ...] = ()
    completed_indices: tuple[int, ...] = ()
    error: str = ""


def _journal_payload(journal: GPTRestoreJournal) -> dict:
    return {
        "format_version": 1,
        "transaction_id": journal.transaction_id,
        "device_path": journal.device_path,
        "model": journal.model,
        "serial": journal.serial,
        "disk_size_bytes": journal.disk_size_bytes,
        "logical_sector_size": journal.logical_sector_size,
        "physical_sector_size": journal.physical_sector_size,
        "state": journal.state,
        "attempted_indices": list(journal.attempted_indices),
        "completed_indices": list(journal.completed_indices),
        "error": journal.error,
        "extents": [
            {
                "start_bytes": extent.start_bytes,
                "original_data_base64": base64.b64encode(extent.original_data).decode("ascii"),
                "original_sha256": extent.original_sha256,
                "target_sha256": extent.target_sha256,
            }
            for extent in journal.extents
        ],
    }


def _canonical_journal_json(value: dict) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _validate_journal(journal: GPTRestoreJournal) -> tuple[str, ...]:
    errors = []
    if not journal.transaction_id or len(journal.transaction_id) > 128:
        errors.append("journal transaction ID is missing or too long")
    if not journal.device_path.strip() or not journal.serial.strip():
        errors.append("journal disk identity is incomplete")
    if journal.disk_size_bytes <= 0 or journal.logical_sector_size <= 0:
        errors.append("journal disk geometry is invalid")
    if (
        journal.physical_sector_size <= 0
        or journal.logical_sector_size <= 0
        or journal.physical_sector_size % max(1, journal.logical_sector_size)
    ):
        errors.append("journal physical/logical sector geometry is invalid")
    if journal.disk_size_bytes % max(1, journal.logical_sector_size):
        errors.append("journal disk size is not sector-aligned")
    if journal.state not in (
        JOURNAL_PREPARED, JOURNAL_COMMITTED, JOURNAL_ROLLED_BACK,
        JOURNAL_RECOVERY_REQUIRED,
    ):
        errors.append("journal state is not recognized")
    if len(journal.extents) != 5:
        errors.append("GPT transaction journal must contain exactly five GPT metadata extents")

    previous_end = -1
    total_bytes = 0
    sector = max(1, journal.logical_sector_size)
    for index, extent in enumerate(sorted(journal.extents, key=lambda item: item.start_bytes), 1):
        data = extent.original_data
        if not data or len(data) % sector or extent.start_bytes % sector:
            errors.append(f"journal extent {index} is empty or not sector-aligned")
        if extent.start_bytes < 0 or extent.start_bytes + len(data) > journal.disk_size_bytes:
            errors.append(f"journal extent {index} lies outside disk bounds")
        if extent.start_bytes < previous_end:
            errors.append(f"journal extent {index} overlaps a previous extent")
        previous_end = max(previous_end, extent.start_bytes + len(data))
        if _sha256(data) != extent.original_sha256:
            errors.append(f"journal extent {index} preimage SHA-256 mismatch")
        if len(extent.target_sha256) != 64:
            errors.append(f"journal extent {index} target SHA-256 is malformed")
        total_bytes += len(data)
    if total_bytes > 64 * 1024 * 1024:
        errors.append("journal preimage exceeds the 64 MiB safety limit")

    attempted = tuple(journal.attempted_indices)
    completed = tuple(journal.completed_indices)
    valid_indices = set(range(len(journal.extents)))
    if len(set(attempted)) != len(attempted) or any(i not in valid_indices for i in attempted):
        errors.append("journal attempted extent indices are invalid")
    if len(set(completed)) != len(completed) or any(i not in set(attempted) for i in completed):
        errors.append("journal completed extent indices are invalid")
    if len(journal.error) > 4096:
        errors.append("journal error detail exceeds the size limit")
    return tuple(dict.fromkeys(errors))


def _serialize_journal(journal: GPTRestoreJournal) -> bytes:
    errors = _validate_journal(journal)
    if errors:
        raise TransactionSafetyError("invalid GPT transaction journal: " + "; ".join(errors))
    payload = _journal_payload(journal)
    manifest = hashlib.sha256(_canonical_journal_json(payload)).hexdigest()
    document = _canonical_journal_json({
        "payload": payload,
        "manifest_sha256": manifest,
    })
    if len(document) > 96 * 1024 * 1024:
        raise TransactionSafetyError("serialized GPT transaction journal exceeds the size limit")
    return document


def _deserialize_journal(document: bytes) -> GPTRestoreJournal:
    raw = bytes(document or b"")
    if not raw or len(raw) > 96 * 1024 * 1024:
        raise TransactionSafetyError("GPT transaction journal is empty or exceeds the size limit")
    try:
        parsed = json.loads(raw.decode("utf-8"))
        payload = parsed["payload"]
        if int(payload.get("format_version", 0)) != 1:
            raise TransactionSafetyError("unsupported GPT transaction journal format version")
        expected_manifest = str(parsed["manifest_sha256"])
        actual_manifest = hashlib.sha256(_canonical_journal_json(payload)).hexdigest()
        if actual_manifest != expected_manifest:
            raise TransactionSafetyError("GPT transaction journal manifest SHA-256 mismatch")
        extents = tuple(
            GPTJournalExtent(
                start_bytes=int(item["start_bytes"]),
                original_data=base64.b64decode(
                    item["original_data_base64"], validate=True
                ),
                original_sha256=str(item["original_sha256"]),
                target_sha256=str(item["target_sha256"]),
            )
            for item in payload["extents"]
        )
        journal = GPTRestoreJournal(
            transaction_id=str(payload["transaction_id"]),
            device_path=str(payload["device_path"]),
            model=str(payload["model"]),
            serial=str(payload["serial"]),
            disk_size_bytes=int(payload["disk_size_bytes"]),
            logical_sector_size=int(payload["logical_sector_size"]),
            physical_sector_size=int(payload["physical_sector_size"]),
            extents=extents,
            state=str(payload["state"]),
            attempted_indices=tuple(int(i) for i in payload["attempted_indices"]),
            completed_indices=tuple(int(i) for i in payload["completed_indices"]),
            error=str(payload.get("error") or ""),
        )
    except TransactionSafetyError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        raise TransactionSafetyError(f"GPT transaction journal is malformed: {exc}") from exc
    errors = _validate_journal(journal)
    if errors:
        raise TransactionSafetyError("GPT transaction journal verification failed: " + "; ".join(errors))
    return journal


class InMemoryGPTJournalStore:
    """Process-local journal store used only by virtual-disk tests.

    This is not durable across application or machine restarts. A file-backed
    write-ahead log is a separate requirement before any physical writer exists.
    """

    def __init__(self) -> None:
        self._journal: GPTRestoreJournal | None = None
        self._lock = threading.RLock()

    def prepare(self, journal: GPTRestoreJournal) -> None:
        with self._lock:
            if self._journal and self._journal.state in (
                JOURNAL_PREPARED, JOURNAL_RECOVERY_REQUIRED
            ):
                raise TransactionSafetyError(
                    "an unresolved virtual-disk transaction journal already exists"
                )
            self._journal = journal

    def load(self) -> GPTRestoreJournal | None:
        with self._lock:
            return self._journal

    def save(self, journal: GPTRestoreJournal) -> None:
        with self._lock:
            if self._journal is None or self._journal.transaction_id != journal.transaction_id:
                raise TransactionSafetyError("transaction journal identity changed")
            self._journal = journal


class FileGPTJournalStore:
    """Atomic file-backed journal for process-restart recovery tests.

    The complete pre-transaction metadata image is stored in the journal before
    the first target write. Each state update uses a same-directory temporary
    file, file fsync, and atomic replacement. This improves crash consistency,
    but this test journal is not yet a certified power-loss-safe storage layer.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            raise TransactionSafetyError("GPT transaction journal path must be absolute")
        if not candidate.parent.exists() or not candidate.parent.is_dir():
            raise TransactionSafetyError("GPT transaction journal directory does not exist")
        if candidate.exists() and candidate.is_dir():
            raise TransactionSafetyError("GPT transaction journal path points to a directory")
        if candidate.is_symlink():
            raise TransactionSafetyError("GPT transaction journal path must not be a symbolic link")
        self.path = candidate
        self._lock = threading.RLock()

    def load(self) -> GPTRestoreJournal | None:
        with self._lock:
            if not self.path.exists():
                return None
            try:
                raw = self.path.read_bytes()
            except OSError as exc:
                raise TransactionSafetyError(f"cannot read GPT transaction journal: {exc}") from exc
            return _deserialize_journal(raw)

    def _write_atomic(self, journal: GPTRestoreJournal) -> None:
        document = _serialize_journal(journal)
        fd = None
        temp_path = None
        try:
            fd, name = tempfile.mkstemp(
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                dir=str(self.path.parent),
            )
            temp_path = Path(name)
            with os.fdopen(fd, "wb") as stream:
                fd = None
                stream.write(document)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_path, self.path)
            temp_path = None
            if os.name != "nt":
                try:
                    directory_fd = os.open(str(self.path.parent), os.O_RDONLY)
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
                except OSError:
                    # Some filesystems do not support directory fsync. The
                    # journal file itself was still flushed before replacement.
                    pass
        except OSError as exc:
            raise TransactionSafetyError(f"cannot persist GPT transaction journal: {exc}") from exc
        finally:
            if fd is not None:
                os.close(fd)
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def prepare(self, journal: GPTRestoreJournal) -> None:
        with self._lock:
            existing = self.load()
            if existing and existing.state in (
                JOURNAL_PREPARED, JOURNAL_RECOVERY_REQUIRED
            ):
                raise TransactionSafetyError(
                    "an unresolved file-backed transaction journal already exists"
                )
            self._write_atomic(journal)

    def save(self, journal: GPTRestoreJournal) -> None:
        with self._lock:
            existing = self.load()
            if existing is None or existing.transaction_id != journal.transaction_id:
                raise TransactionSafetyError("file-backed transaction journal identity changed")
            self._write_atomic(journal)


@dataclass(frozen=True)
class GPTRestoreTransactionResult:
    """Outcome of a transaction on an explicitly supported virtual test disk."""

    status: str
    transaction_id: str
    blockers: tuple[str, ...]
    checks: dict[str, bool]
    write_order_bytes: tuple[int, ...]
    written_extent_count: int
    rollback_extent_count: int
    journal_state: str
    physical_disk_write_attempted: bool = False
    virtual_disk_write_attempted: bool = False
    raw_device_write_attempted: bool = False

    @property
    def passed(self) -> bool:
        return self.status == JOURNAL_COMMITTED


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_supported_virtual_backend(backend: object) -> bool:
    if type(backend) is SparseMemoryVirtualDisk:
        return True
    # Import lazily to keep the core transaction module independent of Windows
    # APIs and to avoid a module cycle with the opt-in integration harness.
    try:
        from .windows_vhdx_backend import WindowsVHDXDiskBackend
    except ImportError:
        return False
    return type(backend) is WindowsVHDXDiskBackend


def _backend_write_flags(backend: object) -> dict[str, bool]:
    return {
        "physical_disk_write_attempted": bool(
            getattr(backend, "physical_disk_write_attempted", False)
        ),
        "virtual_disk_write_attempted": bool(
            getattr(backend, "virtual_disk_write_attempted", False)
        ),
        "raw_device_write_attempted": bool(
            getattr(backend, "raw_device_write_attempted", False)
        ),
    }


def _verify_virtual_identity(
    backup: PartitionTableBackup,
    backend: object,
) -> None:
    observed = (
        backend.device_path.casefold(),
        backend.model.casefold(),
        backend.serial.casefold(),
        backend.size_bytes,
        backend.logical_sector_size,
        backend.physical_sector_size,
    )
    expected = (
        backup.device_path.casefold(),
        backup.model.casefold(),
        backup.serial.casefold(),
        backup.disk_size_bytes,
        backup.logical_sector_size,
        backup.physical_sector_size,
    )
    if observed != expected:
        raise TransactionSafetyError(
            "virtual-disk identity or geometry does not match the GPT backup"
        )


def _ordered_gpt_extents(
    backup: PartitionTableBackup,
) -> tuple[BackupExtent, ...]:
    """Return GPT metadata in backup-first, primary-second, PMBR-last order."""
    sector = backup.logical_sector_size
    by_range = {
        (item.start_bytes, item.size_bytes): item
        for item in backup.extents
    }
    if len(by_range) != len(backup.extents):
        raise TransactionSafetyError("GPT backup contains duplicate metadata extents")

    primary_header = by_range.get((sector, sector))
    if primary_header is None or primary_header.data[:8] != GPT_SIGNATURE:
        raise TransactionSafetyError("GPT backup is missing its primary header sector")
    header = primary_header.data
    if len(header) < 92:
        raise TransactionSafetyError("GPT primary header is truncated")

    primary_entries_lba = struct.unpack_from("<Q", header, 72)[0]
    backup_lba = struct.unpack_from("<Q", header, 32)[0]
    entry_count = struct.unpack_from("<I", header, 80)[0]
    entry_size = struct.unpack_from("<I", header, 84)[0]
    if not entry_count or not entry_size:
        raise TransactionSafetyError("GPT primary header has invalid entry-array geometry")
    entry_bytes = entry_count * entry_size
    primary_entries_range = (primary_entries_lba * sector, entry_bytes)
    backup_header_range = (backup_lba * sector, sector)
    backup_header = by_range.get(backup_header_range)
    if backup_header is None or backup_header.data[:8] != GPT_SIGNATURE:
        raise TransactionSafetyError("GPT backup is missing its backup header sector")
    backup_entries_lba = struct.unpack_from("<Q", backup_header.data, 72)[0]
    backup_entries_range = (backup_entries_lba * sector, entry_bytes)
    pmbr_range = (0, sector)

    expected_ranges = {
        pmbr_range,
        (sector, sector),
        primary_entries_range,
        backup_entries_range,
        backup_header_range,
    }
    if set(by_range) != expected_ranges:
        raise TransactionSafetyError(
            "GPT backup metadata extents do not match the supported five-range layout"
        )
    if (
        struct.unpack_from("<Q", header, 24)[0] != 1
        or struct.unpack_from("<Q", backup_header.data, 24)[0] != backup_lba
        or struct.unpack_from("<Q", backup_header.data, 32)[0] != 1
    ):
        raise TransactionSafetyError("GPT primary and backup header locations are inconsistent")

    ordered_ranges = (
        backup_entries_range,
        backup_header_range,
        primary_entries_range,
        (sector, sector),
        pmbr_range,
    )
    return tuple(by_range[item] for item in ordered_ranges)


def _post_write_checks(
    backend: SparseMemoryVirtualDisk,
    backup: PartitionTableBackup,
    expected_layout: PartitionLayout,
) -> dict[str, bool]:
    parsed = parse_gpt(
        backend,
        backup.logical_sector_size,
        backup.disk_size_bytes,
    )
    if parsed is None:
        return {
            "gpt_detected": False,
            "primary_header_crc32": False,
            "primary_entry_array_crc32": False,
            "backup_header_crc32": False,
            "backup_entry_array_crc32": False,
            "protective_mbr": False,
            "primary_backup_consistency": False,
            "geometry_verified": False,
            "partition_count_and_geometry": False,
        }

    metadata = parsed.get("metadata") or {}
    checks = {
        "gpt_detected": True,
        "primary_header_crc32": bool(metadata.get("primary_header_crc_valid")),
        "primary_entry_array_crc32": bool(metadata.get("primary_entries_crc_valid")),
        "backup_header_crc32": bool(metadata.get("backup_header_crc_valid")),
        "backup_entry_array_crc32": bool(metadata.get("backup_entries_crc_valid")),
        "protective_mbr": bool(metadata.get("protective_mbr_valid")),
        "primary_backup_consistency": bool(metadata.get("copies_consistent")),
        "geometry_verified": bool(metadata.get("geometry_verified")),
    }
    recovered = parsed.get("partitions") or []
    expected = sorted(expected_layout.partitions, key=lambda item: item.number)
    actual = {
        int(item.get("PartitionNumber") or 0): item
        for item in recovered
    }
    matches = len(actual) == len(expected)
    if matches:
        for partition in expected:
            item = actual.get(partition.number)
            if item is None:
                matches = False
                break
            if (
                int(item.get("Offset") or 0) != partition.start_bytes
                or int(item.get("Size") or 0) != partition.size_bytes
                or str(item.get("PartitionTypeGuid") or "").casefold()
                != partition.type_id.casefold()
                or str(item.get("PartitionUniqueGuid") or "").casefold()
                != partition.unique_id.casefold()
            ):
                matches = False
                break
    checks["partition_count_and_geometry"] = matches
    return checks


def _verify_journal_backend(
    journal: GPTRestoreJournal,
    backend: SparseMemoryVirtualDisk,
) -> None:
    observed = (
        backend.device_path.casefold(),
        backend.model.casefold(),
        backend.serial.casefold(),
        backend.size_bytes,
        backend.logical_sector_size,
        backend.physical_sector_size,
    )
    expected = (
        journal.device_path.casefold(),
        journal.model.casefold(),
        journal.serial.casefold(),
        journal.disk_size_bytes,
        journal.logical_sector_size,
        journal.physical_sector_size,
    )
    if observed != expected:
        raise TransactionSafetyError(
            "virtual disk identity does not match the interrupted transaction journal"
        )


def restore_gpt_backup_to_virtual_disk(
    backup: PartitionTableBackup,
    expected_layout: PartitionLayout,
    backend: object,
    *,
    journal_store: InMemoryGPTJournalStore | FileGPTJournalStore,
) -> GPTRestoreTransactionResult:
    """Restore verified GPT metadata on sparse memory or a disposable Windows VHDX.

    The backend type is an exact allowlist: SparseMemoryVirtualDisk or the
    validated WindowsVHDXDiskBackend. Subclasses and arbitrary writers are refused.
    """
    if not _is_supported_virtual_backend(backend):
        raise VirtualDiskOnlyError(
            "GPT restore transactions accept only SparseMemoryVirtualDisk or the validated disposable Windows VHDX backend"
        )
    if type(journal_store) not in (InMemoryGPTJournalStore, FileGPTJournalStore):
        raise VirtualDiskOnlyError(
            "this transaction implementation requires an explicit supported test journal"
        )
    store = journal_store

    if not isinstance(backup, PartitionTableBackup):
        raise TransactionSafetyError("a parsed GPT metadata backup is required")
    if not isinstance(expected_layout, PartitionLayout):
        raise TransactionSafetyError("the expected restored partition layout is required")
    if backup.table_type != PartitionTableType.GPT.value:
        raise TransactionSafetyError("only GPT metadata backups are supported")
    _verify_virtual_identity(backup, backend)

    simulation = simulate_gpt_backup_restore(backup, expected_layout)
    if not simulation.passed:
        raise TransactionSafetyError(
            "GPT backup failed pre-transaction simulation: "
            + "; ".join(simulation.blockers)
        )
    ordered = _ordered_gpt_extents(backup)

    with backend.transaction_lock:
        originals: list[bytes] = []
        for extent in ordered:
            previous = backend.read(extent.start_bytes, extent.size_bytes)
            if len(previous) != extent.size_bytes:
                raise TransactionSafetyError("virtual disk returned a short pre-transaction read")
            originals.append(previous)

        journal_extents = tuple(
            GPTJournalExtent(
                start_bytes=extent.start_bytes,
                original_data=originals[index],
                original_sha256=_sha256(originals[index]),
                target_sha256=_sha256(extent.data),
            )
            for index, extent in enumerate(ordered)
        )
        journal = GPTRestoreJournal(
            transaction_id=uuid.uuid4().hex,
            device_path=backend.device_path,
            model=backend.model,
            serial=backend.serial,
            disk_size_bytes=backend.size_bytes,
            logical_sector_size=backend.logical_sector_size,
            physical_sector_size=backend.physical_sector_size,
            extents=journal_extents,
        )
        store.prepare(journal)

        attempted: list[int] = []
        completed: list[int] = []
        rollback_errors: list[str] = []
        try:
            for index, extent in enumerate(ordered):
                attempted.append(index)
                journal.attempted_indices = tuple(attempted)
                store.save(journal)
                backend.write_at(extent.start_bytes, extent.data)
                backend.flush()
                if backend.read(extent.start_bytes, extent.size_bytes) != extent.data:
                    raise TransactionSafetyError(
                        f"write read-back mismatch at byte offset {extent.start_bytes}"
                    )
                completed.append(index)
                journal.completed_indices = tuple(completed)
                store.save(journal)

            checks = _post_write_checks(backend, backup, expected_layout)
            failed = [name for name, passed in checks.items() if not passed]
            if failed:
                raise TransactionSafetyError(
                    "post-write GPT verification failed: " + ", ".join(failed)
                )
            journal.state = JOURNAL_COMMITTED
            store.save(journal)
            return GPTRestoreTransactionResult(
                status=JOURNAL_COMMITTED,
                transaction_id=journal.transaction_id,
                blockers=(),
                checks={
                    "backup_prevalidated": True,
                    "ordered_writes_read_back": True,
                    **checks,
                },
                write_order_bytes=tuple(item.start_bytes for item in ordered),
                written_extent_count=len(completed),
                rollback_extent_count=0,
                journal_state=journal.state,
                **_backend_write_flags(backend),
            )
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            for index in reversed(attempted):
                previous = journal.extents[index]
                try:
                    backend.write_at(previous.start_bytes, previous.original_data)
                    backend.flush()
                    if backend.read(previous.start_bytes, len(previous.original_data)) != previous.original_data:
                        raise TransactionSafetyError("rollback read-back mismatch")
                except Exception as rollback_exc:
                    rollback_errors.append(
                        f"offset {previous.start_bytes}: {type(rollback_exc).__name__}: {rollback_exc}"
                    )
            journal.error = error
            journal.state = (
                JOURNAL_RECOVERY_REQUIRED if rollback_errors else JOURNAL_ROLLED_BACK
            )
            store.save(journal)
            blockers = (error, *rollback_errors)
            return GPTRestoreTransactionResult(
                status=journal.state,
                transaction_id=journal.transaction_id,
                blockers=blockers,
                checks={
                    "backup_prevalidated": True,
                    "rollback_verified": not rollback_errors,
                },
                write_order_bytes=tuple(item.start_bytes for item in ordered),
                written_extent_count=len(completed),
                rollback_extent_count=len(attempted) - len(rollback_errors),
                journal_state=journal.state,
                **_backend_write_flags(backend),
            )


def recover_interrupted_gpt_restore(
    backend: object,
    journal_store: InMemoryGPTJournalStore | FileGPTJournalStore,
) -> GPTRestoreTransactionResult:
    """Roll an unresolved supported virtual-disk transaction back to its preimage."""
    if not _is_supported_virtual_backend(backend):
        raise VirtualDiskOnlyError(
            "interrupted GPT recovery accepts only supported disposable virtual-disk backends"
        )
    if type(journal_store) not in (InMemoryGPTJournalStore, FileGPTJournalStore):
        raise VirtualDiskOnlyError(
            "interrupted GPT recovery requires a supported test journal"
        )
    journal = journal_store.load()
    if journal is None or journal.state not in (
        JOURNAL_PREPARED, JOURNAL_RECOVERY_REQUIRED
    ):
        raise TransactionSafetyError("there is no unresolved GPT restore journal")
    _verify_journal_backend(journal, backend)

    errors: list[str] = []
    restored = 0
    with backend.transaction_lock:
        for extent in reversed(journal.extents):
            try:
                if _sha256(extent.original_data) != extent.original_sha256:
                    raise TransactionSafetyError("journal preimage SHA-256 mismatch")
                backend.write_at(extent.start_bytes, extent.original_data)
                backend.flush()
                if backend.read(extent.start_bytes, len(extent.original_data)) != extent.original_data:
                    raise TransactionSafetyError("journal recovery read-back mismatch")
                restored += 1
            except Exception as exc:
                errors.append(
                    f"offset {extent.start_bytes}: {type(exc).__name__}: {exc}"
                )

        journal.state = JOURNAL_RECOVERY_REQUIRED if errors else JOURNAL_ROLLED_BACK
        journal.error = "; ".join(errors)
        journal_store.save(journal)

    return GPTRestoreTransactionResult(
        status=journal.state,
        transaction_id=journal.transaction_id,
        blockers=tuple(errors),
        checks={"pre_transaction_image_restored": not errors},
        write_order_bytes=tuple(item.start_bytes for item in reversed(journal.extents)),
        written_extent_count=0,
        rollback_extent_count=restored,
        journal_state=journal.state,
        **_backend_write_flags(backend),
    )
