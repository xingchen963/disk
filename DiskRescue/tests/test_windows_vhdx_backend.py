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
    PROTECTED_TEST_DISK_SERIAL,
    WindowsVHDXBackendError,
    WindowsVHDXDiskBackend,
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
