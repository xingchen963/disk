import ctypes
import unittest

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
