import ctypes
import os
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from diskrescue.partition.gpt_transaction import (
    SparseMemoryVirtualDisk,
    _is_supported_virtual_backend,
)
from diskrescue.partition.windows_vhdx_backend import (
    FILE_SHARE_READ,
    FILE_SHARE_WRITE,
    FSCTL_DISMOUNT_VOLUME,
    FSCTL_LOCK_VOLUME,
    FSCTL_UNLOCK_VOLUME,
    GENERIC_READ,
    GENERIC_WRITE,
    PROTECTED_TEST_DISK_SERIAL,
    WindowsVHDXBackendError,
    WindowsVHDXDiskBackend,
    _VOLUME_GUID_PATH,
    _host_volume_identity,
    _query_vhdx_volume_paths,
    _validate_private_vhdx_path,
)


def _record(**overrides):
    value = {
        "image_path": r"C:\Windows\Temp\DiskRescue-VHDX-Test-"
                      r"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\DiskRescue-Disposable.vhdx",
        "attached": True,
        "number": 7,
        "bus_type": "File Backed Virtual",
        "size_bytes": 128 * 1024 * 1024,
        "logical_sector_size": 512,
        "physical_sector_size": 4096,
        "is_boot": False,
        "is_system": False,
        "unique_id": "6002248012E9CCFDFB63F40EA831F571",
        "serial_number": "VHDX-TEST-SERIAL",
        "model": "Microsoft Virtual Disk",
    }
    value.update(overrides)
    return value


