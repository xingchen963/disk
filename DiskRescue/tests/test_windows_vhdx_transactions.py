import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from diskrescue.partition.windows_vhdx_test import (
    WindowsVHDXTestError,
    _exercise_volume_file_io,
    _initialize_and_format_vhd,
)

from diskrescue.partition.windows_vhdx_transactions import (
    WindowsVHDXTransactionTestError,
    _verify_generated_volume_has_no_drive_letter,
    _run_powershell,
    _run_powershell_json,
)


class WindowsVHDXPowerShellResultTests(unittest.TestCase):
    def _patch_startupinfo(self):
        return (
            patch(
                "diskrescue.partition.windows_vhdx_transactions.subprocess.STARTUPINFO",
                return_value=SimpleNamespace(dwFlags=0, wShowWindow=0),
                create=True,
            ),
            patch(
                "diskrescue.partition.windows_vhdx_transactions.subprocess.STARTF_USESHOWWINDOW",
                1,
                create=True,
            ),
            patch(
                "diskrescue.partition.windows_vhdx_transactions.subprocess.SW_HIDE",
                0,
                create=True,
            ),
            patch(
                "diskrescue.partition.windows_vhdx_transactions.subprocess.CREATE_NO_WINDOW",
                0x08000000,
                create=True,
            ),
        )

    def test_vhdx_volume_verification_never_assigns_or_removes_a_drive_letter(self):
        guid = r"\\?\Volume{12345678-1234-1234-1234-1234567890ab}"
        with patch(
            "diskrescue.partition.windows_vhdx_transactions._run_powershell_json",
            return_value={
                "drive_letter_absent": True,
                "disk_number": 3,
                "volume_paths": [guid],
                "unique_id": "test-vhdx",
            },
        ) as powershell:
            result = _verify_generated_volume_has_no_drive_letter(
                Path(
                    r"C:\Windows\Temp\DiskRescue-VHDX-Test-"
                    r"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\DiskRescue-Disposable.vhdx"
                ),
                expected_volume_path=guid,
                expected_size_bytes=128 * 1024 * 1024,
            )
        self.assertTrue(result["drive_letter_absent"])
        command = powershell.call_args.args[0]
        self.assertIn("Get-Volume -Partition $partition", command)
        self.assertIn("$partition.DriveLetter", command)
        self.assertIn("$volumePath -ne " + "'" + guid + "'", command)
        self.assertNotIn("Remove-PartitionAccessPath", command)
        self.assertNotIn("-AccessPath", command)

    def test_vhdx_volume_verification_rejects_invalid_volume_guid_before_powershell(self):
        with patch(
            "diskrescue.partition.windows_vhdx_transactions._run_powershell_json"
        ) as powershell:
            with self.assertRaisesRegex(
                WindowsVHDXTransactionTestError, "valid volume GUID path"
            ):
                _verify_generated_volume_has_no_drive_letter(
                    Path(r"C:\\Windows\\Temp\\DiskRescue-VHDX-Test"),
                    expected_volume_path=r"H:\\",
                    expected_size_bytes=128 * 1024 * 1024,
                )
        powershell.assert_not_called()

    def test_json_helper_serializes_the_final_result_to_console_stdout(self):
        completed = subprocess.CompletedProcess(
            args=["powershell.exe"], returncode=0,
            stdout='{"removed":true,"disk_number":3}', stderr="",
        )
        patches = self._patch_startupinfo()
        with patches[0], patches[1], patches[2], patches[3]:
            with patch(
                "diskrescue.partition.windows_vhdx_transactions.subprocess.run",
                return_value=completed,
            ) as runner:
                value = _run_powershell_json(
                    "[pscustomobject]@{ removed = $true; disk_number = 3 }"
                )
        self.assertTrue(value["removed"])
        command = runner.call_args.args[0][-1]
        self.assertIn("try {", command)
        self.assertIn("catch {", command)
        self.assertIn("$__dr_result = @(& {", command)
        self.assertIn("ConvertTo-Json -InputObject $__dr_value", command)
        self.assertIn("[Console]::Out.WriteLine($__dr_json)", command)

    def test_json_helper_preserves_powershell_failure_diagnostic(self):
        completed = subprocess.CompletedProcess(
            args=["powershell.exe"], returncode=1,
            stdout="", stderr="The volume does not have a drive letter.",
        )
        patches = self._patch_startupinfo()
        with patches[0], patches[1], patches[2], patches[3]:
            with patch(
                "diskrescue.partition.windows_vhdx_transactions.subprocess.run",
                return_value=completed,
            ):
                with self.assertRaisesRegex(
                    WindowsVHDXTransactionTestError,
                    "The volume does not have a drive letter",
                ):
                    _run_powershell_json("throw 'The volume does not have a drive letter.'")

    def test_json_helper_rejects_empty_stdout_with_diagnostic(self):
        completed = subprocess.CompletedProcess(
            args=["powershell.exe"], returncode=0, stdout="", stderr="",
        )
        patches = self._patch_startupinfo()
        with patches[0], patches[1], patches[2], patches[3]:
            with patch(
                "diskrescue.partition.windows_vhdx_transactions.subprocess.run",
                return_value=completed,
            ):
                with self.assertRaisesRegex(
                    WindowsVHDXTransactionTestError,
                    "no volume-detach confirmation.*empty stdout",
                ):
                    _run_powershell_json("[pscustomobject]@{ removed = $true }")

    def test_non_object_json_is_rejected_with_actual_type(self):
        completed = subprocess.CompletedProcess(
            args=["powershell.exe"], returncode=0,
            stdout="null", stderr="",
        )
        patches = self._patch_startupinfo()
        with patches[0], patches[1], patches[2], patches[3]:
            with patch(
                "diskrescue.partition.windows_vhdx_transactions.subprocess.run",
                return_value=completed,
            ):
                with self.assertRaisesRegex(
                    WindowsVHDXTransactionTestError,
                    "JSON type=NoneType",
                ):
                    _run_powershell_json("[pscustomobject]@{ value = $null }")

    def test_plain_powershell_command_allows_empty_stdout_on_success(self):
        completed = subprocess.CompletedProcess(
            args=["powershell.exe"], returncode=0, stdout="", stderr="",
        )
        patches = self._patch_startupinfo()
        with patches[0], patches[1], patches[2], patches[3]:
            with patch(
                "diskrescue.partition.windows_vhdx_transactions.subprocess.run",
                return_value=completed,
            ) as runner:
                self.assertIsNone(
                    _run_powershell(
                        "Remove-Item -LiteralPath 'C:\\Temp\\probe.tmp' -Force; "
                        "if (Test-Path 'C:\\Temp\\probe.tmp') { throw 'probe remains' }"
                    )
                )
        command = runner.call_args.args[0][-1]
        self.assertIn("try {", command)
        self.assertNotIn("ConvertTo-Json", command)

    def test_plain_powershell_command_preserves_failure_diagnostic(self):
        completed = subprocess.CompletedProcess(
            args=["powershell.exe"], returncode=1,
            stdout="", stderr="Access is denied.",
        )
        patches = self._patch_startupinfo()
        with patches[0], patches[1], patches[2], patches[3]:
            with patch(
                "diskrescue.partition.windows_vhdx_transactions.subprocess.run",
                return_value=completed,
            ):
                with self.assertRaisesRegex(
                    WindowsVHDXTransactionTestError,
                    "Access is denied",
                ):
                    _run_powershell("Remove-Item -LiteralPath 'C:\\protected.tmp' -Force")

