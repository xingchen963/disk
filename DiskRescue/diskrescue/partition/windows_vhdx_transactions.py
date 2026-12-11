"""Real GPT transaction tests against one generated disposable Windows VHDX.

All persistent transaction journals are stored beside the VHDX on its verified
host volume. The mounted NTFS drive letter is removed before opening the raw
virtual-disk handle. No physical-disk number or existing image path is accepted
from the command line.
"""
from __future__ import annotations

import json
import os
import subprocess
import uuid
from pathlib import Path
from typing import Any, Callable

from .gpt_transaction import (
    JOURNAL_COMMITTED,
    JOURNAL_RECOVERY_REQUIRED,
    JOURNAL_ROLLED_BACK,
    FileGPTJournalStore,
    recover_interrupted_gpt_restore,
    restore_gpt_backup_to_virtual_disk,
)
from .models import (
    DiskIdentity,
    FreeExtent,
    Partition,
    PartitionLayout,
    PartitionRole,
    PartitionTableType,
)
from .tables.gpt import parse_gpt
from .transaction import capture_partition_table_backup
from .windows_vhdx_backend import WindowsVHDXBackendError, WindowsVHDXDiskBackend


class WindowsVHDXTransactionTestError(RuntimeError):
    """The disposable VHDX GPT transaction integration test failed."""


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _execute_powershell(wrapped_command: str) -> subprocess.CompletedProcess[str]:
    """Run a wrapped PowerShell script and preserve its failure diagnostics."""
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    proc = subprocess.run(
        [
            "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-Command",
            wrapped_command,
        ],
        capture_output=True,
        text=True,
        encoding="oem",
        errors="replace",
        timeout=45,
        check=False,
        startupinfo=startupinfo,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or (
            f"PowerShell exit code {proc.returncode}"
        )
        raise WindowsVHDXTransactionTestError(
            f"PowerShell command failed (exit {proc.returncode}): {detail}"
        )
    return proc


def _run_powershell(command: str) -> None:
    """Run a PowerShell command whose success is its exit code, not its output."""
    wrapped_command = (
        "$ErrorActionPreference = 'Stop'; "
        "try { " + command + " } "
        "catch { [Console]::Error.WriteLine($_.ToString()); exit 1 }"
    )
    _execute_powershell(wrapped_command)


def _run_powershell_json(command: str) -> dict[str, Any]:
    """Run a script and serialize its final success-stream object explicitly."""
    wrapped_command = (
        "$ErrorActionPreference = 'Stop'; "
        "try { "
        "$__dr_result = @(& { " + command + " }); "
        "if ($__dr_result.Count -eq 0) { "
        "throw 'PowerShell command produced no confirmation object' "
        "}; "
        "$__dr_value = $__dr_result[$__dr_result.Count - 1]; "
        "if ($null -eq $__dr_value) { "
        "throw 'PowerShell command produced a null confirmation object' "
        "}; "
        "$__dr_json = ConvertTo-Json -InputObject $__dr_value -Compress -Depth 8; "
        "if ([string]::IsNullOrWhiteSpace([string]$__dr_json)) { "
        "throw 'PowerShell could not serialize its confirmation object' "
        "}; "
        "[Console]::Out.WriteLine($__dr_json); "
        "} catch { [Console]::Error.WriteLine($_.ToString()); exit 1 }"
    )
    proc = _execute_powershell(wrapped_command)
    output = (proc.stdout or "").strip().lstrip("\ufeff")
    if not output:
        detail = proc.stderr.strip() or "PowerShell returned empty stdout"
        raise WindowsVHDXTransactionTestError(
            f"Windows returned no volume-detach confirmation: {detail}"
        )
    try:
        value = json.loads(output)
    except json.JSONDecodeError as exc:
        raise WindowsVHDXTransactionTestError(
            f"Windows returned invalid volume-detach JSON: {exc}; "
            f"stdout={output[-1200:]!r}; stderr={proc.stderr.strip()[-1200:]!r}"
        ) from exc
    if not isinstance(value, dict):
        raise WindowsVHDXTransactionTestError(
            "Windows returned no volume-detach confirmation; "
            f"JSON type={type(value).__name__}, value={value!r}"
        )
    return value

def _remove_generated_volume_access_path(
    image_path: Path,
    *,
    drive_letter: str,
    expected_size_bytes: int,
) -> dict[str, Any]:
    letter = str(drive_letter or "").strip().rstrip(":").upper()
    if len(letter) != 1 or not letter.isalpha():
        raise WindowsVHDXTransactionTestError("the generated VHDX has no valid temporary drive letter")
    image = _ps_quote(str(image_path))
    wanted_letter = _ps_quote(letter)
    command = (
        f"$image = Get-DiskImage -ImagePath {image} -ErrorAction Stop; "
        "if (-not $image.Attached) { throw 'generated VHDX is no longer attached' }; "
        "$disks = @($image | Get-Disk -ErrorAction Stop); "
        "if ($disks.Count -ne 1) { throw 'generated VHDX is not mapped to one disk' }; "
        "$disk = $disks[0]; "
        "if ([string]$disk.BusType -ne 'File Backed Virtual') { throw 'refusing non-VHDX bus type' }; "
        f"if ([int64]$disk.Size -ne {int(expected_size_bytes)}) {{ throw 'VHDX capacity changed' }}; "
        "$letter = " + wanted_letter + "; "
        "$parts = @(Get-Partition -DiskNumber $disk.Number -ErrorAction Stop | "
        "Where-Object { [string]$_.DriveLetter -eq $letter }); "
        "if ($parts.Count -ne 1) { throw 'temporary drive letter does not belong to exactly one VHDX partition' }; "
        "$partition = $parts[0]; "
        "$volumes = @(Get-Volume -Partition $partition -ErrorAction Stop); "
        "if ($volumes.Count -ne 1) { throw 'VHDX partition does not map to exactly one volume' }; "
        "$volumePath = ([string]$volumes[0].Path).TrimEnd([char]92); "
        "if ([string]::IsNullOrWhiteSpace($volumePath) -or -not $volumePath.StartsWith('\\\\?\\Volume{')) { "
        "  throw 'Windows did not return a valid volume GUID path for the VHDX partition' "
        "}; "
        "$otherPaths = @($partition.AccessPaths | Where-Object { "
        "  -not [string]::IsNullOrWhiteSpace([string]$_) -and "
        "  ([string]$_).TrimEnd([char]92) -ne $volumePath -and "
        "  ([string]$_).TrimEnd([char]92) -ne ($letter + ':') "
        "}); "
        "if ($otherPaths.Count -ne 0) { throw 'VHDX partition has an additional directory mount path' }; "
        "Remove-PartitionAccessPath -DiskNumber $disk.Number "
        "-PartitionNumber $partition.PartitionNumber -AccessPath ($letter + ':') -ErrorAction Stop; "
        "$updated = Get-Partition -DiskNumber $disk.Number -PartitionNumber $partition.PartitionNumber -ErrorAction Stop; "
        "$remaining = @($updated.AccessPaths | Where-Object { "
        "  -not [string]::IsNullOrWhiteSpace([string]$_) -and "
        "  ([string]$_).TrimEnd([char]92) -ne $volumePath "
        "}); "
        "if ($remaining.Count -ne 0 -or [string]$updated.DriveLetter -ne '') { throw 'VHDX still has a mounted drive-letter or directory path after removal' }; "
        "[pscustomobject]@{ removed=$true; disk_number=[int]$disk.Number; "
        "partition_number=[int]$partition.PartitionNumber; drive_letter=$letter; "
        "volume_paths=@($volumePath); unique_id=[string]$disk.UniqueId }"
    )
    result = _run_powershell_json(command)
    if not bool(result.get("removed")):
        raise WindowsVHDXTransactionTestError("Windows did not confirm VHDX volume unmount")
    return result


def _delete_volume_probe_file(volume_path: str, file_name: str) -> None:
    full_path = str(volume_path).rstrip("\\") + "\\" + file_name
    command = (
        f"Remove-Item -LiteralPath {_ps_quote(full_path)} -Force -ErrorAction Stop; "
        f"if (Test-Path -LiteralPath {_ps_quote(full_path)}) {{ throw 'lock probe file remains after deletion' }}"
    )
    _run_powershell(command)


def _verify_vhdx_volume_locking(
    *,
    image_path: Path,
    expected_size_bytes: int,
    volume_paths: tuple[str, ...],
) -> dict[str, Any]:
    """Prove open-file detection, exclusive locking, release, and reopen."""
    if len(volume_paths) != 1:
        raise WindowsVHDXTransactionTestError(
            "the disposable VHDX locking probe requires exactly one NTFS volume"
        )
    volume_path = volume_paths[0]
    probe_name = f"DiskRescue-Lock-Probe-{uuid.uuid4().hex}.tmp"
    probe_path = str(volume_path).rstrip("\\") + "\\" + probe_name
    probe_stream = open(probe_path, "xb")
    try:
        probe_stream.write(b"DiskRescue volume lock contention probe\n")
        probe_stream.flush()
        try:
            unexpected_backend = WindowsVHDXDiskBackend(
                image_path,
                expected_size_bytes=expected_size_bytes,
            )
        except WindowsVHDXBackendError as exc:
            if "cannot lock VHDX volume" not in str(exc):
                raise WindowsVHDXTransactionTestError(
                    "open-file lock probe failed for an unexpected reason: " + str(exc)
                ) from exc
        else:
            unexpected_backend.close()
            raise WindowsVHDXTransactionTestError(
                "VHDX volume lock succeeded while a test file handle was still open"
            )
    finally:
        probe_stream.close()
        _delete_volume_probe_file(volume_path, probe_name)

    first = WindowsVHDXDiskBackend(
        image_path,
        expected_size_bytes=expected_size_bytes,
    )
    first_snapshot = {
        "volume_lock_acquired": bool(first.volume_lock_acquired),
        "volume_dismount_completed": bool(first.volume_dismount_completed),
        "raw_disk_handle_exclusive": bool(first.disk_handle_exclusive),
        "post_lock_gpt_verified": bool(first.post_lock_gpt_verified),
        "locked_volume_count": len(first.volume_paths),
    }
    first.close()
    if first.volume_unlock_errors:
        raise WindowsVHDXTransactionTestError(
            "Windows reported volume unlock errors: " + "; ".join(first.volume_unlock_errors)
        )
    if first.volume_lock_acquired or first.disk_handle_exclusive:
        raise WindowsVHDXTransactionTestError(
            "closing the VHDX backend did not release its exclusive handles"
        )

    reopened = WindowsVHDXDiskBackend(
        image_path,
        expected_size_bytes=expected_size_bytes,
    )
    reopen_passed = (
        reopened.volume_lock_acquired
        and reopened.volume_dismount_completed
        and reopened.disk_handle_exclusive
    )
    reopened.close()
    if not reopen_passed or reopened.volume_unlock_errors:
        raise WindowsVHDXTransactionTestError(
            "VHDX lock release/reopen verification failed"
        )
    if not all(first_snapshot.values()):
        raise WindowsVHDXTransactionTestError(
            "VHDX did not retain all required exclusive locks"
        )
    return {
        "open_file_handle_blocks_lock": True,
        "volume_lock_acquired": first_snapshot["volume_lock_acquired"],
        "volume_dismount_completed": first_snapshot["volume_dismount_completed"],
        "raw_disk_handle_exclusive": first_snapshot["raw_disk_handle_exclusive"],
        "post_lock_gpt_revalidation": first_snapshot["post_lock_gpt_verified"],
        "locked_volume_count": first_snapshot["locked_volume_count"],
        "unlock_reopen_verified": True,
        "drive_letter_and_directory_mounts_absent": True,
    }


def _layout_from_vhdx_backend(backend: WindowsVHDXDiskBackend) -> PartitionLayout:
    parsed = parse_gpt(
        backend,
        backend.logical_sector_size,
        backend.size_bytes,
    )
    if parsed is None:
        raise WindowsVHDXTransactionTestError("the VHDX GPT parser returned no result")
    metadata = parsed.get("metadata") or {}
    required = (
        "primary_header_crc_valid",
        "primary_entries_crc_valid",
        "backup_header_crc_valid",
        "backup_entries_crc_valid",
        "protective_mbr_valid",
        "copies_consistent",
        "geometry_verified",
    )
    failed = [name for name in required if metadata.get(name) is not True]
    if failed:
        raise WindowsVHDXTransactionTestError(
            "VHDX GPT preflight failed: " + ", ".join(failed)
        )

    disk = DiskIdentity(
        device_path=backend.device_path,
        model=backend.model,
        serial=backend.serial,
        size_bytes=backend.size_bytes,
        logical_sector_size=backend.logical_sector_size,
        physical_sector_size=backend.physical_sector_size,
        bus_type=backend.bus_type,
        platform="windows-vhdx-test",
    )
    partitions = [
        Partition(
            number=int(row.get("PartitionNumber") or index),
            start_bytes=int(row.get("Offset") or 0),
            size_bytes=int(row.get("Size") or 0),
            table_type=PartitionTableType.GPT,
            role=PartitionRole.DATA,
            type_id=str(row.get("PartitionTypeGuid") or ""),
            unique_id=str(row.get("PartitionUniqueGuid") or ""),
            name=str(row.get("PartitionName") or ""),
        )
        for index, row in enumerate(parsed.get("partitions") or [], start=1)
        if int(row.get("Size") or 0) > 0
    ]
    metadata_extents = [
        FreeExtent(int(item["start_bytes"]), int(item["size_bytes"]))
        for item in sorted(
            metadata.get("metadata_extents") or [],
            key=lambda item: (int(item["start_bytes"]), int(item["size_bytes"])),
        )
    ]
    layout = PartitionLayout(
        disk=disk,
        table_type=PartitionTableType.GPT,
        partitions=partitions,
        warnings=[str(item) for item in metadata.get("warnings") or []],
        source="raw-vhdx-gpt-parser",
        usable_start_bytes=int(metadata["usable_start_bytes"]),
        usable_end_bytes=int(metadata["usable_end_bytes"]),
        metadata_extents=metadata_extents,
        geometry_verified=True,
        max_partition_entries=int(metadata.get("entry_count") or 0) or None,
    )
    errors = layout.validate()
    if errors:
        raise WindowsVHDXTransactionTestError(
            "VHDX GPT layout model is invalid: " + "; ".join(errors)
        )
    if len(layout.partitions) != 1:
        raise WindowsVHDXTransactionTestError(
            "transaction integration requires exactly one disposable VHDX partition"
        )
    return layout


def _capture_test_backup(
    backend: WindowsVHDXDiskBackend,
    layout: PartitionLayout,
):
    backup = capture_partition_table_backup(layout, backend.read)
    expected_ranges = tuple(sorted(
        (item.start_bytes, item.size_bytes) for item in backup.extents
    ))
    if expected_ranges != backend.allowed_write_extents or len(expected_ranges) != 5:
        raise WindowsVHDXTransactionTestError(
            "captured backup ranges differ from the backend's five allowed GPT ranges"
        )
    return backup


def _damage_only_unused_pmbr_disk_signature(backend: WindowsVHDXDiskBackend) -> bytes:
    """Change one non-structural PMBR disk-signature byte to exercise restoration."""
    sector = backend.logical_sector_size
    original = backend.read(0, sector)
    if len(original) != sector or original[510:512] != b"\x55\xAA":
        raise WindowsVHDXTransactionTestError("VHDX protective MBR is not intact before fault injection")
    changed = bytearray(original)
    changed[440] ^= 0xA5
    backend.write_at(0, bytes(changed))
    backend.flush()
    if backend.read(0, sector) != bytes(changed):
        raise WindowsVHDXTransactionTestError("PMBR test mutation did not read back")
    return bytes(changed)


def _extent_image(backend: WindowsVHDXDiskBackend, backup) -> dict[tuple[int, int], bytes]:
    return {
        (item.start_bytes, item.size_bytes): backend.read(
            item.start_bytes, item.size_bytes
        )
        for item in backup.extents
    }


def _assert_extents_equal(
    backend: WindowsVHDXDiskBackend,
    expected: dict[tuple[int, int], bytes],
) -> None:
    for (start, size), data in expected.items():
        if backend.read(start, size) != data:
            raise WindowsVHDXTransactionTestError(
                f"GPT metadata preimage mismatch at byte offset {start}"
            )


def run_vhdx_gpt_transaction_integration(
    image_path: str | os.PathLike[str],
    *,
    expected_size_bytes: int,
    drive_letter: str,
    workspace: str | os.PathLike[str],
    on_write_phase_started: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Commit, rollback, and fresh-instance journal recovery on one disposable VHDX."""
    image = Path(image_path).resolve(strict=True)
    workspace_path = Path(workspace).resolve(strict=True)
    if image.parent != workspace_path:
        raise WindowsVHDXTransactionTestError("VHDX path is outside its generated private workspace")

    access_path_result = _remove_generated_volume_access_path(
        image,
        drive_letter=drive_letter,
        expected_size_bytes=expected_size_bytes,
    )
    raw_volume_paths = access_path_result.get("volume_paths") or []
    if isinstance(raw_volume_paths, str):
        raw_volume_paths = [raw_volume_paths]
    volume_paths = tuple(str(item).rstrip("\\") for item in raw_volume_paths)
    volume_locking_result = _verify_vhdx_volume_locking(
        image_path=image,
        expected_size_bytes=expected_size_bytes,
        volume_paths=volume_paths,
    )

    commit_result: dict[str, Any] = {}
    rollback_result: dict[str, Any] = {}
    recovery_result: dict[str, Any] = {}
    final_result: dict[str, Any] = {}

    baseline_backend = WindowsVHDXDiskBackend(
        image,
        expected_size_bytes=expected_size_bytes,
    )
    try:
        layout = _layout_from_vhdx_backend(baseline_backend)
        backup = _capture_test_backup(baseline_backend, layout)
        baseline = _extent_image(baseline_backend, backup)
        if any(len(data) != size for (_, size), data in baseline.items()):
            raise WindowsVHDXTransactionTestError("VHDX returned a short GPT preimage read")
        commit_journal = FileGPTJournalStore(workspace_path / "commit-journal.json")
        if on_write_phase_started is not None:
            on_write_phase_started()
        _damage_only_unused_pmbr_disk_signature(baseline_backend)
        committed = restore_gpt_backup_to_virtual_disk(
            backup,
            layout,
            baseline_backend,
            journal_store=commit_journal,
        )
        _assert_extents_equal(baseline_backend, baseline)
        if committed.status != JOURNAL_COMMITTED or not committed.passed:
            raise WindowsVHDXTransactionTestError(
                "VHDX GPT commit transaction did not commit: "
                + "; ".join(committed.blockers)
            )
        commit_result = {
            "status": committed.status,
            "written_extent_count": committed.written_extent_count,
            "rollback_extent_count": committed.rollback_extent_count,
            "write_order_bytes": list(committed.write_order_bytes),
            "checks": committed.checks,
            "journal_state": commit_journal.load().state,
            "virtual_disk_write_attempted": committed.virtual_disk_write_attempted,
            "raw_device_write_attempted": committed.raw_device_write_attempted,
            "physical_disk_write_attempted": committed.physical_disk_write_attempted,
            "baseline_restored": True,
        }
    finally:
        baseline_backend.close()

    rollback_backend = WindowsVHDXDiskBackend(
        image,
        expected_size_bytes=expected_size_bytes,
        fail_after_write_numbers={6},
    )
    try:
        _damage_only_unused_pmbr_disk_signature(rollback_backend)
        rollback_preimage = _extent_image(rollback_backend, backup)
        rollback_journal = FileGPTJournalStore(workspace_path / "rollback-journal.json")
        rolled_back = restore_gpt_backup_to_virtual_disk(
            backup,
            layout,
            rollback_backend,
            journal_store=rollback_journal,
        )
        _assert_extents_equal(rollback_backend, rollback_preimage)
        if rolled_back.status != JOURNAL_ROLLED_BACK:
            raise WindowsVHDXTransactionTestError(
                "injected VHDX write failure did not result in a verified rollback: "
                + "; ".join(rolled_back.blockers)
            )
        if not rolled_back.checks.get("rollback_verified"):
            raise WindowsVHDXTransactionTestError("VHDX rollback read-back verification failed")
        rollback_result = {
            "status": rolled_back.status,
            "journal_state": rollback_journal.load().state,
            "injected_post_write_failure_after_pmbr_write": True,
            "pre_transaction_image_restored": True,
            "rollback_extent_count": rolled_back.rollback_extent_count,
            "virtual_disk_write_attempted": rolled_back.virtual_disk_write_attempted,
            "raw_device_write_attempted": rolled_back.raw_device_write_attempted,
            "physical_disk_write_attempted": rolled_back.physical_disk_write_attempted,
        }
    finally:
        rollback_backend.close()

    recovery_backend = WindowsVHDXDiskBackend(
        image,
        expected_size_bytes=expected_size_bytes,
        fail_after_write_numbers={6},
        fail_on_write_numbers={7},
    )
    recovery_journal_path = workspace_path / "interrupted-journal.json"
    try:
        _damage_only_unused_pmbr_disk_signature(recovery_backend)
        interrupted_preimage = _extent_image(recovery_backend, backup)
        first_store = FileGPTJournalStore(recovery_journal_path)
        interrupted = restore_gpt_backup_to_virtual_disk(
            backup,
            layout,
            recovery_backend,
            journal_store=first_store,
        )
        if interrupted.status != JOURNAL_RECOVERY_REQUIRED:
            raise WindowsVHDXTransactionTestError(
                "injected rollback failure did not enter RECOVERY_REQUIRED: "
                + "; ".join(interrupted.blockers)
            )
        if first_store.load().state != JOURNAL_RECOVERY_REQUIRED:
            raise WindowsVHDXTransactionTestError("recovery-required journal state was not persisted")
        recovery_backend.close()

        # Recreate both objects to model a new application process loading its
        # on-disk journal and reopening the same still-attached disposable VHDX.
        restarted_backend = WindowsVHDXDiskBackend(
            image,
            expected_size_bytes=expected_size_bytes,
        )
        try:
            restarted_store = FileGPTJournalStore(recovery_journal_path)
            reloaded = restarted_store.load()
            if reloaded is None or reloaded.state != JOURNAL_RECOVERY_REQUIRED:
                raise WindowsVHDXTransactionTestError(
                    "fresh journal store did not reload RECOVERY_REQUIRED"
                )
            recovered = recover_interrupted_gpt_restore(
                restarted_backend,
                restarted_store,
            )
            _assert_extents_equal(restarted_backend, interrupted_preimage)
            if recovered.status != JOURNAL_ROLLED_BACK:
                raise WindowsVHDXTransactionTestError(
                    "fresh-instance VHDX journal recovery failed: "
                    + "; ".join(recovered.blockers)
                )
            if not recovered.checks.get("pre_transaction_image_restored"):
                raise WindowsVHDXTransactionTestError("journal recovery did not verify its preimage")

            final_store = FileGPTJournalStore(workspace_path / "final-restore-journal.json")
            finalized = restore_gpt_backup_to_virtual_disk(
                backup,
                layout,
                restarted_backend,
                journal_store=final_store,
            )
            _assert_extents_equal(restarted_backend, baseline)
            if finalized.status != JOURNAL_COMMITTED:
                raise WindowsVHDXTransactionTestError(
                    "final GPT metadata re-restore after recovery did not commit: "
                    + "; ".join(finalized.blockers)
                )
            recovery_result = {
                "status": interrupted.status,
                "journal_state_reloaded": reloaded.state,
                "recovery_status": recovered.status,
                "fresh_backend_and_journal_store": True,
                "recovery_preimage_verified": True,
                "injected_post_write_failure_after_pmbr_write": True,
                "injected_rollback_failure_on_pmbr": True,
                "virtual_disk_write_attempted": recovered.virtual_disk_write_attempted,
                "raw_device_write_attempted": recovered.raw_device_write_attempted,
                "physical_disk_write_attempted": recovered.physical_disk_write_attempted,
            }
            final_result = {
                "status": finalized.status,
                "journal_state": final_store.load().state,
                "baseline_gpt_restored": True,
                "checks": finalized.checks,
                "virtual_disk_write_attempted": finalized.virtual_disk_write_attempted,
                "raw_device_write_attempted": finalized.raw_device_write_attempted,
                "physical_disk_write_attempted": finalized.physical_disk_write_attempted,
            }
        finally:
            restarted_backend.close()
    finally:
        recovery_backend.close()

    return {
        "result": "PASS",
        "drive_letter_unmounted_before_raw_writes": True,
        "volume_access_path": access_path_result,
        "volume_locking": volume_locking_result,
        "backend": "WindowsVHDXDiskBackend",
        "allowed_write_extent_count": len(backup.extents),
        "allowed_write_extents": [
            {"start_bytes": item.start_bytes, "size_bytes": item.size_bytes}
            for item in backup.extents
        ],
        "commit": commit_result,
        "rollback": rollback_result,
        "interrupted_recovery": recovery_result,
        "final_restore": final_result,
        "physical_disk_write_attempted": False,
        "virtual_disk_write_attempted": True,
        "raw_device_write_attempted": True,
        "notes": [
            "A writable raw-device handle was opened only after Windows mapped the exact generated path to File Backed Virtual.",
            "Every write rechecked VHDX path, disk number, UniqueId, geometry, boot/system flags, and device-number IOCTL.",
            "Writes were restricted to the five parser-verified GPT metadata extents; no partition-data or file-system data range was writable.",
            "The temporary NTFS drive letter was removed before raw virtual-disk writes.",
            "Fresh backend and journal-store instances were used for interrupted recovery; this models application restart, not sudden power-loss certification.",
            "The host volume stores the disposable VHDX and journals as ordinary files.",
        ],
    }
