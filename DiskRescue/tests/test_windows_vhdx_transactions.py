import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from diskrescue.partition.windows_vhdx_transactions import (
    WindowsVHDXTransactionTestError,
    _remove_generated_volume_access_path,
    _run_powershell,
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
            "diskrescue.partition.windows_vhdx_transactions._run_powershell",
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

    def test_powershell_json_object_is_returned(self):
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
                value = _run_powershell("$result = [pscustomobject]@{ removed = $true }; $result | ConvertTo-Json -Compress")
        self.assertTrue(value["removed"])
        command = runner.call_args.args[0][-1]
        self.assertIn("try {", command)
        self.assertIn("catch {", command)
        self.assertIn("exit 1", command)

    def test_powershell_terminating_error_preserves_diagnostic(self):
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
                    _run_powershell("throw 'The volume does not have a drive letter.'")

    def test_empty_powershell_output_is_not_reported_as_opaque_json_failure(self):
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
                    _run_powershell("$null")

    def test_non_object_json_is_rejected_with_actual_type(self):
        completed = subprocess.CompletedProcess(
            args=["powershell.exe"], returncode=0, stdout="null", stderr="",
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
                    _run_powershell("ConvertTo-Json -InputObject $null")


if __name__ == "__main__":
    unittest.main()