class WindowsVHDXDriveLetterAvoidanceTests(unittest.TestCase):
    def test_format_disables_default_drive_letter_and_returns_volume_guid(self):
        volume_guid = r"\\?\Volume{12345678-1234-1234-1234-1234567890ab}"
        formatted = {
            "volume_path": volume_guid,
            "partition_offset": 65536,
            "partition_size": 134086656,
            "no_default_drive_letter": True,
            "automount_initially_enabled": True,
            "automount_temporarily_disabled": True,
            "automount_restored": True,
            "filesystem": "NTFS",
            "label": "DiskRescueVHDTest",
            "partition_style": "GPT",
        }
        with patch(
            "diskrescue.partition.windows_vhdx_test._run_powershell_json_file",
            return_value=formatted.copy(),
        ) as powershell:
            result = _initialize_and_format_vhd(
                {"number": 3, "unique_id": "6002248012345678"},
                Path(
                    r"C:\Windows\Temp\DiskRescue-VHDX-Test-"
                    r"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\DiskRescue-Disposable.vhdx"
                ),
                confirmed_temporary_automount_toggle=True,
            )
        self.assertEqual(result["volume_path"], volume_guid)
        command = powershell.call_args.args[0]
        self.assertIn("New-Partition -DiskNumber 3 -UseMaximumSize -ErrorAction Stop", command)
        self.assertIn("Set-Partition -DiskNumber 3 -PartitionNumber $partition.PartitionNumber", command)
        self.assertIn("-NoDefaultDriveLetter $true", command)
        self.assertIn("$partition.NoDefaultDriveLetter", command)
        self.assertIn("before formatting", command)
        self.assertIn("lost during formatting", command)
        self.assertIn("no_default_drive_letter = [bool]$partition.NoDefaultDriveLetter", command)
        self.assertIn("HKLM:\\SYSTEM\\CurrentControlSet\\Services\\mountmgr", command)
        self.assertIn("Get-ItemProperty -LiteralPath $automountKey", command)
        self.assertIn("$automountSettings.NoAutoMount", command)
        self.assertIn("Missing NoAutoMount registry value means the Windows default", command)
        self.assertIn("$disabledSettings.NoAutoMount", command)
        self.assertIn("$restoredSettings.NoAutoMount", command)
        self.assertIn("$restoreSettings.NoAutoMount", command)
        self.assertNotIn("Get-ItemPropertyValue", command)
        self.assertIn("mountvol.exe", command)
        self.assertIn("/N", command)
        self.assertIn("/E", command)
        self.assertLess(command.index("/N"), command.index("New-Partition"))
        self.assertLess(command.index("Set-Partition"), command.index("/E"))
        self.assertLess(command.index("/E"), command.index("Format-Volume"))
        self.assertIn("automount_restored = [bool]$automountRestored", command)
        self.assertIn("$formatted = [pscustomobject]@{ volume_path = $volumePath;", command)
        self.assertIn("ConvertTo-Json -InputObject $formatted -Compress -Depth 8", command)
        self.assertIn("Set-Content -LiteralPath", command)
        self.assertIn("-Encoding UTF8 -NoNewline", command)
        self.assertNotIn("[Console]::Out.WriteLine", command)
        self.assertNotIn("| ConvertTo-Json -Compress", command)
        self.assertNotIn("-AssignDriveLetter", command)
        self.assertNotIn("-DriveLetter", command)
        self.assertIn("Get-Volume -Partition $partition", command)
        self.assertIn("$volume.Path", command)
        self.assertNotIn("Remove-PartitionAccessPath", command)

    def test_format_rejects_a_drive_letter_instead_of_volume_guid(self):
        with patch(
            "diskrescue.partition.windows_vhdx_test._run_powershell_json_file",
            return_value={
                "volume_path": "H:",
                "no_default_drive_letter": True,
                "automount_restored": True,
                "filesystem": "NTFS",
                "partition_style": "GPT",
            },
        ):
            with self.assertRaisesRegex(
                WindowsVHDXTestError, "valid unmounted VHDX volume GUID path"
            ):
                _initialize_and_format_vhd(
                    {"number": 3, "unique_id": "6002248012345678"},
                    Path(
                        r"C:\Windows\Temp\DiskRescue-VHDX-Test-"
                        r"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\DiskRescue-Disposable.vhdx"
                    ),
                    confirmed_temporary_automount_toggle=True,
                )

    def test_format_requires_explicit_temporary_system_automount_opt_in(self):
        with patch(
            "diskrescue.partition.windows_vhdx_test._run_powershell_json_file"
        ) as powershell:
            with self.assertRaisesRegex(
                WindowsVHDXTestError, "temporary system-wide Windows automount change"
            ):
                _initialize_and_format_vhd(
                    {"number": 3, "unique_id": "6002248012345678"},
                    Path(r"C:\\Windows\\Temp\\DiskRescue-VHDX-Test"),
                    confirmed_temporary_automount_toggle=False,
                )
        powershell.assert_not_called()

    def test_file_io_refuses_a_drive_letter_path(self):
        with self.assertRaisesRegex(WindowsVHDXTestError, "invalid VHDX volume GUID"):
            _exercise_volume_file_io("H:\\")


if __name__ == "__main__":
    unittest.main()
