import unittest

from diskrescue.device_notifications import (
    DBT_DEVICEARRIVAL,
    DBT_DEVICEREMOVECOMPLETE,
    DBT_DEVNODES_CHANGED,
    WM_DEVICECHANGE,
    is_relevant_device_change,
)


class DeviceNotificationTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
