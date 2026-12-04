"""Windows Plug and Play device-change notifications for DiskRescue.

The filter only observes WM_DEVICECHANGE messages. It never consumes them,
so Windows and Qt continue normal device-notification processing.
"""
import ctypes
import os
from ctypes import wintypes
from typing import Callable

from PySide6.QtCore import QAbstractNativeEventFilter


WM_DEVICECHANGE = 0x0219
DBT_DEVNODES_CHANGED = 0x0007
DBT_DEVICEARRIVAL = 0x8000
DBT_DEVICEREMOVECOMPLETE = 0x8004

DEVICE_CHANGE_CODES = frozenset({
    DBT_DEVNODES_CHANGED,
    DBT_DEVICEARRIVAL,
    DBT_DEVICEREMOVECOMPLETE,
})
WINDOWS_EVENT_TYPES = frozenset({
    "windows_generic_MSG",
    "windows_dispatcher_MSG",
})


def is_relevant_device_change(message_id: int, event_code: int) -> bool:
    """Return whether a native Windows message means disk inventory may change."""
    return (
        int(message_id) == WM_DEVICECHANGE
        and int(event_code) in DEVICE_CHANGE_CODES
    )


class _WindowsMSG(ctypes.Structure):
    """Pointer-compatible Win32 MSG structure (including x64 alignment)."""

    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("message", ctypes.c_uint32),
        ("wParam", ctypes.c_size_t),
        ("lParam", ctypes.c_ssize_t),
        ("time", ctypes.c_uint32),
        ("pt", wintypes.POINT),
        ("lPrivate", ctypes.c_uint32),
    ]


class WindowsDeviceChangeEventFilter(QAbstractNativeEventFilter):
    """Observe WM_DEVICECHANGE without blocking the native message."""

    def __init__(self, callback: Callable[[int], None]):
        super().__init__()
        self._callback = callback
        self._enabled = os.name == "nt"

    @staticmethod
    def _event_type_name(event_type) -> str:
        try:
            return bytes(event_type).decode("ascii", errors="ignore")
        except (TypeError, ValueError):
            return str(event_type)

    def nativeEventFilter(self, event_type, message):
        if not self._enabled:
            return False
        if self._event_type_name(event_type) not in WINDOWS_EVENT_TYPES:
            return False
        try:
            address = int(message)
            if not address:
                return False
            native_message = ctypes.cast(
                address, ctypes.POINTER(_WindowsMSG)
            ).contents
            message_id = int(native_message.message)
            event_code = int(native_message.wParam)
            if is_relevant_device_change(message_id, event_code):
                self._callback(event_code)
        except (AttributeError, OSError, TypeError, ValueError, ctypes.ArgumentError):
            # Native event inspection must never break Qt's normal message loop.
            return False
        except Exception:
            return False
        return False
