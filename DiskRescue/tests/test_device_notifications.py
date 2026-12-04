import ctypes
import unittest
from unittest.mock import patch

from diskrescue.smartctl import Device, windows_disk_identity
from diskrescue.workbench import DeviceInventoryWorker
from diskrescue.device_notifications import (
    WindowsDeviceChangeEventFilter,
    _WindowsMSG,
    DBT_DEVICEARRIVAL,
    DBT_DEVICEREMOVECOMPLETE,
    DBT_DEVNODES_CHANGED,
    WM_DEVICECHANGE,
    is_relevant_device_change,
)


class DeviceNotificationTests(unittest.TestCase):
    def test_inventory_worker_probes_only_new_disks(self):
        existing = {
            "Number": 0, "FriendlyName": "Internal SSD",
            "SerialNumber": "SYS-001", "UniqueId": "INTERNAL-UID",
            "Size": 1000,
        }
        added = {
            "Number": 2, "FriendlyName": "USB SSD",
            "SerialNumber": "USB-002", "UniqueId": "USB-002-UID",
            "Size": 2000, "DeviceID": r"\\.\PhysicalDrive2",
        }
        discovered = Device(
            name=r"\\.\PhysicalDrive2",
            model="USB SSD",
            serial="USB-002",
            capacity_bytes=2000,
            windows_disk_number=2,
            unique_id="USB-002-UID",
            inventory_key=windows_disk_identity(added),
        )
        received = []
        worker = DeviceInventoryWorker({windows_disk_identity(existing)})
        worker.inventory_ready.connect(
            lambda rows, devices: received.append((rows, devices))
        )
        with patch("diskrescue.workbench.list_windows_disks", return_value=[existing, added]), \
             patch("diskrescue.workbench.discover_device_from_windows_disk", return_value=discovered) as discover:
            worker.run()

        discover.assert_called_once_with(added)
        self.assertEqual(len(received), 1)
        self.assertEqual(len(received[0][1]), 1)
        self.assertEqual(received[0][1][0].windows_disk_number, 2)

    def test_device_arrival_triggers_inventory_refresh(self):
        self.assertTrue(is_relevant_device_change(
            WM_DEVICECHANGE, DBT_DEVICEARRIVAL
        ))

    def test_device_removal_complete_triggers_inventory_refresh(self):
        self.assertTrue(is_relevant_device_change(
            WM_DEVICECHANGE, DBT_DEVICEREMOVECOMPLETE
        ))

    def test_device_nodes_changed_triggers_inventory_refresh(self):
        self.assertTrue(is_relevant_device_change(
            WM_DEVICECHANGE, DBT_DEVNODES_CHANGED
        ))

    def test_other_windows_messages_are_ignored(self):
        self.assertFalse(is_relevant_device_change(0x0010, DBT_DEVICEARRIVAL))

    def test_unrelated_device_change_codes_are_ignored(self):
        self.assertFalse(is_relevant_device_change(WM_DEVICECHANGE, 0x8001))


    def test_native_filter_forwards_storage_change_and_does_not_consume_message(self):
        received = []
        event_filter = WindowsDeviceChangeEventFilter(received.append)
        event_filter._enabled = True

        native_message = _WindowsMSG()
        native_message.message = WM_DEVICECHANGE
        native_message.wParam = DBT_DEVICEARRIVAL

        result = event_filter.nativeEventFilter(
            b"windows_generic_MSG", ctypes.addressof(native_message)
        )

        self.assertFalse(result)
        self.assertEqual(received, [DBT_DEVICEARRIVAL])


if __name__ == "__main__":
    unittest.main()
