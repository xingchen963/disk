import json
import subprocess
import unittest
from unittest.mock import patch

from diskrescue.smartctl import (
    Device,
    can_safely_eject_device,
    device_identity_key,
    discover_device_from_windows_disk,
    read_smart,
    summarize,
    windows_disk_identity,
)


class SmartctlImportAndSummaryTests(unittest.TestCase):
    def test_windows_disk_identity_survives_disk_number_changes(self):
        first = {
            "Number": 2,
            "FriendlyName": "USB SSD",
            "SerialNumber": "SERIAL-123",
            "UniqueId": "USB\\\\DISK&VEN_TEST&PROD_DRIVE\\\\123",
            "Size": 1_000_000,
        }
        later = dict(first, Number=5)
        self.assertEqual(windows_disk_identity(first), windows_disk_identity(later))

    def test_windows_disk_zero_is_a_valid_identity(self):
        key = windows_disk_identity({
            "Number": 0,
            "FriendlyName": "System SSD",
            "Size": 1_000_000,
        })
        self.assertTrue(key.startswith("fallback:0:"))

    def test_targeted_discovery_reads_only_the_new_physical_drive(self):
        row = {
            "Number": 3,
            "DeviceID": r"\\.\PhysicalDrive3",
            "FriendlyName": "New USB SSD",
            "SerialNumber": "USB-NEW-3",
            "UniqueId": "USB-NEW-3-UID",
            "Size": 2_000_000,
            "BusType": "USB",
            "LogicalSectorSize": 512,
            "PhysicalSectorSize": 4096,
            "IsBoot": False,
            "IsSystem": False,
        }
        payload = {
            "model_name": "New USB SSD",
            "serial_number": "SMART-NEW-3",
            "user_capacity": {"bytes": 2_000_000},
        }
        with patch("diskrescue.smartctl.smartctl_path", return_value="smartctl.exe"), \
             patch("diskrescue.smartctl.read_smart", return_value=payload) as read_one:
            device = discover_device_from_windows_disk(row)

        read_one.assert_called_once()
        self.assertEqual(device.windows_disk_number, 3)
        self.assertTrue(device.smart_supported)
        self.assertEqual(device.cached_payload, payload)
        self.assertEqual(device.windows_serial, "USB-NEW-3")
        self.assertEqual(device.smart_serial, "SMART-NEW-3")
        self.assertEqual(device.serial, "SMART-NEW-3")
        self.assertEqual(device.logical_sector_size, 512)
        self.assertEqual(device.physical_sector_size, 4096)
        self.assertEqual(device_identity_key(device), windows_disk_identity(row))

    def test_required_public_functions_are_importable(self):
        self.assertTrue(callable(read_smart))
        self.assertTrue(callable(summarize))
        self.assertTrue(Device)

    def test_read_smart_accepts_json_even_when_smartctl_status_is_nonzero(self):
        payload = {
            "model_name": "Example NVMe",
            "serial_number": "TEST-001",
            "smart_status": {"passed": True},
        }
        completed = subprocess.CompletedProcess(
            args=["smartctl"],
            returncode=2,
            stdout=json.dumps(payload),
            stderr="SMART warning",
        )
        device = Device(name="PhysicalDrive0", device_type="nvme")
        with patch("diskrescue.smartctl.smartctl_path", return_value="smartctl.exe"), \
             patch("diskrescue.smartctl._run_json", return_value=(payload.copy(), completed)):
            result = read_smart(device)

        self.assertEqual(result["model_name"], "Example NVMe")
        self.assertEqual(result["_diskrescue_diagnostics"]["return_code"], 2)
        self.assertEqual(result["_diskrescue_diagnostics"]["stderr"], "SMART warning")

    def test_summarize_nvme_health_fields(self):
        payload = {
            "model_name": "Example NVMe",
            "serial_number": "TEST-002",
            "user_capacity": {"bytes": 1_000_000_000},
            "smart_status": {"passed": True},
            "nvme_smart_health_information_log": {
                "temperature": 39,
                "power_on_hours": 1234,
                "percentage_used": 4,
                "available_spare": 100,
                "unsafe_shutdowns": 2,
                "media_errors": 0,
                "data_units_read": 10,
                "data_units_written": 20,
            },
        }
        rows = summarize(payload)
        values = dict(rows)
        self.assertEqual(values["型号"], "Example NVMe")
        self.assertEqual(values["寿命已使用"], "4%")
        self.assertEqual(values["可用备用空间"], "100%")
        self.assertEqual(values["温度"], "39 °C")
        self.assertEqual(values["通电时间"], "1,234 小时")
        self.assertEqual(values["介质与数据完整性错误"], "0 次")
        self.assertIn("数据读取量", values)

    def test_unmatched_smart_alias_is_not_a_second_physical_disk(self):
        windows_rows = [
            {"Number": 0, "FriendlyName": "SSD A", "SerialNumber": "A1", "Size": 1000, "BusType": "NVMe"},
            {"Number": 1, "FriendlyName": "SSD B", "SerialNumber": "B1", "Size": 2000, "BusType": "NVMe"},
            {"Number": 2, "FriendlyName": "Kingston DataTraveler 3.0", "SerialNumber": "", "Size": 3000, "BusType": "USB"},
        ]
        scan_payload = {"devices": [{"name": "/dev/sdc", "type": "scsi", "protocol": "SCSI"}]}
        completed = subprocess.CompletedProcess(
            args=["smartctl"], returncode=0, stdout="", stderr=""
        )
        with patch("diskrescue.smartctl.list_windows_disks", return_value=windows_rows):
            with patch("diskrescue.smartctl.smartctl_path", return_value="smartctl.exe"):
                with patch("diskrescue.smartctl._run_json", return_value=(scan_payload, completed)):
                    with patch("diskrescue.smartctl.read_smart", return_value={
                        "model_name": "", "serial_number": "", "user_capacity": {"bytes": 0}
                    }):
                        from diskrescue.smartctl import discover_devices
                        devices = discover_devices()

        self.assertEqual(len(devices), 3)
        self.assertEqual([item.windows_disk_number for item in devices], [0, 1, 2])
        self.assertTrue(all(item.name != "/dev/sdc" for item in devices))


    def test_safe_eject_only_allows_non_system_removable_disks(self):
        usb = Device(
            name="PhysicalDrive2", windows_disk_number=2, bus_type="USB",
            is_boot=False, is_system=False,
        )
        allowed, reason = can_safely_eject_device(usb)
        self.assertTrue(allowed)
        self.assertEqual(reason, "")

        boot_usb = Device(
            name="PhysicalDrive0", windows_disk_number=0, bus_type="USB",
            is_boot=True, is_system=True,
        )
        allowed, reason = can_safely_eject_device(boot_usb)
        self.assertFalse(allowed)
        self.assertIn("系统", reason)

        internal = Device(
            name="PhysicalDrive1", windows_disk_number=1, bus_type="NVMe",
            is_boot=False, is_system=False,
        )
        allowed, reason = can_safely_eject_device(internal)
        self.assertFalse(allowed)
        self.assertIn("USB", reason)

    def test_safe_eject_fails_closed_when_boot_status_is_unknown(self):
        usb = Device(name="PhysicalDrive2", windows_disk_number=2, bus_type="USB")
        allowed, reason = can_safely_eject_device(usb)
        self.assertFalse(allowed)
        self.assertIn("系统", reason)


    def test_successful_empty_windows_inventory_does_not_resurrect_stale_smart_alias(self):
        scan_payload = {
            "devices": [
                {"name": "/dev/sdb", "type": "scsi", "protocol": "SCSI"},
            ]
        }
        completed = subprocess.CompletedProcess(
            args=["smartctl"], returncode=0, stdout="", stderr=""
        )
        with patch("diskrescue.smartctl.list_windows_disks", return_value=[]):
            with patch("diskrescue.smartctl.smartctl_path", return_value="smartctl.exe"):
                with patch("diskrescue.smartctl._run_json", return_value=(scan_payload, completed)) as run_json:
                    from diskrescue.smartctl import discover_devices
                    devices = discover_devices()
        self.assertEqual(devices, [])
        # No SMART scan is needed when Windows successfully reports no physical disks.
        run_json.assert_not_called()

    def test_smartctl_fallback_remains_available_when_windows_enumeration_fails(self):
        scan_payload = {
            "devices": [
                {"name": "/dev/sdb", "type": "scsi", "protocol": "SCSI"},
            ]
        }
        completed = subprocess.CompletedProcess(
            args=["smartctl"], returncode=0, stdout="", stderr=""
        )
        with patch("diskrescue.smartctl.list_windows_disks", side_effect=RuntimeError("Get-Disk unavailable")):
            with patch("diskrescue.smartctl.smartctl_path", return_value="smartctl.exe"):
                with patch("diskrescue.smartctl._run_json", return_value=(scan_payload, completed)):
                    with patch("diskrescue.smartctl.read_smart", return_value={
                        "model_name": "Fallback USB", "serial_number": "S1",
                        "user_capacity": {"bytes": 1024},
                    }):
                        from diskrescue.smartctl import discover_devices
                        devices = discover_devices()
        self.assertEqual(len(devices), 1)
        self.assertEqual(devices[0].name, "/dev/sdb")

if __name__ == "__main__":
    unittest.main()