class WindowsVHDXBackendSafetyTests(unittest.TestCase):
    def _backend_shell(self):
        backend = WindowsVHDXDiskBackend.__new__(WindowsVHDXDiskBackend)
        backend.image_path = Path(_record()["image_path"])
        backend.expected_size_bytes = 128 * 1024 * 1024
        backend._handle = None
        backend._kernel32 = None
        backend._volume_lock_handles = []
        backend.volume_paths = ()
        backend.volume_lock_acquired = False
        backend.volume_dismount_completed = False
        backend.disk_handle_exclusive = False
        backend.post_lock_gpt_verified = False
        backend.volume_unlock_errors = []
        return backend

    def test_non_windows_path_validation_fails_closed(self):
        with patch("diskrescue.partition.windows_vhdx_backend.os.name", "posix"):
            with self.assertRaisesRegex(WindowsVHDXBackendError, "Windows-only"):
                _validate_private_vhdx_path("C:/not-a-vhdx.vhdx")

    def test_exact_generated_vhdx_record_is_accepted(self):
        self._backend_shell()._validate_record(_record())

    def test_wrong_image_path_is_rejected(self):
        record = _record(image_path=r"C:\Temp\other.vhdx")
        with self.assertRaisesRegex(WindowsVHDXBackendError, "path/attachment"):
            self._backend_shell()._validate_record(record)

    def test_non_file_backed_bus_is_rejected(self):
        with self.assertRaisesRegex(WindowsVHDXBackendError, "File Backed Virtual"):
            self._backend_shell()._validate_record(_record(bus_type="USB"))

    def test_boot_and_system_disks_are_rejected(self):
        for field in ("is_boot", "is_system"):
            with self.subTest(field=field):
                with self.assertRaisesRegex(WindowsVHDXBackendError, "boot or system"):
                    self._backend_shell()._validate_record(_record(**{field: True}))

    def test_wrong_vhdx_capacity_is_rejected(self):
        with self.assertRaisesRegex(WindowsVHDXBackendError, "capacity"):
            self._backend_shell()._validate_record(
                _record(size_bytes=256 * 1024 * 1024)
            )

    def test_missing_unique_id_is_rejected(self):
        with self.assertRaisesRegex(WindowsVHDXBackendError, "UniqueId"):
            self._backend_shell()._validate_record(_record(unique_id=""))

    def test_protected_physical_disk_serial_is_rejected(self):
        with self.assertRaisesRegex(WindowsVHDXBackendError, "protected physical"):
            self._backend_shell()._validate_record(
                _record(serial_number=PROTECTED_TEST_DISK_SERIAL)
            )
    def test_host_volume_disk_lookup_uses_partition_object_not_nullable_number(self):
        expected = {
            "drive_type": 3,
            "filesystem": "NTFS",
            "serial_number": "HOST-DISK-SERIAL",
            "bus_type": "NVMe",
        }
        with patch(
            "diskrescue.partition.windows_vhdx_backend._run_powershell_json",
            return_value=expected,
        ) as powershell:
            result = _host_volume_identity(
                Path(r"C:\Windows\Temp\DiskRescue-VHDX-Test-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
            )
        self.assertEqual(result, expected)
        command = powershell.call_args.args[0]
        self.assertIn("Get-Disk -Partition $_ -ErrorAction Stop", command)
        self.assertNotIn("Get-Disk -Number", command)
        self.assertIn("$parts.Count -eq 0", command)
        self.assertIn("$null -eq $disk.Number", command)

    def test_unaligned_or_unapproved_write_ranges_are_rejected_before_device_io(self):
        backend = self._backend_shell()
        backend.size_bytes = 128 * 1024 * 1024
        backend.logical_sector_size = 512
        backend.allowed_write_extents = ((0, 512),)
        backend.transaction_lock = threading.RLock()
        backend._write_attempts = 0
        backend.write_log = []
        backend.fail_on_write_numbers = set()
        backend._assert_live_identity = lambda: self.fail("identity/device I/O must not be reached")
        with self.assertRaisesRegex(WindowsVHDXBackendError, "only the five parser"):
            backend.write_at(512, b"X" * 512)
        with self.assertRaisesRegex(WindowsVHDXBackendError, "sector-aligned"):
            backend.write_at(1, b"X" * 512)
        self.assertEqual(backend.write_log, [])

    def test_write_outside_disk_capacity_is_rejected(self):
        backend = self._backend_shell()
        backend.size_bytes = 128 * 1024 * 1024
        backend.logical_sector_size = 512
        backend.allowed_write_extents = ((128 * 1024 * 1024 - 512, 512),)
        backend.transaction_lock = threading.RLock()
        backend._write_attempts = 0
        backend.write_log = []
        backend.fail_on_write_numbers = set()
        with self.assertRaisesRegex(WindowsVHDXBackendError, "outside bounds"):
            backend.write_at(128 * 1024 * 1024 - 256, b"X" * 512)
        self.assertEqual(backend.write_log, [])

    def test_post_write_fault_is_reported_after_full_virtual_write(self):
        backend = self._backend_shell()
        backend.size_bytes = 128 * 1024 * 1024
        backend.logical_sector_size = 512
        backend.allowed_write_extents = ((0, 512),)
        backend.transaction_lock = threading.RLock()
        backend._write_attempts = 0
        backend.write_log = []
        backend.fail_on_write_numbers = set()
        backend.fail_after_write_numbers = {1}
        backend._handle = 123
        backend.physical_disk_write_attempted = False
        backend.virtual_disk_write_attempted = False
        backend.raw_device_write_attempted = False
        backend._assert_live_identity = lambda: None

        class FakeKernel32:
            def __init__(self):
                self.write_calls = 0

            def SetFilePointerEx(self, handle, offset, position, move_method):
                position._obj.value = offset.value
                return 1

            def WriteFile(self, handle, buffer, size, written, overlapped):
                self.write_calls += 1
                written._obj.value = size
                return 1

        backend._kernel32 = FakeKernel32()
        with self.assertRaisesRegex(OSError, "post-write VHDX failure"):
            backend.write_at(0, b"X" * 512)
        self.assertEqual(backend._kernel32.write_calls, 1)
        self.assertTrue(backend.virtual_disk_write_attempted)
        self.assertTrue(backend.raw_device_write_attempted)
        self.assertFalse(backend.physical_disk_write_attempted)

    def test_volume_guid_path_is_resolved_and_normalized_from_windows_volume_record(self):
        backend = self._backend_shell()
        backend.image_path = Path(_record()["image_path"])
        guid = r"\\?\Volume{12345678-1234-1234-1234-1234567890ab}"
        with patch(
            "diskrescue.partition.windows_vhdx_backend._run_powershell_json",
            return_value={
                "disk_number": 7,
                "partition_count": 1,
                "volume_paths": [guid + "\\"],
            },
        ) as powershell:
            result = _query_vhdx_volume_paths(
                backend.image_path,
                expected_disk_number=7,
            )
        self.assertEqual(result, (guid,))
        command = powershell.call_args.args[0]
        self.assertIn("Get-Volume -Partition $partition", command)
        self.assertIn("$volumes[0].Path", command)
        self.assertIn(".TrimEnd([char]92) -ne $volumePath", command)

    def test_volume_guid_path_mapping_rejects_another_disk_and_invalid_path(self):
        guid = r"\\?\Volume{12345678-1234-1234-1234-1234567890ab}"
        with patch(
            "diskrescue.partition.windows_vhdx_backend._run_powershell_json",
            return_value={"disk_number": 8, "volume_paths": [guid]},
        ):
            with self.assertRaisesRegex(WindowsVHDXBackendError, "no longer map"):
                _query_vhdx_volume_paths(Path(_record()["image_path"]), expected_disk_number=7)
        with patch(
            "diskrescue.partition.windows_vhdx_backend._run_powershell_json",
            return_value={"disk_number": 7, "volume_paths": [r"\\.\C:"]},
        ):
            with self.assertRaisesRegex(WindowsVHDXBackendError, "invalid VHDX volume GUID"):
                _query_vhdx_volume_paths(Path(_record()["image_path"]), expected_disk_number=7)

    def test_volume_guid_path_validation_is_strict(self):
        good = r"\\?\Volume{12345678-1234-1234-1234-1234567890ab}"
        self.assertTrue(_VOLUME_GUID_PATH.fullmatch(good))
        self.assertFalse(_VOLUME_GUID_PATH.fullmatch(good + "\\"))
        self.assertFalse(_VOLUME_GUID_PATH.fullmatch(r"\\.\C:"))

    def test_volume_lock_acquisition_locks_all_then_dismounts(self):
        backend = self._backend_shell()
        backend.volume_paths = (
            r"\\?\Volume{12345678-1234-1234-1234-1234567890ab}",
            r"\\?\Volume{22345678-1234-1234-1234-1234567890ab}",
        )

        class FakeKernel32:
            def __init__(self):
                self.calls = []
                self.next_handle = 100

            def CreateFileW(self, *args):
                self.calls.append(("open-volume", args[0], args[1], args[2]))
                self.next_handle += 1
                return self.next_handle

            def DeviceIoControl(self, handle, code, *args):
                self.calls.append(("ioctl", handle, code))
                return 1

            def CloseHandle(self, handle):
                self.calls.append(("close", handle))
                return 1

        fake = FakeKernel32()
        backend._kernel32 = fake
        backend._acquire_volume_locks()
        self.assertTrue(backend.volume_lock_acquired)
        self.assertTrue(backend.volume_dismount_completed)
        self.assertEqual(len(backend._volume_lock_handles), 2)
        codes = [row[2] for row in fake.calls if row[0] == "ioctl"]
        self.assertEqual(
            codes,
            [FSCTL_LOCK_VOLUME, FSCTL_LOCK_VOLUME,
             FSCTL_DISMOUNT_VOLUME, FSCTL_DISMOUNT_VOLUME],
        )

    def test_open_file_lock_failure_closes_handle_and_fails_closed(self):
        backend = self._backend_shell()
        backend.volume_paths = (
            r"\\?\Volume{12345678-1234-1234-1234-1234567890ab}",
        )

        class FakeKernel32:
            def __init__(self):
                self.closed = []

            def CreateFileW(self, *args):
                return 123

            def DeviceIoControl(self, handle, code, *args):
                return 0 if code == FSCTL_LOCK_VOLUME else 1

            def CloseHandle(self, handle):
                self.closed.append(handle)
                return 1

        fake = FakeKernel32()
        backend._kernel32 = fake
        with patch("ctypes.get_last_error", return_value=32, create=True):
            with self.assertRaisesRegex(WindowsVHDXBackendError, "open files or active handles"):
                backend._acquire_volume_locks()
        self.assertEqual(fake.closed, [123])
        self.assertEqual(backend._volume_lock_handles, [])
        self.assertFalse(backend.volume_lock_acquired)

    def test_writable_raw_device_open_uses_zero_share_mode(self):
        backend = self._backend_shell()
        backend.device_path = r"\\.\PhysicalDrive7"

        class FakeKernel32:
            def __init__(self):
                self.args = None

            def CreateFileW(self, *args):
                self.args = args
                return 456

        fake = FakeKernel32()
        backend._kernel32 = fake
        backend._open(writable=True)
        self.assertEqual(fake.args[1], GENERIC_READ | GENERIC_WRITE)
        self.assertEqual(fake.args[2], 0)
        self.assertTrue(backend.disk_handle_exclusive)
        self.assertEqual(fake.args[4], 3)

    def test_read_only_raw_device_open_keeps_shared_read_access(self):
        backend = self._backend_shell()
        backend.device_path = r"\\.\PhysicalDrive7"

        class FakeKernel32:
            def __init__(self):
                self.args = None

            def CreateFileW(self, *args):
                self.args = args
                return 789

        fake = FakeKernel32()
        backend._kernel32 = fake
        backend._open(writable=False)
        self.assertEqual(fake.args[1], GENERIC_READ)
        self.assertEqual(fake.args[2], FILE_SHARE_READ | FILE_SHARE_WRITE)
        self.assertFalse(backend.disk_handle_exclusive)

    def test_close_unlocks_volumes_and_closes_all_handles(self):
        backend = self._backend_shell()
        backend._handle = 50
        backend._volume_lock_handles = [("volume-a", 60), ("volume-b", 70)]
        backend.volume_lock_acquired = True
        backend.volume_dismount_completed = True
        backend.disk_handle_exclusive = True

        class FakeKernel32:
            def __init__(self):
                self.calls = []

            def DeviceIoControl(self, handle, code, *args):
                self.calls.append(("ioctl", handle, code))
                return 1

            def CloseHandle(self, handle):
                self.calls.append(("close", handle))
                return 1

        fake = FakeKernel32()
        backend._kernel32 = fake
        backend.close()
        unlocks = [row for row in fake.calls if row[0] == "ioctl"]
        self.assertEqual(
            unlocks,
            [("ioctl", 70, FSCTL_UNLOCK_VOLUME), ("ioctl", 60, FSCTL_UNLOCK_VOLUME)],
        )
        closed = [row[1] for row in fake.calls if row[0] == "close"]
        self.assertEqual(closed, [50, 70, 60])
        self.assertFalse(backend.volume_lock_acquired)
        self.assertFalse(backend.volume_dismount_completed)
        self.assertFalse(backend.disk_handle_exclusive)
        self.assertEqual(backend._volume_lock_handles, [])

    def _locked_backend_with_extents(self):
        backend = self._backend_shell()
        backend.size_bytes = 128 * 1024 * 1024
        backend.logical_sector_size = 512
        backend.volume_lock_acquired = True
        backend._volume_lock_handles = [("volume", 123)]
        backend.disk_handle_exclusive = True
        backend.allowed_write_extents = (
            (0, 512),
            (512, 512),
            (1024, 16384),
            (128 * 1024 * 1024 - 16896, 16384),
            (128 * 1024 * 1024 - 512, 512),
        )
        return backend

    def _valid_locked_gpt_metadata(self):
        backend = self._locked_backend_with_extents()
        return backend, {
            "primary_header_crc_valid": True,
            "primary_entries_crc_valid": True,
            "backup_header_crc_valid": True,
            "backup_entries_crc_valid": True,
            "protective_mbr_valid": True,
            "copies_consistent": True,
            "geometry_verified": True,
            "metadata_extents": [
                {"start_bytes": start, "size_bytes": size}
                for start, size in backend.allowed_write_extents
            ],
        }

    def test_locked_gpt_snapshot_is_reparsed_after_exclusive_locks(self):
        backend, metadata = self._valid_locked_gpt_metadata()
        with patch(
            "diskrescue.partition.windows_vhdx_backend.parse_gpt",
            return_value={"metadata": metadata, "partitions": []},
        ) as parser:
            backend._validate_locked_gpt_snapshot()
        self.assertTrue(backend.post_lock_gpt_verified)
        parser.assert_called_once_with(
            backend, backend.logical_sector_size, backend.size_bytes
        )

    def test_locked_gpt_snapshot_rejects_invalid_crc_or_consistency(self):
        for key in (
            "primary_header_crc_valid",
            "primary_entries_crc_valid",
            "backup_header_crc_valid",
            "backup_entries_crc_valid",
            "protective_mbr_valid",
            "copies_consistent",
            "geometry_verified",
        ):
            with self.subTest(key=key):
                backend, metadata = self._valid_locked_gpt_metadata()
                metadata[key] = False
                with patch(
                    "diskrescue.partition.windows_vhdx_backend.parse_gpt",
                    return_value={"metadata": metadata, "partitions": []},
                ):
                    with self.assertRaisesRegex(
                        WindowsVHDXBackendError, "post-lock verification"
                    ):
                        backend._validate_locked_gpt_snapshot()

    def test_locked_gpt_snapshot_rejects_changed_metadata_ranges(self):
        backend, metadata = self._valid_locked_gpt_metadata()
        metadata["metadata_extents"][2]["start_bytes"] += 512
        with patch(
            "diskrescue.partition.windows_vhdx_backend.parse_gpt",
            return_value={"metadata": metadata, "partitions": []},
        ):
            with self.assertRaisesRegex(
                WindowsVHDXBackendError, "ranges changed"
            ):
                backend._validate_locked_gpt_snapshot()

    def test_locked_gpt_snapshot_requires_exclusive_locks(self):
        backend, metadata = self._valid_locked_gpt_metadata()
        backend.volume_lock_acquired = False
        with patch(
            "diskrescue.partition.windows_vhdx_backend.parse_gpt",
            return_value={"metadata": metadata, "partitions": []},
        ) as parser:
            with self.assertRaisesRegex(
                WindowsVHDXBackendError, "without exclusive volume and disk locks"
            ):
                backend._validate_locked_gpt_snapshot()
        parser.assert_not_called()

    def test_exclusive_raw_device_open_failure_has_no_shared_fallback(self):
        backend = self._backend_shell()
        backend.device_path = r"\\.\PhysicalDrive7"

        class FakeKernel32:
            def __init__(self):
                self.calls = []

            def CreateFileW(self, *args):
                self.calls.append(args)
                return ctypes.c_void_p(-1).value

        fake = FakeKernel32()
        backend._kernel32 = fake
        with patch("ctypes.get_last_error", return_value=5, create=True):
            with self.assertRaisesRegex(
                WindowsVHDXBackendError, "refusing shared-write fallback"
            ):
                backend._open(writable=True)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.calls[0][2], 0)
        self.assertIsNone(backend._handle)

    def test_transaction_engine_accepts_only_exact_virtual_backend_types(self):
        memory = SparseMemoryVirtualDisk(
            size_bytes=1024 * 1024,
            logical_sector_size=512,
            physical_sector_size=4096,
            device_path=r"\\.\\VirtualDisk0",
            model="Memory test disk",
            serial="MEMORY-TEST-1",
        )
        self.assertTrue(_is_supported_virtual_backend(memory))
        self.assertTrue(
            _is_supported_virtual_backend(
                WindowsVHDXDiskBackend.__new__(WindowsVHDXDiskBackend)
            )
        )
        self.assertFalse(_is_supported_virtual_backend(object()))

        class DerivedMemoryDisk(SparseMemoryVirtualDisk):
            pass

        derived = DerivedMemoryDisk(
            size_bytes=1024 * 1024,
            logical_sector_size=512,
            physical_sector_size=4096,
            device_path=r"\\.\\VirtualDisk1",
            model="Derived test disk",
            serial="MEMORY-TEST-2",
        )
        self.assertFalse(_is_supported_virtual_backend(derived))


if __name__ == "__main__":
    unittest.main()
