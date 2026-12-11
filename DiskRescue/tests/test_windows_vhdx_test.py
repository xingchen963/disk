import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from diskrescue.partition.windows_vhdx_test import (
    DEFAULT_SIZE_MIB,
    PROTECTED_TEST_DISK_SERIAL,
    WindowsVHDXTestError,
    _diskpart_create_attach,
    _ps_quote,
    _run_hidden,
    _validate_attached_vhd_record,
    _validate_host_volume,
    _validate_size_mib,
    run_windows_vhdx_integration_test,
)


class WindowsVHDXTestSafetyTests(unittest.TestCase):
    def test_test_size_is_strictly_bounded(self):
        self.assertEqual(_validate_size_mib(64), 64)
        self.assertEqual(_validate_size_mib(512), 512)
        with self.assertRaisesRegex(WindowsVHDXTestError, "between"):
            _validate_size_mib(63)
        with self.assertRaisesRegex(WindowsVHDXTestError, "between"):
            _validate_size_mib(513)

    def test_host_volume_must_be_local_fixed_ntfs_or_refs_and_not_protected_usb(self):
        _validate_host_volume({
            "drive_letter": "C",
            "drive_type": 3,
            "filesystem": "NTFS",
            "serial_number": "HOST-SSD",
            "bus_type": "NVMe",
        })
        with self.assertRaisesRegex(WindowsVHDXTestError, "protected"):
            _validate_host_volume({
                "drive_letter": "F",
                "drive_type": 3,
                "filesystem": "NTFS",
                "serial_number": PROTECTED_TEST_DISK_SERIAL,
                "bus_type": "USB",
            })
        with self.assertRaisesRegex(WindowsVHDXTestError, "USB"):
            _validate_host_volume({
                "drive_letter": "D",
                "drive_type": 3,
                "filesystem": "NTFS",
                "serial_number": "OTHER",
                "bus_type": "USB",
            })
        with self.assertRaisesRegex(WindowsVHDXTestError, "local fixed"):
            _validate_host_volume({
                "drive_letter": "Z",
                "drive_type": 4,
                "filesystem": "NTFS",
                "serial_number": "NETWORK",
                "bus_type": "iSCSI",
            })

    def test_attached_disk_must_match_the_new_image_and_file_backed_bus(self):
        valid = {
            "image_path": r"C:\Temp\new-test.vhdx",
            "attached": True,
            "number": 8,
            "bus_type": "File Backed Virtual",
            "size_bytes": 128 * 1024 * 1024,
            "logical_sector_size": 512,
            "physical_sector_size": 4096,
            "is_boot": False,
            "is_system": False,
        }
        _validate_attached_vhd_record(
            valid,
            expected_path=r"C:\Temp\new-test.vhdx",
            expected_size_bytes=128 * 1024 * 1024,
        )
        wrong_bus = dict(valid, bus_type="USB")
        with self.assertRaisesRegex(WindowsVHDXTestError, "File Backed Virtual"):
            _validate_attached_vhd_record(
                wrong_bus,
                expected_path=r"C:\Temp\new-test.vhdx",
                expected_size_bytes=128 * 1024 * 1024,
            )
        boot_disk = dict(valid, is_boot=True)
        with self.assertRaisesRegex(WindowsVHDXTestError, "boot/system"):
            _validate_attached_vhd_record(
                boot_disk,
                expected_path=r"C:\Temp\new-test.vhdx",
                expected_size_bytes=128 * 1024 * 1024,
            )
        wrong_size = dict(valid, size_bytes=256 * 1024 * 1024)
        with self.assertRaisesRegex(WindowsVHDXTestError, "capacity"):
            _validate_attached_vhd_record(
                wrong_size,
                expected_path=r"C:\Temp\new-test.vhdx",
                expected_size_bytes=128 * 1024 * 1024,
            )

    def test_diskpart_script_uses_only_generated_image_and_requested_capacity(self):
        with tempfile.TemporaryDirectory() as folder:
            image = Path(folder) / "newly-generated.vhdx"
            script = Path(folder) / "create.txt"
            completed = subprocess.CompletedProcess(
                args=["diskpart.exe"], returncode=0, stdout="ok", stderr=""
            )
            with patch(
                "diskrescue.partition.windows_vhdx_test._run_hidden",
                return_value=completed,
            ) as runner:
                output = _diskpart_create_attach(image, script, size_mib=96)
            self.assertEqual(output, "ok")
            self.assertEqual(runner.call_args.args[0][:2], ["diskpart.exe", "/s"])
            commands = script.read_text(encoding="utf-8")
            self.assertIn('maximum=96 type=expandable', commands)
            self.assertIn('select vdisk file=', commands)
            self.assertIn('attach vdisk', commands)
            self.assertNotIn("PhysicalDrive", commands)

    def test_confirmation_is_required_before_any_platform_or_disk_actions(self):
        with self.assertRaisesRegex(WindowsVHDXTestError, "explicit opt-in"):
            run_windows_vhdx_integration_test(confirmed_vhdx_only=False)

    def test_gpt_transaction_writes_require_a_separate_explicit_opt_in(self):
        with self.assertRaisesRegex(WindowsVHDXTestError, "GPT transaction opt-in"):
            run_windows_vhdx_integration_test(
                confirmed_vhdx_only=True,
                confirmed_gpt_transaction_vhdx_only=False,
            )
    def test_temporary_system_automount_change_requires_a_third_explicit_opt_in(self):
        with self.assertRaisesRegex(WindowsVHDXTestError, "system-wide automount-change opt-in"):
            run_windows_vhdx_integration_test(
                confirmed_vhdx_only=True,
                confirmed_gpt_transaction_vhdx_only=True,
                confirmed_temporary_automount_toggle=False,
            )

    def test_powershell_literal_escaping(self):
        self.assertEqual(_ps_quote("O'Brien"), "'O''Brien'")

    def test_default_image_size_is_documented(self):
        self.assertEqual(DEFAULT_SIZE_MIB, 128)

    def test_subprocess_output_uses_windows_oem_codec_without_decode_crashes(self):
        completed = subprocess.CompletedProcess(
            args=["fake.exe"], returncode=0, stdout="ok", stderr=""
        )
        with patch(
            "diskrescue.partition.windows_vhdx_test.subprocess.run",
            return_value=completed,
        ) as runner:
            result = _run_hidden(["fake.exe"])
        self.assertIs(result, completed)
        expected_encoding = "oem" if os.name == "nt" else "utf-8"
        self.assertEqual(runner.call_args.kwargs["encoding"], expected_encoding)
        self.assertEqual(runner.call_args.kwargs["errors"], "replace")


if __name__ == "__main__":
    unittest.main()
