import struct
import unittest
import uuid

from diskrescue.disk_layout import (
    _describe_pnp_veto,
    _get_immediate_parent_devnode,
    _detect_filesystem,
    _parse_apm,
    _parse_gpt,
    _parse_mbr,
)


class MemoryDisk:
    def __init__(self, size):
        self.data = bytearray(size)
        self.error = ""

    def read(self, offset, length):
        if offset < 0 or offset >= len(self.data):
            return b""
        return bytes(self.data[offset:offset + length])


class PartitionTableTests(unittest.TestCase):

    def test_mbr_partition_entry(self):
        disk = MemoryDisk(512 * 8192)
        first = memoryview(disk.data)[:512]
        first[510:512] = b"\x55\xAA"
        entry = first[446:462]
        entry[4] = 0x07
        struct.pack_into("<II", entry, 8, 2048, 4096)

        parsed = _parse_mbr(disk, 512, bytes(first))
        self.assertIsNotNone(parsed)
        partitions, style = parsed
        self.assertEqual(style, "MBR")
        self.assertEqual(len(partitions), 1)
        self.assertIn("NTFS", partitions[0]["PartitionTypeName"])
        self.assertEqual(partitions[0]["Offset"], 2048 * 512)

    def test_apple_partition_map(self):
        disk = MemoryDisk(512 * 10000)
        first = memoryview(disk.data)[:512]
        first[:2] = b"ER"
        struct.pack_into(">H", first, 2, 512)
        struct.pack_into(">I", first, 4, 10000)

        entry = memoryview(disk.data)[512:1024]
        entry[:2] = b"PM"
        struct.pack_into(">I", entry, 4, 2)
        struct.pack_into(">II", entry, 8, 1, 2)
        map_name = b"Partition map"
        map_type = b"Apple_partition_map"
        entry[16:16 + len(map_name)] = map_name
        entry[48:48 + len(map_type)] = map_type
        struct.pack_into(">I", entry, 88, 0x33)

        data_entry = memoryview(disk.data)[1024:1536]
        data_entry[:2] = b"PM"
        struct.pack_into(">I", data_entry, 4, 2)
        struct.pack_into(">II", data_entry, 8, 64, 512)
        name = b"Macintosh"
        part_type = b"Apple_HFS"
        data_entry[16:16 + len(name)] = name
        data_entry[48:48 + len(part_type)] = part_type
        struct.pack_into(">I", data_entry, 88, 0x33)

        parsed = _parse_apm(disk, bytes(first))
        self.assertIsNotNone(parsed)
        partitions, style = parsed
        self.assertEqual(style, "Apple Partition Map（APM）")
        self.assertEqual(len(partitions), 1)
        self.assertEqual(partitions[0]["PartitionName"], "Macintosh")
        self.assertEqual(partitions[0]["Offset"], 64 * 512)


class FileSystemSignatureTests(unittest.TestCase):
    def test_ntfs_signature(self):
        data = bytearray(4096)
        data[3:11] = b"NTFS    "
        self.assertEqual(_detect_filesystem(bytes(data))[0], "NTFS")

    def test_ext4_signature(self):
        data = bytearray(4096)
        struct.pack_into("<H", data, 1080, 0xEF53)
        struct.pack_into("<I", data, 1100, 1)
        struct.pack_into("<I", data, 1120, 0x40)
        self.assertEqual(_detect_filesystem(bytes(data))[0], "ext4")

    def test_xfs_signature(self):
        data = bytearray(4096)
        data[:4] = b"XFSB"
        self.assertEqual(_detect_filesystem(bytes(data))[0], "XFS")

    def test_btrfs_signature(self):
        data = bytearray(131072)
        data[0x10040:0x10048] = b"_BHRfS_M"
        self.assertEqual(_detect_filesystem(bytes(data))[0], "Btrfs")

    def test_luks_signature(self):
        data = bytearray(4096)
        data[:6] = b"LUKS\xBA\xBE"
        self.assertEqual(_detect_filesystem(bytes(data))[0], "LUKS 加密容器")

    def test_apfs_container_signature(self):
        data = bytearray(4096)
        data[32:36] = b"NXSB"
        self.assertEqual(_detect_filesystem(bytes(data))[0], "Apple APFS")

    def test_hfs_plus_volume_signature(self):
        data = bytearray(4096)
        data[1024:1026] = b"H+"
        self.assertEqual(_detect_filesystem(bytes(data))[0], "Apple HFS+")

    def test_hfsx_volume_signature(self):
        data = bytearray(4096)
        data[1024:1026] = b"HX"
        self.assertEqual(_detect_filesystem(bytes(data))[0], "Apple HFSX")


class SafeEjectDiagnosticTests(unittest.TestCase):
    def test_outstanding_open_does_not_claim_to_identify_a_process(self):
        message = _describe_pnp_veto(
            5,
            r"USBSTOR\Disk&Ven_KIOXIA&Prod_TransMemory&Rev_PMAP\ABC&0",
        )
        self.assertIn("未关闭的设备句柄", message)
        self.assertIn("没有提供占用进程名称", message)
        self.assertIn("关联设备实例", message)
        self.assertNotIn("占用方", message)

    def test_application_veto_labels_application_module(self):
        message = _describe_pnp_veto(3, "example.exe")
        self.assertIn("应用程序模块：example.exe", message)

    def test_service_veto_labels_service_name(self):
        message = _describe_pnp_veto(4, "SomeService")
        self.assertIn("服务名称：SomeService", message)

    def test_driver_veto_labels_driver_name(self):
        message = _describe_pnp_veto(7, "sample.sys")
        self.assertIn("驱动程序名称：sample.sys", message)

    def test_unknown_veto_type_is_reported_without_guessing(self):
        message = _describe_pnp_veto(999, "")
        self.assertIn("未知的 PnP 拒绝类型", message)


    def test_eject_uses_immediate_parent_without_capability_filter(self):
        import ctypes
        from ctypes import wintypes
        from types import SimpleNamespace

        class FakeFunction:
            def __init__(self, callback):
                self.callback = callback
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                return self.callback(*args)

        def get_parent(parent_ptr, devinst, flags):
            ctypes.cast(parent_ptr, ctypes.POINTER(wintypes.ULONG))[0] = 77
            return 0

        def get_device_id(devinst, buffer, length, flags):
            value = ctypes.create_unicode_buffer(r"USB\VID_0930&PID_6545\ABC123")
            ctypes.memmove(buffer, value, ctypes.sizeof(value))
            return 0

        cfgmgr = SimpleNamespace(
            CM_Get_Parent=FakeFunction(get_parent),
            CM_Get_Device_IDW=FakeFunction(get_device_id),
        )
        result = _get_immediate_parent_devnode(cfgmgr, 42)
        self.assertEqual(result, (77, r"USB\VID_0930&PID_6545\ABC123"))

    def test_eject_parent_lookup_failure_is_reported(self):
        from types import SimpleNamespace

        class FakeFunction:
            def __init__(self, callback):
                self.callback = callback
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                return self.callback(*args)

        cfgmgr = SimpleNamespace(
            CM_Get_Parent=FakeFunction(lambda *args: 5),
        )
        self.assertIsNone(_get_immediate_parent_devnode(cfgmgr, 42))


if __name__ == "__main__":
    unittest.main()
