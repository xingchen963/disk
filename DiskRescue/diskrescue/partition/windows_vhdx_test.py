"""Opt-in Windows VHDX integration test.

A fresh temporary VHDX is created by DiskPart, attached, verified through
Get-DiskImage -> Get-Disk, initialized as GPT, formatted as NTFS, exercised
with a checksummed test file, parsed read-only, and detached/deleted.

This module never accepts a physical-disk number or an existing image path.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any

from ..disk_layout import _RawDisk
from .tables.gpt import parse_gpt
from .windows_vhdx_backend import _VOLUME_GUID_PATH

DEFAULT_SIZE_MIB = 128
MIN_SIZE_MIB = 64
MAX_SIZE_MIB = 512
PROTECTED_TEST_DISK_SERIAL = "BB3931010220"
ALLOWED_VHD_BUS = "filebackedvirtual"


class WindowsVHDXTestError(RuntimeError):
    """The disposable VHDX integration test could not continue safely."""


def _ps_quote(value: str) -> str:
    """Quote one literal PowerShell string."""
    return "'" + str(value).replace("'", "''") + "'"


def _validate_size_mib(value: int) -> int:
    size = int(value)
    if size < MIN_SIZE_MIB or size > MAX_SIZE_MIB:
        raise WindowsVHDXTestError(
            f"VHDX test size must be between {MIN_SIZE_MIB} and {MAX_SIZE_MIB} MiB"
        )
    return size


def _normalized(value: Any) -> str:
    return "".join(ch for ch in str(value or "").casefold() if ch.isalnum())


def _validate_host_volume(record: dict[str, Any]) -> None:
    drive = str(record.get("drive_letter") or "").rstrip(":").upper()
    if not drive:
        raise WindowsVHDXTestError("temporary VHDX workspace has no local drive letter")
    if int(record.get("drive_type") or 0) != 3:
        raise WindowsVHDXTestError("temporary VHDX workspace must be on a local fixed volume")
    filesystem = str(record.get("filesystem") or "").strip().casefold()
    if filesystem not in {"ntfs", "refs"}:
        raise WindowsVHDXTestError("temporary VHDX workspace requires NTFS or ReFS")
    serial = str(record.get("serial_number") or "").strip()
    bus_type = str(record.get("bus_type") or "").strip()
    if not bus_type:
        raise WindowsVHDXTestError("cannot verify the physical bus type of the VHDX workspace volume")
    if serial and serial.casefold() == PROTECTED_TEST_DISK_SERIAL.casefold():
        raise WindowsVHDXTestError(
            "temporary VHDX workspace is on the protected 3 TB USB test disk"
        )
    if bus_type.casefold() == "usb":
        raise WindowsVHDXTestError("temporary VHDX workspace cannot be hosted on a USB disk")


def _validate_attached_vhd_record(
    record: dict[str, Any],
    *,
    expected_path: str,
    expected_size_bytes: int,
) -> None:
    observed_path = os.path.normcase(os.path.abspath(str(record.get("image_path") or "")))
    wanted_path = os.path.normcase(os.path.abspath(expected_path))
    if observed_path != wanted_path:
        raise WindowsVHDXTestError("attached virtual disk image path does not match the newly created VHDX")
    if not bool(record.get("attached")):
        raise WindowsVHDXTestError("Windows does not report the test VHDX as attached")
    if _normalized(record.get("bus_type")) != ALLOWED_VHD_BUS:
        raise WindowsVHDXTestError(
            f"Windows disk bus is not File Backed Virtual: {record.get('bus_type')!r}"
        )
    if bool(record.get("is_boot")) or bool(record.get("is_system")):
        raise WindowsVHDXTestError("the attached VHDX was unexpectedly marked boot/system")
    if int(record.get("number", -1)) < 0:
        raise WindowsVHDXTestError("Windows returned an invalid VHDX disk number")
    if int(record.get("size_bytes") or 0) != int(expected_size_bytes):
        raise WindowsVHDXTestError("attached VHDX capacity does not match the requested test size")
    logical = int(record.get("logical_sector_size") or 0)
    physical = int(record.get("physical_sector_size") or 0)
    if logical < 512 or physical < logical or physical % logical:
        raise WindowsVHDXTestError("attached VHDX sector geometry is invalid")


def _run_hidden(
    command: list[str],
    *,
    timeout: int = 60,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    startupinfo = None
    creationflags = 0
    if os.name == "nt":
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
        creationflags = subprocess.CREATE_NO_WINDOW
    # Windows PowerShell and DiskPart write using the active OEM code page,
    # not necessarily UTF-8. Python 3.15 defaults to UTF-8 on Windows, which
    # can raise UnicodeDecodeError in subprocess reader threads. Decode with
    # the Windows OEM codec and replace malformed bytes in diagnostics.
    output_encoding = "oem" if os.name == "nt" else "utf-8"
    return subprocess.run(
        command,
        input=input_text,
        capture_output=True,
        text=True,
        encoding=output_encoding,
        errors="replace",
        timeout=timeout,
        check=False,
        startupinfo=startupinfo,
        creationflags=creationflags,
    )


def _run_powershell_json(command: str, *, timeout: int = 45) -> dict[str, Any] | list[Any]:
    proc = _run_hidden([
        "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive",
        "-ExecutionPolicy", "Bypass", "-Command",
        "$ErrorActionPreference = 'Stop'; " + command,
    ], timeout=timeout)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"PowerShell exit code {proc.returncode}"
        raise WindowsVHDXTestError(detail)
    output = (proc.stdout or "").strip().lstrip("\\ufeff")
    if not output:
        raise WindowsVHDXTestError(
            "PowerShell returned an empty JSON response; "
            f"stderr={proc.stderr.strip()[-1200:]!r}"
        )
    try:
        result = json.loads(output)
    except json.JSONDecodeError as exc:
        raise WindowsVHDXTestError(
            f"PowerShell JSON response is invalid: {exc}; "
            f"stdout={output[-1200:]!r}; stderr={proc.stderr.strip()[-1200:]!r}"
        ) from exc
    return result

def _run_powershell_json_file(
    command: str,
    output_path: Path,
    *,
    timeout: int = 45,
) -> dict[str, Any] | list[Any]:
    """Run PowerShell and read JSON from a file, avoiding redirected-console ambiguity."""
    output_path.unlink(missing_ok=True)
    try:
        proc = _run_hidden([
            "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-Command",
            "$ErrorActionPreference = 'Stop'; " + command,
        ], timeout=timeout)
        if proc.returncode != 0:
            detail = (
                proc.stderr.strip()
                or proc.stdout.strip()
                or f"PowerShell exit code {proc.returncode}"
            )
            raise WindowsVHDXTestError(detail)
        try:
            output = output_path.read_text(encoding="utf-8-sig").strip()
        except FileNotFoundError:
            output = ""
        if not output:
            raise WindowsVHDXTestError(
                "PowerShell did not write the expected JSON result file; "
                f"path={str(output_path)!r}; "
                f"stdout={proc.stdout.strip()[-1200:]!r}; "
                f"stderr={proc.stderr.strip()[-1200:]!r}"
            )
        try:
            return json.loads(output)
        except json.JSONDecodeError as exc:
            raise WindowsVHDXTestError(
                f"PowerShell JSON result file is invalid: {exc}; "
                f"path={str(output_path)!r}; content={output[-1200:]!r}"
            ) from exc
    finally:
        output_path.unlink(missing_ok=True)


def _run_powershell(command: str, *, timeout: int = 45) -> None:
    proc = _run_hidden([
        "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive",
        "-ExecutionPolicy", "Bypass", "-Command",
        "$ErrorActionPreference = 'Stop'; " + command,
    ], timeout=timeout)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"PowerShell exit code {proc.returncode}"
        raise WindowsVHDXTestError(detail)


def _is_admin() -> bool:
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def _host_volume_for_path(path: Path) -> dict[str, Any]:
    drive = path.drive.rstrip(":").upper()
    if len(drive) != 1 or not drive.isalpha():
        raise WindowsVHDXTestError("temporary directory is not on a drive-letter volume")
    command = (
        f"$letter = {_ps_quote(drive)}; "
        "$vol = Get-Volume -DriveLetter $letter -ErrorAction Stop; "
        "$partitions = @(Get-Partition -DriveLetter $letter -ErrorAction Stop); "
        "$disks = @($partitions | ForEach-Object { Get-Disk -Number $_.DiskNumber -ErrorAction Stop } | "
        "Sort-Object Number -Unique); "
        "if ($disks.Count -ne 1) { throw 'temporary volume does not map to exactly one disk' }; "
        "$disk = $disks[0]; "
        "$filter = \"DeviceID='\" + $letter + \":'\"; "
        "$logical = Get-CimInstance Win32_LogicalDisk -Filter $filter -ErrorAction Stop; "
        "[pscustomobject]@{ drive_letter = $letter; drive_type = [int]$logical.DriveType; "
        "filesystem = [string]$vol.FileSystem; serial_number = [string]$disk.SerialNumber; "
        "bus_type = [string]$disk.BusType; disk_number = [int]$disk.Number } "
        "| ConvertTo-Json -Compress"
    )
    record = _run_powershell_json(command)
    if not isinstance(record, dict):
        raise WindowsVHDXTestError("Windows returned an invalid temporary-volume identity")
    _validate_host_volume(record)
    return record


def _diskpart_create_attach(
    image_path: Path,
    script_path: Path,
    *,
    size_mib: int,
) -> str:
    escaped = str(image_path).replace('"', '""')
    commands = (
        f'create vdisk file="{escaped}" maximum={int(size_mib)} type=expandable\r\n'
        f'select vdisk file="{escaped}"\r\n'
        "attach vdisk\r\n"
        "exit\r\n"
    )
    script_path.write_text(commands, encoding="utf-8")
    proc = _run_hidden(["diskpart.exe", "/s", str(script_path)], timeout=120)
    output = "\n".join(part for part in (proc.stdout, proc.stderr) if part).strip()
    if proc.returncode != 0:
        raise WindowsVHDXTestError(
            f"DiskPart failed to create/attach the temporary VHDX (exit {proc.returncode}): {output}"
        )
    return output


def _get_attached_vhd_record(image_path: Path) -> dict[str, Any]:
    quoted = _ps_quote(str(image_path))
    command = (
        f"$image = Get-DiskImage -ImagePath {quoted} -ErrorAction Stop; "
        "if (-not $image.Attached) { throw 'temporary VHDX is not attached' }; "
        "$disks = @($image | Get-Disk -ErrorAction Stop); "
        "if ($disks.Count -ne 1) { throw 'VHDX does not map to exactly one Windows disk' }; "
        "$disk = $disks[0]; "
        "[pscustomobject]@{ image_path = [string]$image.ImagePath; "
        "attached = [bool]$image.Attached; number = [int]$disk.Number; "
        "bus_type = [string]$disk.BusType; size_bytes = [int64]$disk.Size; "
        "logical_sector_size = [int]$disk.LogicalSectorSize; "
        "physical_sector_size = [int]$disk.PhysicalSectorSize; "
        "is_boot = [bool]$disk.IsBoot; is_system = [bool]$disk.IsSystem; "
        "is_offline = [bool]$disk.IsOffline; is_read_only = [bool]$disk.IsReadOnly; "
        "unique_id = [string]$disk.UniqueId } | ConvertTo-Json -Compress"
    )
    record = _run_powershell_json(command)
    if not isinstance(record, dict):
        raise WindowsVHDXTestError("Windows returned an invalid VHDX disk identity")
    return record


def _initialize_and_format_vhd(
    record: dict[str, Any],
    image_path: Path,
    *,
    confirmed_temporary_automount_toggle: bool,
) -> dict[str, Any]:
    if not confirmed_temporary_automount_toggle:
        raise WindowsVHDXTestError(
            "temporary system-wide Windows automount change requires explicit opt-in "
            "(--confirm-temporary-system-automount-toggle)"
        )
    number = int(record["number"])
    image = _ps_quote(str(image_path))
    result_path = image_path.with_name("formatted-volume.json")
    result_path_quoted = _ps_quote(str(result_path))
    expected_unique_id = _ps_quote(str(record.get("unique_id") or ""))
    command = (
        f"$image = Get-DiskImage -ImagePath {image} -ErrorAction Stop; "
        "if (-not $image.Attached) { throw 'temporary VHDX is no longer attached' }; "
        "$disks = @($image | Get-Disk -ErrorAction Stop); "
        "if ($disks.Count -ne 1) { throw 'VHDX disk association is no longer unique' }; "
        "$disk = $disks[0]; "
        f"if ([int]$disk.Number -ne {number}) {{ throw 'VHDX disk number changed before initialization' }}; "
        "if ($disk.IsBoot -or $disk.IsSystem) { throw 'refusing to initialize a boot/system disk' }; "
        "if ([string]$disk.BusType -ne 'File Backed Virtual') { throw 'disk bus changed before initialization' }; "
        f"if ({expected_unique_id} -ne '' -and [string]$disk.UniqueId -ne {expected_unique_id}) "
        "{ throw 'VHDX unique ID changed before initialization' }; "
        "if ($disk.IsOffline) { Set-Disk -Number $disk.Number -IsOffline $false -ErrorAction Stop }; "
        "if ($disk.IsReadOnly) { Set-Disk -Number $disk.Number -IsReadOnly $false -ErrorAction Stop }; "
        f"Initialize-Disk -Number {number} -PartitionStyle GPT -ErrorAction Stop | Out-Null; "
        "$automountKey = 'HKLM:\\SYSTEM\\CurrentControlSet\\Services\\mountmgr'; "
        "$automountSettings = Get-ItemProperty -LiteralPath $automountKey -ErrorAction SilentlyContinue; "
        "$automountValue = if ($null -ne $automountSettings) { $automountSettings.NoAutoMount } else { $null }; "
        "# Missing NoAutoMount registry value means the Windows default: automount enabled. "
        "$automountInitiallyEnabled = ($null -eq $automountValue -or [int]$automountValue -eq 0); "
        "$automountDisabledByTest = $false; $automountRestored = -not $automountInitiallyEnabled; "
        "try { "
        "if ($automountInitiallyEnabled) { "
        "$automountDisabledByTest = $true; "
        "& (Join-Path $env:SystemRoot 'System32\\mountvol.exe') /N | Out-Null; "
        "if ($LASTEXITCODE -ne 0) { throw ('mountvol /N failed with exit code ' + $LASTEXITCODE) }; "
        "$disabledSettings = Get-ItemProperty -LiteralPath $automountKey -ErrorAction SilentlyContinue; "
        "$disabledValue = if ($null -ne $disabledSettings) { $disabledSettings.NoAutoMount } else { $null }; "
        "if ($null -eq $disabledValue -or [int]$disabledValue -eq 0) { throw 'Windows did not confirm that automount was disabled' }; "
        "}; "
        f"$partition = New-Partition -DiskNumber {number} -UseMaximumSize -ErrorAction Stop; "
        f"Set-Partition -DiskNumber {number} -PartitionNumber $partition.PartitionNumber -NoDefaultDriveLetter $true -ErrorAction Stop | Out-Null; "
        f"$partition = Get-Partition -DiskNumber {number} -PartitionNumber $partition.PartitionNumber -ErrorAction Stop; "
        "if (-not [bool]$partition.NoDefaultDriveLetter) { throw 'GPT no-default-drive-letter attribute was not set before formatting' }; "
        "if (-not [string]::IsNullOrWhiteSpace([string]$partition.DriveLetter)) { throw 'VHDX received a drive letter while automount was disabled' }; "
        "if ($automountDisabledByTest) { "
        "& (Join-Path $env:SystemRoot 'System32\\mountvol.exe') /E | Out-Null; "
        "if ($LASTEXITCODE -ne 0) { throw ('mountvol /E failed while restoring the original setting (exit ' + $LASTEXITCODE + ')') }; "
        "$restoredSettings = Get-ItemProperty -LiteralPath $automountKey -ErrorAction SilentlyContinue; "
        "$restoredValue = if ($null -ne $restoredSettings) { $restoredSettings.NoAutoMount } else { $null }; "
        "if ($null -ne $restoredValue -and [int]$restoredValue -ne 0) { throw 'Windows did not restore the original enabled automount state' }; "
        "$automountDisabledByTest = $false; $automountRestored = $true; "
        "}; "
        "$partition | Format-Volume -FileSystem NTFS -NewFileSystemLabel 'DiskRescueVHDTest' "
        "-AllocationUnitSize 4096 -Confirm:$false -Force -ErrorAction Stop | Out-Null; "
        f"$partition = Get-Partition -DiskNumber {number} -PartitionNumber $partition.PartitionNumber -ErrorAction Stop; "
        "if (-not [bool]$partition.NoDefaultDriveLetter) { throw 'GPT no-default-drive-letter attribute was lost during formatting' }; "
        "if (-not [string]::IsNullOrWhiteSpace([string]$partition.DriveLetter)) { throw 'VHDX received a drive letter after formatting' }; "
        "$volumes = @(Get-Volume -Partition $partition -ErrorAction Stop); "
        "if ($volumes.Count -ne 1) { throw 'formatted VHDX partition does not map to exactly one volume' }; "
        "$volume = $volumes[0]; $volumePath = ([string]$volume.Path).TrimEnd([char]92); "
        "if ([string]::IsNullOrWhiteSpace($volumePath) -or -not $volumePath.StartsWith('\\\\?\\Volume{')) { throw 'Windows did not return a valid volume GUID path for the VHDX partition' }; "
        "$otherPaths = @($partition.AccessPaths | Where-Object { -not [string]::IsNullOrWhiteSpace([string]$_) -and ([string]$_).TrimEnd([char]92) -ne $volumePath }); "
        "if ($otherPaths.Count -ne 0) { throw 'VHDX partition has a drive-letter or directory mount point' }; "
        "$formatted = [pscustomobject]@{ volume_path = $volumePath; no_default_drive_letter = [bool]$partition.NoDefaultDriveLetter; "
        "automount_initially_enabled = [bool]$automountInitiallyEnabled; "
        "automount_temporarily_disabled = [bool]($automountInitiallyEnabled); automount_restored = [bool]$automountRestored; "
        "partition_offset = [int64]$partition.Offset; partition_size = [int64]$partition.Size; "
        "filesystem = [string]$volume.FileSystem; label = [string]$volume.FileSystemLabel; "
        "partition_style = [string](Get-Disk -Number " + str(number) + ").PartitionStyle }; "
        f"$formattedJson = ConvertTo-Json -InputObject $formatted -Compress -Depth 8; "
        f"Set-Content -LiteralPath {result_path_quoted} -Value $formattedJson -Encoding UTF8 -NoNewline; "
        "} finally { "
        "if ($automountDisabledByTest) { "
        "& (Join-Path $env:SystemRoot 'System32\\mountvol.exe') /E | Out-Null; "
        "if ($LASTEXITCODE -ne 0) { throw 'CRITICAL: automatic mounting was left disabled; run mountvol /E from an elevated terminal' }; "
        "$restoreSettings = Get-ItemProperty -LiteralPath $automountKey -ErrorAction SilentlyContinue; "
        "$restoreCheck = if ($null -ne $restoreSettings) { $restoreSettings.NoAutoMount } else { $null }; "
        "if ($null -ne $restoreCheck -and [int]$restoreCheck -ne 0) { throw 'CRITICAL: automatic mounting restoration could not be verified; run mountvol /E from an elevated terminal' }; "
        "$automountDisabledByTest = $false; "
        "}; "
        "}"
    )
    result = _run_powershell_json_file(command, result_path)
    if not isinstance(result, dict):
        raise WindowsVHDXTestError(
            "Windows returned an invalid formatted-volume identity: "
            f"JSON type={type(result).__name__}, value={result!r}"
        )
    if str(result.get("filesystem") or "").casefold() != "ntfs":
        raise WindowsVHDXTestError("Windows did not report NTFS on the VHDX test volume")
    if str(result.get("partition_style") or "").casefold() != "gpt":
        raise WindowsVHDXTestError("Windows did not report GPT on the VHDX test disk")
    if result.get("no_default_drive_letter") is not True:
        raise WindowsVHDXTestError("Windows did not retain GPT no-default-drive-letter attribute after formatting")
    if result.get("automount_restored") is not True:
        raise WindowsVHDXTestError("Windows automount state was not restored after partition creation")
    volume_path = str(result.get("volume_path") or "").strip().rstrip("\\")
    if not _VOLUME_GUID_PATH.fullmatch(volume_path):
        raise WindowsVHDXTestError("Windows did not return a valid unmounted VHDX volume GUID path")
    result["volume_path"] = volume_path
    return result

def _verify_raw_gpt(record: dict[str, Any]) -> dict[str, Any]:
    from ..disk_layout import list_windows_disks

    number = int(record["number"])
    matches = [row for row in list_windows_disks() if int(row.get("Number", -1)) == number]
    if len(matches) != 1:
        raise WindowsVHDXTestError("VHDX disk disappeared or no longer has a unique disk number")
    current = matches[0]
    if (
        _normalized(current.get("BusType")) != ALLOWED_VHD_BUS
        or int(current.get("Size") or 0) != int(record["size_bytes"])
        or bool(current.get("IsBoot"))
        or bool(current.get("IsSystem"))
        or str(current.get("UniqueId") or "") != str(record.get("unique_id") or "")
    ):
        raise WindowsVHDXTestError("VHDX disk identity changed before raw GPT verification")

    raw = _RawDisk(number)
    try:
        if raw.handle is None:
            raise WindowsVHDXTestError(raw.error or "cannot open the attached VHDX for read-only GPT verification")
        parsed = parse_gpt(
            raw,
            int(current.get("LogicalSectorSize") or 512),
            int(current.get("Size") or 0),
        )
    finally:
        raw.close()

    if parsed is None:
        raise WindowsVHDXTestError("the attached VHDX does not contain a recognizable GPT")
    metadata = parsed.get("metadata") or {}
    checks = {
        "primary_header_crc32": bool(metadata.get("primary_header_crc_valid")),
        "primary_entry_array_crc32": bool(metadata.get("primary_entries_crc_valid")),
        "backup_header_crc32": bool(metadata.get("backup_header_crc_valid")),
        "backup_entry_array_crc32": bool(metadata.get("backup_entries_crc_valid")),
        "protective_mbr": bool(metadata.get("protective_mbr_valid")),
        "primary_backup_consistency": bool(metadata.get("copies_consistent")),
        "geometry_verified": bool(metadata.get("geometry_verified")),
        "partition_detected": len(parsed.get("partitions") or []) == 1,
    }
    failed = [name for name, passed in checks.items() if not passed]
    if failed:
        raise WindowsVHDXTestError("raw GPT verification failed: " + ", ".join(failed))
    return {
        "checks": checks,
        "partition_count": len(parsed.get("partitions") or []),
        "metadata_extent_count": len(metadata.get("metadata_extents") or []),
    }


def _exercise_volume_file_io(volume_path: str) -> dict[str, Any]:
    normalized = str(volume_path or "").strip().rstrip("\\")
    if not _VOLUME_GUID_PATH.fullmatch(normalized):
        raise WindowsVHDXTestError("invalid VHDX volume GUID path")
    root = Path(normalized + "\\")
    if not root.exists():
        raise WindowsVHDXTestError("VHDX volume GUID path is not accessible")
    file_path = root / f"DiskRescue-VHDX-IO-{uuid.uuid4().hex}.bin"
    payload = (b"DiskRescue VHDX integration test\n" + os.urandom(1024 * 1024))
    digest = hashlib.sha256(payload).hexdigest()
    try:
        with file_path.open("xb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        observed = hashlib.sha256(file_path.read_bytes()).hexdigest()
        if observed != digest:
            raise WindowsVHDXTestError("VHDX volume file read-back SHA-256 mismatch")
        return {
            "file_bytes": len(payload),
            "sha256": digest,
            "readback_verified": True,
        }
    finally:
        try:
            file_path.unlink(missing_ok=True)
        except OSError:
            pass

def _detach_vhdx(image_path: Path) -> None:
    quoted = _ps_quote(str(image_path))
    command = (
        f"$image = Get-DiskImage -ImagePath {quoted} -ErrorAction SilentlyContinue; "
        "if ($null -ne $image -and $image.Attached) { "
        f"Dismount-DiskImage -ImagePath {quoted} -ErrorAction Stop | Out-Null "
        "}; "
        f"$check = Get-DiskImage -ImagePath {quoted} -ErrorAction SilentlyContinue; "
        "if ($null -ne $check -and $check.Attached) { throw 'VHDX remains attached after dismount' }"
    )
    _run_powershell(command, timeout=90)


def run_windows_vhdx_integration_test(
    *,
    confirmed_vhdx_only: bool,
    confirmed_gpt_transaction_vhdx_only: bool = False,
    confirmed_temporary_automount_toggle: bool = False,
    size_mib: int = DEFAULT_SIZE_MIB,
) -> dict[str, Any]:
    """Create, transact on, and remove a newly-created disposable VHDX only."""
    if not confirmed_vhdx_only:
        raise WindowsVHDXTestError(
            "explicit opt-in required: pass --confirm-vhdx-only"
        )
    if not confirmed_gpt_transaction_vhdx_only:
        raise WindowsVHDXTestError(
            "explicit GPT transaction opt-in required: pass --confirm-gpt-transaction-vhdx-only"
        )
    if not confirmed_temporary_automount_toggle:
        raise WindowsVHDXTestError(
            "explicit system-wide automount-change opt-in required: pass "
            "--confirm-temporary-system-automount-toggle"
        )
    if os.name != "nt":
        raise WindowsVHDXTestError("Windows VHDX integration test is Windows-only")
    if not _is_admin():
        raise WindowsVHDXTestError("run this opt-in integration test from an elevated PowerShell window")
    size = _validate_size_mib(size_mib)
    system_root = os.environ.get("SystemRoot", "")
    if not system_root:
        raise WindowsVHDXTestError("Windows SystemRoot is unavailable; cannot choose a trusted VHDX workspace")
    workspace_root = (Path(system_root) / "Temp").resolve()
    workspace_root.mkdir(parents=True, exist_ok=True)
    host_record = _host_volume_for_path(workspace_root)
    if str(host_record.get("serial_number") or "").casefold() == PROTECTED_TEST_DISK_SERIAL.casefold():
        raise WindowsVHDXTestError("VHDX workspace is on the protected physical test disk")

    workspace = workspace_root / f"DiskRescue-VHDX-Test-{uuid.uuid4().hex}"
    workspace.mkdir(parents=False, exist_ok=False)
    image_path = workspace / "DiskRescue-Disposable.vhdx"
    script_path = workspace / "create-attach.txt"
    report: dict[str, Any] = {
        "result": "BLOCKED",
        "test_mode": "DISPOSABLE_VHDX_INTEGRATION",
        "vhdx_path": str(image_path),
        "requested_size_bytes": size * 1024 * 1024,
        "host_volume": host_record,
        "physical_test_disk_serial_excluded": PROTECTED_TEST_DISK_SERIAL,
        "raw_physical_disk_write_attempted": False,
        "host_vhdx_file_writes_expected": True,
        "checks": {},
        "cleanup": {"detached": False, "image_deleted": False},
    }
    attached = False
    primary_error = ""
    try:
        _diskpart_create_attach(image_path, script_path, size_mib=size)
        attached = True
        record = _get_attached_vhd_record(image_path)
        expected_size = size * 1024 * 1024
        _validate_attached_vhd_record(
            record,
            expected_path=str(image_path),
            expected_size_bytes=expected_size,
        )
        report["vhdx_disk"] = {
            key: record.get(key) for key in (
                "number", "bus_type", "size_bytes", "logical_sector_size",
                "physical_sector_size", "unique_id",
            )
        }
        formatted = _initialize_and_format_vhd(
            record,
            image_path,
            confirmed_temporary_automount_toggle=confirmed_temporary_automount_toggle,
        )
        report["formatted_volume"] = formatted
        file_io = _exercise_volume_file_io(formatted["volume_path"])
        report["file_io"] = file_io
        post_format_record = _get_attached_vhd_record(image_path)
        _validate_attached_vhd_record(
            post_format_record,
            expected_path=str(image_path),
            expected_size_bytes=expected_size,
        )
        raw_gpt = _verify_raw_gpt(post_format_record)
        report["raw_gpt"] = raw_gpt

        # Stage 5.9 verifies volume occupancy detection, volume locking, and an
        # exclusive raw-device handle before exercising the GPT transaction engine.
        from .windows_vhdx_transactions import run_vhdx_gpt_transaction_integration

        def _mark_gpt_write_phase_started() -> None:
            report["gpt_transactions_started"] = True

        report["gpt_transactions_invoked"] = True
        transactions = run_vhdx_gpt_transaction_integration(
            image_path,
            expected_size_bytes=expected_size,
            volume_path=formatted["volume_path"],
            workspace=workspace,
            on_write_phase_started=_mark_gpt_write_phase_started,
        )
        report["gpt_transactions"] = transactions
        report["checks"] = {
            "new_vhdx_created_and_attached": True,
            "exact_vhdx_identity_verified": True,
            "disk_is_file_backed_virtual": True,
            "not_boot_or_system_disk": True,
            "gpt_initialized_by_windows": True,
            "ntfs_volume_formatted": True,
            "vhdx_gpt_no_default_drive_letter": bool(formatted.get("no_default_drive_letter")),
            "temporary_system_automount_restored": bool(formatted.get("automount_restored")),
            "file_write_flush_readback_sha256": bool(file_io["readback_verified"]),
            **raw_gpt["checks"],
            "gpt_volume_open_handle_detection": transactions["volume_locking"]["open_file_handle_blocks_lock"],
            "gpt_volume_exclusive_lock": transactions["volume_locking"]["volume_lock_acquired"],
            "gpt_volume_dismount": transactions["volume_locking"]["volume_dismount_completed"],
            "gpt_raw_device_exclusive_handle": transactions["volume_locking"]["raw_disk_handle_exclusive"],
            "gpt_post_lock_gpt_revalidation": transactions["volume_locking"]["post_lock_gpt_revalidation"],
            "gpt_volume_unlock_and_reopen": transactions["volume_locking"]["unlock_reopen_verified"],
            "gpt_transaction_commit": transactions["commit"]["status"] == "COMMITTED",
            "gpt_transaction_rollback": transactions["rollback"]["status"] == "ROLLED_BACK",
            "gpt_interrupted_recovery": transactions["interrupted_recovery"]["recovery_status"] == "ROLLED_BACK",
            "gpt_final_restore": transactions["final_restore"]["status"] == "COMMITTED",
            "gpt_transaction_write_ranges_restricted": transactions["allowed_write_extent_count"] == 5,
        }
        if not all(report["checks"].values()):
            raise WindowsVHDXTestError("one or more VHDX integration checks failed")
        report["result"] = "PASS"
    except Exception as exc:
        primary_error = f"{type(exc).__name__}: {exc}"
        report["error"] = primary_error
    finally:
        try:
            if attached or image_path.exists():
                _detach_vhdx(image_path)
                attached = False
                report["cleanup"]["detached"] = True
            else:
                report["cleanup"]["detached"] = True
        except Exception as exc:
            report["cleanup"]["detach_error"] = f"{type(exc).__name__}: {exc}"
        if not attached and not report["cleanup"].get("detach_error"):
            try:
                transaction_started = bool(report.get("gpt_transactions_started"))
                transaction_passed = (
                    (report.get("gpt_transactions") or {}).get("result") == "PASS"
                )
                if transaction_started and not transaction_passed:
                    # The write phase was entered; preserve the image and WAL
                    # because a failed transaction may require manual recovery.
                    report["cleanup"]["retained_for_recovery"] = True
                    report["cleanup"]["retained_path"] = str(workspace)
                else:
                    if transaction_passed:
                        for journal_name in (
                            "commit-journal.json",
                            "rollback-journal.json",
                            "interrupted-journal.json",
                            "final-restore-journal.json",
                        ):
                            (workspace / journal_name).unlink(missing_ok=True)
                    image_path.unlink(missing_ok=True)
                    script_path.unlink(missing_ok=True)
                    workspace.rmdir()
                    report["cleanup"]["image_deleted"] = not image_path.exists()
            except OSError as exc:
                report["cleanup"]["delete_error"] = str(exc)

    report["notes"] = [
        "The host volume receives ordinary file-system writes for the new VHDX container and transaction journals.",
        "GPT initialization, NTFS formatting, file I/O, and GPT transaction tests target only the newly created File Backed Virtual disk.",
        "Before raw GPT writes, every discovered VHDX volume is locked with FSCTL_LOCK_VOLUME and dismounted; open files or active volume handles cause a hard failure.",
        "The writable VHDX raw-device handle is opened with zero share flags and held together with all volume locks through commit, rollback, and recovery; close releases locks and the integration test proves reopen.",
        "Writes remain restricted to the five GPT metadata extents verified by the production parser.",
        "The protected 3 TB USB disk is excluded by serial and USB-bus checks. No physical hardware disk is opened for writing.",
        "The test temporarily disables system-wide automount only when it was initially enabled, sets and verifies GPT NoDefaultDriveLetter, and restores the original effective automount state before formatting; a separate explicit opt-in is required.",
    ]
    if not report["cleanup"]["detached"]:
        report["result"] = "BLOCKED"
        report["raw_physical_disk_write_attempted"] = False
        report.setdefault(
            "error",
            primary_error or "VHDX cleanup could not confirm that the image was detached",
        )
    elif report["cleanup"].get("retained_for_recovery"):
        report["result"] = "BLOCKED"
        report.setdefault(
            "error",
            "VHDX and transaction journals were retained because Stage 5.8 did not complete; inspect the reported workspace before any manual cleanup",
        )
    elif not report["cleanup"]["image_deleted"]:
        report["result"] = "BLOCKED"
        report.setdefault(
            "error",
            "VHDX was detached but its temporary file could not be deleted; inspect the reported path",
        )
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Create a disposable VHDX and test GPT transaction commit/rollback/recovery; "
            "no physical-hardware disk target is accepted."
        )
    )
    parser.add_argument(
        "--confirm-vhdx-only",
        action="store_true",
        help="Confirm creation, GPT initialization, NTFS formatting and deletion of a new disposable VHDX only.",
    )
    parser.add_argument(
        "--confirm-gpt-transaction-vhdx-only",
        action="store_true",
        help="Separately confirm GPT metadata transaction writes, injected failures, rollback and recovery on that disposable VHDX only.",
    )
    parser.add_argument(
        "--confirm-temporary-system-automount-toggle",
        action="store_true",
        help="Separately authorize a brief system-wide Windows automount disable/restore while creating the disposable VHDX partition.",
    )
    parser.add_argument(
        "--size-mib",
        type=int,
        default=DEFAULT_SIZE_MIB,
        help=f"VHDX size in MiB ({MIN_SIZE_MIB}-{MAX_SIZE_MIB}; default {DEFAULT_SIZE_MIB}).",
    )
    args = parser.parse_args(argv)
    try:
        report = run_windows_vhdx_integration_test(
            confirmed_vhdx_only=args.confirm_vhdx_only,
            confirmed_gpt_transaction_vhdx_only=args.confirm_gpt_transaction_vhdx_only,
            confirmed_temporary_automount_toggle=args.confirm_temporary_system_automount_toggle,
            size_mib=args.size_mib,
        )
    except (WindowsVHDXTestError, OSError, ValueError, subprocess.SubprocessError) as exc:
        report = {
            "result": "BLOCKED",
            "test_mode": "DISPOSABLE_VHDX_INTEGRATION",
            "raw_physical_disk_write_attempted": False,
            "host_vhdx_file_writes_expected": False,
            "error": f"{type(exc).__name__}: {exc}",
        }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("result") == "PASS" else 2


if __name__ == "__main__":
    raise SystemExit(main())
