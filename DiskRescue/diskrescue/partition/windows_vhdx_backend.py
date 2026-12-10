"""Strict writer for newly-created, disposable Windows VHDX test disks only.

This module is deliberately not a general PhysicalDrive abstraction. Its only
accepted target is a VHDX created in DiskRescue's private SystemRoot\Temp
workspace and re-identified through Get-DiskImage on every write.
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import threading
from pathlib import Path
from ctypes import wintypes
from typing import Any

from .tables.gpt import parse_gpt


PROTECTED_TEST_DISK_SERIAL = "BB3931010220"
ALLOWED_VHD_BUS = "filebackedvirtual"
MIN_SIZE_BYTES = 64 * 1024 * 1024
MAX_SIZE_BYTES = 512 * 1024 * 1024
MAX_IO_BYTES = 8 * 1024 * 1024
IOCTL_STORAGE_GET_DEVICE_NUMBER = 0x002D1080
FSCTL_LOCK_VOLUME = 0x00090018
FSCTL_UNLOCK_VOLUME = 0x0009001C
FSCTL_DISMOUNT_VOLUME = 0x00090020
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x00000080
_VOLUME_GUID_PATH = re.compile(r"^\\\\\\?\\\\Volume\\{[0-9a-fA-F-]{36}\\}$", re.IGNORECASE)


class WindowsVHDXBackendError(RuntimeError):
    """The requested target is not a verified disposable VHDX test disk."""


def _normalized(value: Any) -> str:
    return "".join(ch for ch in str(value or "").casefold() if ch.isalnum())


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _run_powershell_json(command: str) -> dict[str, Any]:
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    proc = subprocess.run(
        [
            "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-Command",
            "$ErrorActionPreference = 'Stop'; " + command,
        ],
        capture_output=True,
        text=True,
        encoding="oem",
        errors="replace",
        timeout=30,
        check=False,
        startupinfo=startupinfo,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or (
            f"PowerShell exit code {proc.returncode}"
        )
        raise WindowsVHDXBackendError(detail)
    try:
        value = json.loads(proc.stdout or "null")
    except json.JSONDecodeError as exc:
        raise WindowsVHDXBackendError(
            f"Windows returned invalid VHDX identity JSON: {exc}"
        ) from exc
    if not isinstance(value, dict):
        raise WindowsVHDXBackendError("Windows returned no unique VHDX disk identity")
    return value


def _is_admin() -> bool:
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def _validate_private_vhdx_path(image_path: str | os.PathLike[str]) -> Path:
    if os.name != "nt":
        raise WindowsVHDXBackendError("the VHDX writer is Windows-only")
    if not _is_admin():
        raise WindowsVHDXBackendError("administrator privileges are required")
    system_root = os.environ.get("SystemRoot", "")
    if not system_root:
        raise WindowsVHDXBackendError("SystemRoot is unavailable")

    root = (Path(system_root) / "Temp").resolve()
    candidate_input = Path(image_path)
    if candidate_input.is_symlink():
        raise WindowsVHDXBackendError("symbolic-link VHDX paths are refused")
    try:
        candidate = candidate_input.resolve(strict=True)
    except OSError as exc:
        raise WindowsVHDXBackendError(f"new VHDX path cannot be resolved: {exc}") from exc

    expected_parent_pattern = r"DiskRescue-VHDX-Test-[0-9a-f]{32}"
    if (
        candidate.name.casefold() != "diskrescue-disposable.vhdx"
        or not re.fullmatch(expected_parent_pattern, candidate.parent.name, re.IGNORECASE)
        or os.path.normcase(str(candidate.parent.parent)) != os.path.normcase(str(root))
        or not candidate.is_file()
    ):
        raise WindowsVHDXBackendError(
            "writer accepts only DiskRescue's generated VHDX in SystemRoot\\Temp"
        )
    return candidate


def _host_volume_identity(path: Path) -> dict[str, Any]:
    drive = path.drive.rstrip(":").upper()
    if len(drive) != 1 or not drive.isalpha():
        raise WindowsVHDXBackendError("VHDX host volume has no local drive letter")
    letter = _ps_quote(drive)
    command = (
        f"$letter = {letter}; "
        "$volume = Get-Volume -DriveLetter $letter -ErrorAction Stop; "
        "$parts = @(Get-Partition -DriveLetter $letter -ErrorAction Stop); "
        "$disks = @($parts | ForEach-Object { Get-Disk -Number $_.DiskNumber -ErrorAction Stop } | "
        "Sort-Object Number -Unique); "
        "if ($disks.Count -ne 1) { throw 'VHDX host volume does not map to one disk' }; "
        "$disk = $disks[0]; "
        "$filter = \"DeviceID='\" + $letter + \":'\"; "
        "$logical = Get-CimInstance Win32_LogicalDisk -Filter $filter -ErrorAction Stop; "
        "[pscustomobject]@{ drive_letter=$letter; drive_type=[int]$logical.DriveType; "
        "filesystem=[string]$volume.FileSystem; serial_number=[string]$disk.SerialNumber; "
        "bus_type=[string]$disk.BusType } | ConvertTo-Json -Compress"
    )
    record = _run_powershell_json(command)
    if int(record.get("drive_type") or 0) != 3:
        raise WindowsVHDXBackendError("VHDX host must be on a local fixed volume")
    if str(record.get("filesystem") or "").casefold() not in {"ntfs", "refs"}:
        raise WindowsVHDXBackendError("VHDX host must use NTFS or ReFS")
    serial = str(record.get("serial_number") or "").strip()
    if serial and serial.casefold() == PROTECTED_TEST_DISK_SERIAL.casefold():
        raise WindowsVHDXBackendError("VHDX host is the protected 3 TB USB test disk")
    if str(record.get("bus_type") or "").casefold() == "usb":
        raise WindowsVHDXBackendError("VHDX host cannot be a USB disk")
    if not str(record.get("bus_type") or "").strip():
        raise WindowsVHDXBackendError("VHDX host disk bus type cannot be verified")
    return record


def _query_attached_vhd(image_path: Path) -> dict[str, Any]:
    quoted = _ps_quote(str(image_path))
    command = (
        f"$image = Get-DiskImage -ImagePath {quoted} -ErrorAction Stop; "
        "if (-not $image.Attached) { throw 'the generated VHDX is not attached' }; "
        "$disks = @($image | Get-Disk -ErrorAction Stop); "
        "if ($disks.Count -ne 1) { throw 'VHDX does not map to exactly one disk' }; "
        "$disk = $disks[0]; "
        "[pscustomobject]@{ image_path=[string]$image.ImagePath; "
        "attached=[bool]$image.Attached; number=[int]$disk.Number; "
        "bus_type=[string]$disk.BusType; size_bytes=[int64]$disk.Size; "
        "logical_sector_size=[int]$disk.LogicalSectorSize; "
        "physical_sector_size=[int]$disk.PhysicalSectorSize; "
        "is_boot=[bool]$disk.IsBoot; is_system=[bool]$disk.IsSystem; "
        "is_offline=[bool]$disk.IsOffline; is_read_only=[bool]$disk.IsReadOnly; "
        "unique_id=[string]$disk.UniqueId; serial_number=[string]$disk.SerialNumber; "
        "model=[string]$disk.FriendlyName } | ConvertTo-Json -Compress"
    )
    return _run_powershell_json(command)


def _query_vhdx_volume_paths(
    image_path: Path,
    *,
    expected_disk_number: int,
) -> tuple[str, ...]:
    """Resolve every volume GUID path belonging to the exact generated VHDX.

    Drive-letter and directory mount paths are rejected. A volume GUID path is
    stable across drive-letter removal and is the only accepted lock target.
    """
    quoted = _ps_quote(str(image_path))
    command = (
        f"$image = Get-DiskImage -ImagePath {quoted} -ErrorAction Stop; "
        "if (-not $image.Attached) { throw 'generated VHDX is no longer attached' }; "
        "$disks = @($image | Get-Disk -ErrorAction Stop); "
        "if ($disks.Count -ne 1) { throw 'generated VHDX does not map to one disk' }; "
        "$disk = $disks[0]; "
        f"if ([int]$disk.Number -ne {int(expected_disk_number)}) {{ throw 'VHDX disk number changed before volume locking' }}; "
        "if ([string]$disk.BusType -ne 'File Backed Virtual') { throw 'volume lock target is not File Backed Virtual' }; "
        "if ($disk.IsBoot -or $disk.IsSystem) { throw 'refusing volume lock on a boot/system disk' }; "
        "$parts = @(Get-Partition -DiskNumber $disk.Number -ErrorAction Stop); "
        "$volumePaths = @(); $mountedPaths = @(); "
        "foreach ($partition in $parts) { "
        "  foreach ($accessPath in @($partition.AccessPaths)) { "
        "    if (-not [string]::IsNullOrWhiteSpace([string]$accessPath)) { "
        r"      if ([string]$accessPath -match '^\\\\\?\\Volume\{[0-9a-fA-F-]{36}\}\\    _fields_ = [
        ("DeviceType", wintypes.DWORD),
        ("DeviceNumber", wintypes.DWORD),
        ("PartitionNumber", wintypes.DWORD),
    ]


class WindowsVHDXDiskBackend:
    """Sector I/O limited to the five GPT metadata ranges of one generated VHDX.

    The backend opens a Windows raw disk device only after Windows has resolved
    the exact generated VHDX path to one File Backed Virtual disk. It rechecks
    that mapping and the device number before every write. No caller-supplied
    disk number or existing VHDX path is accepted.
    """

    def __init__(
        self,
        image_path: str | os.PathLike[str],
        *,
        expected_size_bytes: int,
        fail_on_write_numbers: tuple[int, ...] | set[int] = (),
        fail_after_write_numbers: tuple[int, ...] | set[int] = (),
    ) -> None:
        self.image_path = _validate_private_vhdx_path(image_path)
        self.expected_size_bytes = int(expected_size_bytes)
        if not MIN_SIZE_BYTES <= self.expected_size_bytes <= MAX_SIZE_BYTES:
            raise WindowsVHDXBackendError("VHDX capacity is outside the 64-512 MiB test range")
        _host_volume_identity(self.image_path.parent)

        self._record = _query_attached_vhd(self.image_path)
        self._validate_record(self._record)
        self.disk_number = int(self._record["number"])
        self.device_path = f"\\\\.\\PhysicalDrive{self.disk_number}"
        self.model = str(self._record.get("model") or "Microsoft Virtual Disk").strip()
        self.unique_id = str(self._record.get("unique_id") or "").strip()
        self.serial = (
            str(self._record.get("serial_number") or "").strip()
            or self.unique_id
        )
        if not self.unique_id or not self.serial:
            raise WindowsVHDXBackendError("VHDX must expose a stable UniqueId")
        if self.serial.casefold() == PROTECTED_TEST_DISK_SERIAL.casefold():
            raise WindowsVHDXBackendError("VHDX identity matches the protected physical test disk")

        self.size_bytes = int(self._record["size_bytes"])
        self.logical_sector_size = int(self._record["logical_sector_size"])
        self.physical_sector_size = int(self._record["physical_sector_size"])
        self.bus_type = str(self._record.get("bus_type") or "")
        self.physical_disk_write_attempted = False
        self.virtual_disk_write_attempted = False
        self.raw_device_write_attempted = False
        self.write_log: list[tuple[int, int]] = []
        self.flush_count = 0
        self.fail_on_write_numbers = {int(item) for item in fail_on_write_numbers}
        self.fail_after_write_numbers = {
            int(item) for item in fail_after_write_numbers
        }
        self._write_attempts = 0
        self._handle = None
        self._kernel32 = None
        self._volume_lock_handles: list[tuple[str, int]] = []
        self.volume_paths: tuple[str, ...] = ()
        self.volume_lock_acquired = False
        self.disk_handle_exclusive = False
        self.volume_unlock_errors: list[str] = []
        self.transaction_lock = threading.RLock()
        self.allowed_write_extents: tuple[tuple[int, int], ...] = ()

        self._initialize_kernel32()
        self._open(writable=False)
        try:
            self._verify_os_device_number()
            parsed = parse_gpt(
                self,
                self.logical_sector_size,
                self.size_bytes,
            )
            if parsed is None:
                raise WindowsVHDXBackendError("generated VHDX has no recognizable GPT")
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
            failed = [key for key in required if metadata.get(key) is not True]
            if failed:
                raise WindowsVHDXBackendError(
                    "VHDX GPT is not transaction-safe: " + ", ".join(failed)
                )
            extents = tuple(sorted(
                (
                    int(item["start_bytes"]),
                    int(item["size_bytes"]),
                )
                for item in metadata.get("metadata_extents") or []
            ))
            if len(extents) != 5 or (0, self.logical_sector_size) not in extents:
                raise WindowsVHDXBackendError(
                    "VHDX GPT does not expose the expected five metadata extents"
                )
            previous_end = -1
            for start, size in extents:
                if (
                    start < 0 or size <= 0
                    or start % self.logical_sector_size
                    or size % self.logical_sector_size
                    or start + size > self.size_bytes
                    or start < previous_end
                ):
                    raise WindowsVHDXBackendError("VHDX GPT metadata ranges are invalid")
                previous_end = start + size
            self.allowed_write_extents = extents
        finally:
            self.close()

        try:
            self.volume_paths = _query_vhdx_volume_paths(
                self.image_path,
                expected_disk_number=self.disk_number,
            )
            self._acquire_volume_locks()
            self._open(writable=True)
            self._assert_live_identity()
            self._verify_os_device_number()
        except Exception:
            self.close()
            raise

    def _validate_record(self, record: dict[str, Any]) -> None:
        observed_path = os.path.normcase(os.path.abspath(str(record.get("image_path") or "")))
        wanted_path = os.path.normcase(os.path.abspath(str(self.image_path)))
        if observed_path != wanted_path or not bool(record.get("attached")):
            raise WindowsVHDXBackendError("Windows VHDX path/attachment identity did not match")
        if _normalized(record.get("bus_type")) != ALLOWED_VHD_BUS:
            raise WindowsVHDXBackendError("refusing a disk that is not File Backed Virtual")
        if bool(record.get("is_boot")) or bool(record.get("is_system")):
            raise WindowsVHDXBackendError("refusing a boot or system disk")
        if int(record.get("number", -1)) < 0:
            raise WindowsVHDXBackendError("Windows returned an invalid VHDX disk number")
        if int(record.get("size_bytes") or 0) != self.expected_size_bytes:
            raise WindowsVHDXBackendError("Windows VHDX capacity differs from the requested size")
        logical = int(record.get("logical_sector_size") or 0)
        physical = int(record.get("physical_sector_size") or 0)
        if logical < 512 or physical < logical or physical % logical:
            raise WindowsVHDXBackendError("Windows VHDX sector geometry is invalid")
        unique_id = str(record.get("unique_id") or "").strip()
        serial = str(record.get("serial_number") or "").strip()
        if not unique_id:
            raise WindowsVHDXBackendError("Windows did not provide a stable VHDX UniqueId")
        if serial and serial.casefold() == PROTECTED_TEST_DISK_SERIAL.casefold():
            raise WindowsVHDXBackendError("VHDX serial matches the protected physical test disk")

    def _initialize_kernel32(self) -> None:
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
            wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        self._kernel32.CreateFileW.restype = ctypes.c_void_p
        self._kernel32.SetFilePointerEx.argtypes = [
            ctypes.c_void_p, ctypes.c_longlong,
            ctypes.POINTER(ctypes.c_longlong), wintypes.DWORD,
        ]
        self._kernel32.SetFilePointerEx.restype = wintypes.BOOL
        self._kernel32.ReadFile.argtypes = [
            ctypes.c_void_p, wintypes.LPVOID, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
        ]
        self._kernel32.ReadFile.restype = wintypes.BOOL
        self._kernel32.WriteFile.argtypes = [
            ctypes.c_void_p, wintypes.LPCVOID, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
        ]
        self._kernel32.WriteFile.restype = wintypes.BOOL
        self._kernel32.FlushFileBuffers.argtypes = [ctypes.c_void_p]
        self._kernel32.FlushFileBuffers.restype = wintypes.BOOL
        self._kernel32.DeviceIoControl.argtypes = [
            ctypes.c_void_p, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
            wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        ]
        self._kernel32.DeviceIoControl.restype = wintypes.BOOL
        self._kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        self._kernel32.CloseHandle.restype = wintypes.BOOL

    def _acquire_volume_locks(self) -> None:
        if not self.volume_paths:
            raise WindowsVHDXBackendError("VHDX has no volumes to lock; refusing raw GPT writes")

        # Open and lock every volume before dismounting any of them. A successful
        # FSCTL_LOCK_VOLUME proves there are no remaining open files on that volume.
        for path in self.volume_paths:
            handle = self._kernel32.CreateFileW(
                path,
                GENERIC_READ | GENERIC_WRITE,
                FILE_SHARE_READ | FILE_SHARE_WRITE,
                None,
                OPEN_EXISTING,
                FILE_ATTRIBUTE_NORMAL,
                None,
            )
            invalid = ctypes.c_void_p(-1).value
            if handle == invalid:
                code = ctypes.get_last_error()
                raise WindowsVHDXBackendError(
                    f"cannot open VHDX volume handle for exclusive lock "
                    f"(Windows error {code}); refusing raw GPT writes"
                )
            returned = wintypes.DWORD(0)
            if not self._kernel32.DeviceIoControl(
                handle, FSCTL_LOCK_VOLUME, None, 0, None, 0,
                ctypes.byref(returned), None,
            ):
                code = ctypes.get_last_error()
                self._kernel32.CloseHandle(handle)
                raise WindowsVHDXBackendError(
                    f"cannot lock VHDX volume: open files or active handles remain "
                    f"(Windows error {code}); refusing raw GPT writes"
                )
            self._volume_lock_handles.append((path, handle))

        # Dismount only after all discoverable volumes are locked. The lock is
        # retained until close(), including throughout commit/rollback/recovery.
        for path, handle in self._volume_lock_handles:
            returned = wintypes.DWORD(0)
            if not self._kernel32.DeviceIoControl(
                handle, FSCTL_DISMOUNT_VOLUME, None, 0, None, 0,
                ctypes.byref(returned), None,
            ):
                code = ctypes.get_last_error()
                raise WindowsVHDXBackendError(
                    f"cannot dismount locked VHDX volume {path} "
                    f"(Windows error {code}); refusing raw GPT writes"
                )
        self.volume_lock_acquired = True

    def _open(self, *, writable: bool) -> None:
        access = GENERIC_READ | (GENERIC_WRITE if writable else 0)
        # The writable raw-disk handle is exclusive: share mode zero. Any
        # competing disk handle causes the operation to fail closed.
        share_mode = 0 if writable else FILE_SHARE_READ | FILE_SHARE_WRITE
        handle = self._kernel32.CreateFileW(
            self.device_path,
            access,
            share_mode,
            None,
            OPEN_EXISTING,
            FILE_ATTRIBUTE_NORMAL,
            None,
        )
        invalid = ctypes.c_void_p(-1).value
        if handle == invalid:
            code = ctypes.get_last_error()
            mode = "read/write exclusively" if writable else "read-only"
            raise WindowsVHDXBackendError(
                f"cannot open the verified VHDX device {mode} "
                f"(Windows error {code}); refusing shared-write fallback"
            )
        self._handle = handle
        if writable:
            self.disk_handle_exclusive = True

    def _verify_os_device_number(self) -> None:
        if self._handle is None:
            raise WindowsVHDXBackendError("VHDX device handle is closed")
        observed = _StorageDeviceNumber()
        returned = wintypes.DWORD(0)
        ok = self._kernel32.DeviceIoControl(
            self._handle,
            IOCTL_STORAGE_GET_DEVICE_NUMBER,
            None,
            0,
            ctypes.byref(observed),
            ctypes.sizeof(observed),
            ctypes.byref(returned),
            None,
        )
        if not ok:
            raise WindowsVHDXBackendError(
                f"cannot verify the opened VHDX device number (Windows error {ctypes.get_last_error()})"
            )
        if int(observed.DeviceNumber) != self.disk_number:
            raise WindowsVHDXBackendError(
                "opened raw device number no longer maps to the verified VHDX"
            )

    def _assert_live_identity(self) -> None:
        if not self.volume_lock_acquired or not self._volume_lock_handles:
            raise WindowsVHDXBackendError("VHDX volumes are not exclusively locked; refusing raw I/O")
        if not self.disk_handle_exclusive:
            raise WindowsVHDXBackendError("VHDX raw disk handle is not exclusive; refusing raw I/O")
        current = _query_attached_vhd(self.image_path)
        self._validate_record(current)
        expected = (
            self.disk_number,
            self.unique_id.casefold(),
            self.serial.casefold(),
            self.model.casefold(),
            self.size_bytes,
            self.logical_sector_size,
            self.physical_sector_size,
        )
        observed = (
            int(current.get("number", -1)),
            str(current.get("unique_id") or "").strip().casefold(),
            (
                str(current.get("serial_number") or "").strip()
                or str(current.get("unique_id") or "").strip()
            ).casefold(),
            str(current.get("model") or "Microsoft Virtual Disk").strip().casefold(),
            int(current.get("size_bytes") or 0),
            int(current.get("logical_sector_size") or 0),
            int(current.get("physical_sector_size") or 0),
        )
        if observed != expected:
            raise WindowsVHDXBackendError("live VHDX identity changed; refusing raw device write")
        self._verify_os_device_number()

    def read(self, offset: int, length: int) -> bytes:
        if self._handle is None:
            return b""
        start = int(offset)
        count = int(length)
        if count <= 0 or count > MAX_IO_BYTES or start < 0 or start + count > self.size_bytes:
            return b""
        position = ctypes.c_longlong()
        if not self._kernel32.SetFilePointerEx(
            self._handle, ctypes.c_longlong(start), ctypes.byref(position), 0
        ):
            raise WindowsVHDXBackendError(
                f"VHDX read seek failed (Windows error {ctypes.get_last_error()})"
            )
        buffer = ctypes.create_string_buffer(count)
        received = wintypes.DWORD(0)
        if not self._kernel32.ReadFile(
            self._handle, buffer, count, ctypes.byref(received), None
        ):
            raise WindowsVHDXBackendError(
                f"VHDX read failed (Windows error {ctypes.get_last_error()})"
            )
        return buffer.raw[:received.value]

    def write_at(self, offset: int, data: bytes) -> None:
        start = int(offset)
        payload = bytes(data)
        if not payload or len(payload) > MAX_IO_BYTES:
            raise WindowsVHDXBackendError("VHDX metadata write size is empty or too large")
        if (
            start < 0 or start + len(payload) > self.size_bytes
            or start % self.logical_sector_size
            or len(payload) % self.logical_sector_size
        ):
            raise WindowsVHDXBackendError("VHDX metadata write is outside bounds or not sector-aligned")
        if (start, len(payload)) not in self.allowed_write_extents:
            raise WindowsVHDXBackendError(
                "VHDX writer permits only the five parser-verified GPT metadata extents"
            )

        with self.transaction_lock:
            self._write_attempts += 1
            self.write_log.append((start, len(payload)))
            if self._write_attempts in self.fail_on_write_numbers:
                raise OSError(f"injected disposable-VHDX write failure #{self._write_attempts}")
            self._assert_live_identity()
            if self._handle is None:
                raise WindowsVHDXBackendError("VHDX device handle is closed")
            position = ctypes.c_longlong()
            if not self._kernel32.SetFilePointerEx(
                self._handle, ctypes.c_longlong(start), ctypes.byref(position), 0
            ):
                raise WindowsVHDXBackendError(
                    f"VHDX write seek failed (Windows error {ctypes.get_last_error()})"
                )
            buffer = ctypes.create_string_buffer(payload)
            written = wintypes.DWORD(0)
            self.virtual_disk_write_attempted = True
            self.raw_device_write_attempted = True
            if not self._kernel32.WriteFile(
                self._handle, buffer, len(payload), ctypes.byref(written), None
            ):
                raise WindowsVHDXBackendError(
                    f"VHDX metadata write failed (Windows error {ctypes.get_last_error()})"
                )
            if int(written.value) != len(payload):
                raise WindowsVHDXBackendError(
                    f"short VHDX metadata write: expected {len(payload)}, got {written.value}"
                )
            # Model an uncertain completion: Windows accepted the full write,
            # but the caller receives an error before transaction read-back.
            # The transaction must assume the extent changed and roll it back.
            if self._write_attempts in self.fail_after_write_numbers:
                raise OSError(
                    f"injected post-write VHDX failure #{self._write_attempts}"
                )

    def flush(self) -> None:
        if self._handle is None:
            raise WindowsVHDXBackendError("cannot flush a closed VHDX device handle")
        if not self._kernel32.FlushFileBuffers(self._handle):
            raise WindowsVHDXBackendError(
                f"VHDX device flush failed (Windows error {ctypes.get_last_error()})"
            )
        self.flush_count += 1

    def close(self) -> None:
        if self._handle is not None and self._kernel32 is not None:
            self._kernel32.CloseHandle(self._handle)
            self._handle = None
        self.disk_handle_exclusive = False

        if self._kernel32 is not None:
            for path, handle in reversed(self._volume_lock_handles):
                returned = wintypes.DWORD(0)
                try:
                    unlocked = self._kernel32.DeviceIoControl(
                        handle, FSCTL_UNLOCK_VOLUME, None, 0, None, 0,
                        ctypes.byref(returned), None,
                    )
                    if not unlocked:
                        self.volume_unlock_errors.append(
                            f"{path}: Windows error {ctypes.get_last_error()}"
                        )
                finally:
                    # Closing the lock handle is the final release mechanism,
                    # including when FSCTL_UNLOCK_VOLUME reports an error.
                    self._kernel32.CloseHandle(handle)
        self._volume_lock_handles.clear()
        self.volume_lock_acquired = False

    def __enter__(self) -> "WindowsVHDXDiskBackend":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()
) { $volumePaths += [string]$accessPath } "
        "      else { $mountedPaths += [string]$accessPath } "
        "    } "
        "  } "
        "}; "
        "if ($mountedPaths.Count -gt 0) { throw 'VHDX partition still has a drive-letter or directory mount point' }; "
        "if ($volumePaths.Count -eq 0) { throw 'VHDX has no discoverable volume GUID path to lock' }; "
        "$volumePaths = @($volumePaths | ForEach-Object { ([string]$_).TrimEnd('\\') } | Sort-Object -Unique); "
        "[pscustomobject]@{ disk_number=[int]$disk.Number; partition_count=[int]$parts.Count; "
        "volume_paths=@($volumePaths) } | ConvertTo-Json -Compress"
    )
    record = _run_powershell_json(command)
    if int(record.get("disk_number", -1)) != int(expected_disk_number):
        raise WindowsVHDXBackendError("volume paths no longer map to the verified VHDX disk")
    raw_paths = record.get("volume_paths") or []
    if isinstance(raw_paths, str):
        raw_paths = [raw_paths]
    paths = tuple(sorted({str(item).strip() for item in raw_paths if str(item).strip()}))
    if not paths:
        raise WindowsVHDXBackendError("VHDX exposes no lockable volume GUID paths")
    invalid = [item for item in paths if not _VOLUME_GUID_PATH.fullmatch(item)]
    if invalid:
        raise WindowsVHDXBackendError("Windows returned an invalid VHDX volume GUID path")
    return paths


class _StorageDeviceNumber(ctypes.Structure):
    _fields_ = [
        ("DeviceType", wintypes.DWORD),
        ("DeviceNumber", wintypes.DWORD),
        ("PartitionNumber", wintypes.DWORD),
    ]


class WindowsVHDXDiskBackend:
    """Sector I/O limited to the five GPT metadata ranges of one generated VHDX.

    The backend opens a Windows raw disk device only after Windows has resolved
    the exact generated VHDX path to one File Backed Virtual disk. It rechecks
    that mapping and the device number before every write. No caller-supplied
    disk number or existing VHDX path is accepted.
    """

    def __init__(
        self,
        image_path: str | os.PathLike[str],
        *,
        expected_size_bytes: int,
        fail_on_write_numbers: tuple[int, ...] | set[int] = (),
        fail_after_write_numbers: tuple[int, ...] | set[int] = (),
    ) -> None:
        self.image_path = _validate_private_vhdx_path(image_path)
        self.expected_size_bytes = int(expected_size_bytes)
        if not MIN_SIZE_BYTES <= self.expected_size_bytes <= MAX_SIZE_BYTES:
            raise WindowsVHDXBackendError("VHDX capacity is outside the 64-512 MiB test range")
        _host_volume_identity(self.image_path.parent)

        self._record = _query_attached_vhd(self.image_path)
        self._validate_record(self._record)
        self.disk_number = int(self._record["number"])
        self.device_path = f"\\\\.\\PhysicalDrive{self.disk_number}"
        self.model = str(self._record.get("model") or "Microsoft Virtual Disk").strip()
        self.unique_id = str(self._record.get("unique_id") or "").strip()
        self.serial = (
            str(self._record.get("serial_number") or "").strip()
            or self.unique_id
        )
        if not self.unique_id or not self.serial:
            raise WindowsVHDXBackendError("VHDX must expose a stable UniqueId")
        if self.serial.casefold() == PROTECTED_TEST_DISK_SERIAL.casefold():
            raise WindowsVHDXBackendError("VHDX identity matches the protected physical test disk")

        self.size_bytes = int(self._record["size_bytes"])
        self.logical_sector_size = int(self._record["logical_sector_size"])
        self.physical_sector_size = int(self._record["physical_sector_size"])
        self.bus_type = str(self._record.get("bus_type") or "")
        self.physical_disk_write_attempted = False
        self.virtual_disk_write_attempted = False
        self.raw_device_write_attempted = False
        self.write_log: list[tuple[int, int]] = []
        self.flush_count = 0
        self.fail_on_write_numbers = {int(item) for item in fail_on_write_numbers}
        self.fail_after_write_numbers = {
            int(item) for item in fail_after_write_numbers
        }
        self._write_attempts = 0
        self._handle = None
        self._kernel32 = None
        self.transaction_lock = threading.RLock()
        self.allowed_write_extents: tuple[tuple[int, int], ...] = ()

        self._initialize_kernel32()
        self._open(writable=False)
        try:
            self._verify_os_device_number()
            parsed = parse_gpt(
                self,
                self.logical_sector_size,
                self.size_bytes,
            )
            if parsed is None:
                raise WindowsVHDXBackendError("generated VHDX has no recognizable GPT")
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
            failed = [key for key in required if metadata.get(key) is not True]
            if failed:
                raise WindowsVHDXBackendError(
                    "VHDX GPT is not transaction-safe: " + ", ".join(failed)
                )
            extents = tuple(sorted(
                (
                    int(item["start_bytes"]),
                    int(item["size_bytes"]),
                )
                for item in metadata.get("metadata_extents") or []
            ))
            if len(extents) != 5 or (0, self.logical_sector_size) not in extents:
                raise WindowsVHDXBackendError(
                    "VHDX GPT does not expose the expected five metadata extents"
                )
            previous_end = -1
            for start, size in extents:
                if (
                    start < 0 or size <= 0
                    or start % self.logical_sector_size
                    or size % self.logical_sector_size
                    or start + size > self.size_bytes
                    or start < previous_end
                ):
                    raise WindowsVHDXBackendError("VHDX GPT metadata ranges are invalid")
                previous_end = start + size
            self.allowed_write_extents = extents
        finally:
            self.close()

        self._open(writable=True)
        try:
            self._assert_live_identity()
            self._verify_os_device_number()
        except Exception:
            self.close()
            raise

    def _validate_record(self, record: dict[str, Any]) -> None:
        observed_path = os.path.normcase(os.path.abspath(str(record.get("image_path") or "")))
        wanted_path = os.path.normcase(os.path.abspath(str(self.image_path)))
        if observed_path != wanted_path or not bool(record.get("attached")):
            raise WindowsVHDXBackendError("Windows VHDX path/attachment identity did not match")
        if _normalized(record.get("bus_type")) != ALLOWED_VHD_BUS:
            raise WindowsVHDXBackendError("refusing a disk that is not File Backed Virtual")
        if bool(record.get("is_boot")) or bool(record.get("is_system")):
            raise WindowsVHDXBackendError("refusing a boot or system disk")
        if int(record.get("number", -1)) < 0:
            raise WindowsVHDXBackendError("Windows returned an invalid VHDX disk number")
        if int(record.get("size_bytes") or 0) != self.expected_size_bytes:
            raise WindowsVHDXBackendError("Windows VHDX capacity differs from the requested size")
        logical = int(record.get("logical_sector_size") or 0)
        physical = int(record.get("physical_sector_size") or 0)
        if logical < 512 or physical < logical or physical % logical:
            raise WindowsVHDXBackendError("Windows VHDX sector geometry is invalid")
        unique_id = str(record.get("unique_id") or "").strip()
        serial = str(record.get("serial_number") or "").strip()
        if not unique_id:
            raise WindowsVHDXBackendError("Windows did not provide a stable VHDX UniqueId")
        if serial and serial.casefold() == PROTECTED_TEST_DISK_SERIAL.casefold():
            raise WindowsVHDXBackendError("VHDX serial matches the protected physical test disk")

    def _initialize_kernel32(self) -> None:
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
            wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        self._kernel32.CreateFileW.restype = ctypes.c_void_p
        self._kernel32.SetFilePointerEx.argtypes = [
            ctypes.c_void_p, ctypes.c_longlong,
            ctypes.POINTER(ctypes.c_longlong), wintypes.DWORD,
        ]
        self._kernel32.SetFilePointerEx.restype = wintypes.BOOL
        self._kernel32.ReadFile.argtypes = [
            ctypes.c_void_p, wintypes.LPVOID, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
        ]
        self._kernel32.ReadFile.restype = wintypes.BOOL
        self._kernel32.WriteFile.argtypes = [
            ctypes.c_void_p, wintypes.LPCVOID, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
        ]
        self._kernel32.WriteFile.restype = wintypes.BOOL
        self._kernel32.FlushFileBuffers.argtypes = [ctypes.c_void_p]
        self._kernel32.FlushFileBuffers.restype = wintypes.BOOL
        self._kernel32.DeviceIoControl.argtypes = [
            ctypes.c_void_p, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
            wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        ]
        self._kernel32.DeviceIoControl.restype = wintypes.BOOL
        self._kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        self._kernel32.CloseHandle.restype = wintypes.BOOL

    def _open(self, *, writable: bool) -> None:
        access = 0x80000000 | (0x40000000 if writable else 0)
        handle = self._kernel32.CreateFileW(
            self.device_path,
            access,
            0x00000001 | 0x00000002,
            None,
            3,
            0x00000080,
            None,
        )
        invalid = ctypes.c_void_p(-1).value
        if handle == invalid:
            code = ctypes.get_last_error()
            mode = "read/write" if writable else "read-only"
            raise WindowsVHDXBackendError(
                f"cannot open the verified VHDX device {mode} (Windows error {code})"
            )
        self._handle = handle

    def _verify_os_device_number(self) -> None:
        if self._handle is None:
            raise WindowsVHDXBackendError("VHDX device handle is closed")
        observed = _StorageDeviceNumber()
        returned = wintypes.DWORD(0)
        ok = self._kernel32.DeviceIoControl(
            self._handle,
            IOCTL_STORAGE_GET_DEVICE_NUMBER,
            None,
            0,
            ctypes.byref(observed),
            ctypes.sizeof(observed),
            ctypes.byref(returned),
            None,
        )
        if not ok:
            raise WindowsVHDXBackendError(
                f"cannot verify the opened VHDX device number (Windows error {ctypes.get_last_error()})"
            )
        if int(observed.DeviceNumber) != self.disk_number:
            raise WindowsVHDXBackendError(
                "opened raw device number no longer maps to the verified VHDX"
            )

    def _assert_live_identity(self) -> None:
        current = _query_attached_vhd(self.image_path)
        self._validate_record(current)
        expected = (
            self.disk_number,
            self.unique_id.casefold(),
            self.serial.casefold(),
            self.model.casefold(),
            self.size_bytes,
            self.logical_sector_size,
            self.physical_sector_size,
        )
        observed = (
            int(current.get("number", -1)),
            str(current.get("unique_id") or "").strip().casefold(),
            (
                str(current.get("serial_number") or "").strip()
                or str(current.get("unique_id") or "").strip()
            ).casefold(),
            str(current.get("model") or "Microsoft Virtual Disk").strip().casefold(),
            int(current.get("size_bytes") or 0),
            int(current.get("logical_sector_size") or 0),
            int(current.get("physical_sector_size") or 0),
        )
        if observed != expected:
            raise WindowsVHDXBackendError("live VHDX identity changed; refusing raw device write")
        self._verify_os_device_number()

    def read(self, offset: int, length: int) -> bytes:
        if self._handle is None:
            return b""
        start = int(offset)
        count = int(length)
        if count <= 0 or count > MAX_IO_BYTES or start < 0 or start + count > self.size_bytes:
            return b""
        position = ctypes.c_longlong()
        if not self._kernel32.SetFilePointerEx(
            self._handle, ctypes.c_longlong(start), ctypes.byref(position), 0
        ):
            raise WindowsVHDXBackendError(
                f"VHDX read seek failed (Windows error {ctypes.get_last_error()})"
            )
        buffer = ctypes.create_string_buffer(count)
        received = wintypes.DWORD(0)
        if not self._kernel32.ReadFile(
            self._handle, buffer, count, ctypes.byref(received), None
        ):
            raise WindowsVHDXBackendError(
                f"VHDX read failed (Windows error {ctypes.get_last_error()})"
            )
        return buffer.raw[:received.value]

    def write_at(self, offset: int, data: bytes) -> None:
        start = int(offset)
        payload = bytes(data)
        if not payload or len(payload) > MAX_IO_BYTES:
            raise WindowsVHDXBackendError("VHDX metadata write size is empty or too large")
        if (
            start < 0 or start + len(payload) > self.size_bytes
            or start % self.logical_sector_size
            or len(payload) % self.logical_sector_size
        ):
            raise WindowsVHDXBackendError("VHDX metadata write is outside bounds or not sector-aligned")
        if (start, len(payload)) not in self.allowed_write_extents:
            raise WindowsVHDXBackendError(
                "VHDX writer permits only the five parser-verified GPT metadata extents"
            )

        with self.transaction_lock:
            self._write_attempts += 1
            self.write_log.append((start, len(payload)))
            if self._write_attempts in self.fail_on_write_numbers:
                raise OSError(f"injected disposable-VHDX write failure #{self._write_attempts}")
            self._assert_live_identity()
            if self._handle is None:
                raise WindowsVHDXBackendError("VHDX device handle is closed")
            position = ctypes.c_longlong()
            if not self._kernel32.SetFilePointerEx(
                self._handle, ctypes.c_longlong(start), ctypes.byref(position), 0
            ):
                raise WindowsVHDXBackendError(
                    f"VHDX write seek failed (Windows error {ctypes.get_last_error()})"
                )
            buffer = ctypes.create_string_buffer(payload)
            written = wintypes.DWORD(0)
            self.virtual_disk_write_attempted = True
            self.raw_device_write_attempted = True
            if not self._kernel32.WriteFile(
                self._handle, buffer, len(payload), ctypes.byref(written), None
            ):
                raise WindowsVHDXBackendError(
                    f"VHDX metadata write failed (Windows error {ctypes.get_last_error()})"
                )
            if int(written.value) != len(payload):
                raise WindowsVHDXBackendError(
                    f"short VHDX metadata write: expected {len(payload)}, got {written.value}"
                )
            # Model an uncertain completion: Windows accepted the full write,
            # but the caller receives an error before transaction read-back.
            # The transaction must assume the extent changed and roll it back.
            if self._write_attempts in self.fail_after_write_numbers:
                raise OSError(
                    f"injected post-write VHDX failure #{self._write_attempts}"
                )

    def flush(self) -> None:
        if self._handle is None:
            raise WindowsVHDXBackendError("cannot flush a closed VHDX device handle")
        if not self._kernel32.FlushFileBuffers(self._handle):
            raise WindowsVHDXBackendError(
                f"VHDX device flush failed (Windows error {ctypes.get_last_error()})"
            )
        self.flush_count += 1

    def close(self) -> None:
        if self._handle is not None and self._kernel32 is not None:
            self._kernel32.CloseHandle(self._handle)
            self._handle = None

    def __enter__(self) -> "WindowsVHDXDiskBackend":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()
