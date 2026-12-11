import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from diskrescue.partition.windows_vhdx_transactions import (
    WindowsVHDXTransactionTestError,
    _remove_generated_volume_access_path,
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

    def test_drive_letter_removal_uses_volume_path_from_get_volume(self):
        guid = r"\\?\Volume{12345678-1234-1234-1234-1234567890ab}"
        with patch(
            "diskrescue.partition.windows_vhdx_transactions._run_powershell_json",
            return_value={
                "removed": True,
                "disk_number": 3,
                "volume_paths": [guid],
                "unique_id": "test-vhdx",
            },
        ) as powershell:
            result = _remove_generated_volume_access_path(
                r"C:\Windows\Temp\DiskRescue-VHDX-Test-"
                r"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\DiskRescue-Disposable.vhdx",
                drive_letter="H",
                expected_size_bytes=128 * 1024 * 1024,
            )
        self.assertTrue(result["removed"])
        command = powershell.call_args.args[0]
        self.assertIn("Get-Volume -Partition $partition", command)
        self.assertIn("$volumes[0].Path", command)
        self.assertIn("([string]$_).TrimEnd([char]92) -ne $volumePath", command)
        self.assertIn("-AccessPath ($letter + ':')", command)
        self.assertNotIn("ConvertTo-Json", command)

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


if __name__ == "__main__":
    unittest.main()
