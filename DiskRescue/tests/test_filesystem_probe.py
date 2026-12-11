import struct
import unittest

from diskrescue.partition.filesystems import (
    get_filesystem_capabilities,
    probe_filesystem_bytes,
    probe_partition_filesystem,
)


class FilesystemProbeTests(unittest.TestCase):
    def test_ntfs_signature_only_and_valid_geometry(self):
        data = bytearray(4096)
        data[3:11] = b"NTFS    "
        candidate = probe_filesystem_bytes(data)
        self.assertEqual(candidate["filesystem"], "NTFS")
        self.assertEqual(candidate["validation"], "signature_only")
        struct.pack_into("<H", data, 11, 512)
        data[13] = 8
        struct.pack_into("<Q", data, 40, 4096)
        checked = probe_filesystem_bytes(data, partition_size=4096 * 512)
        self.assertEqual(checked["validation"], "header_sanity_checked")

    def test_exfat_header_geometry(self):
        data = bytearray(4096)
        data[3:11] = b"EXFAT   "
        struct.pack_into("<Q", data, 72, 4096)
        struct.pack_into("<I", data, 80, 24)
        struct.pack_into("<I", data, 84, 16)
        struct.pack_into("<I", data, 88, 56)
        struct.pack_into("<I", data, 92, 100)
        struct.pack_into("<I", data, 96, 2)
        data[108], data[109], data[110] = 9, 0, 1
        data[510:512] = b"\x55\xaa"
        result = probe_filesystem_bytes(data, partition_size=4096 * 512)
        self.assertEqual(result["filesystem"], "exFAT")
        self.assertEqual(result["validation"], "header_sanity_checked")

    def test_fat_classification_uses_bpb_geometry(self):
        data = bytearray(512)
        struct.pack_into("<H", data, 11, 512)
        data[13] = 1
        struct.pack_into("<H", data, 14, 1)
        data[16] = 2
        struct.pack_into("<H", data, 17, 512)
        struct.pack_into("<H", data, 19, 2000)
        data[21] = 0xF8
        struct.pack_into("<H", data, 22, 8)
        data[510:512] = b"\x55\xaa"
        result = probe_filesystem_bytes(data, partition_size=2000 * 512)
        self.assertEqual(result["filesystem"], "FAT12")
        self.assertEqual(result["validation"], "header_sanity_checked")

    def test_ext4_magic_remains_identifiable_without_full_geometry(self):
        data = bytearray(4096)
        struct.pack_into("<H", data, 1080, 0xEF53)
        struct.pack_into("<I", data, 1100, 1)
        struct.pack_into("<I", data, 1120, 0x40)
        result = probe_filesystem_bytes(data)
        self.assertEqual(result["filesystem"], "ext4")
        self.assertEqual(result["validation"], "signature_only")

    def test_xfs_signature_candidate(self):
        data = bytearray(4096)
        data[:4] = b"XFSB"
        result = probe_filesystem_bytes(data)
        self.assertEqual(result["filesystem"], "XFS")
        self.assertEqual(result["validation"], "signature_only")

    def test_btrfs_signature_candidate(self):
        data = bytearray(131072)
        data[0x10040:0x10048] = b"_BHRfS_M"
        result = probe_filesystem_bytes(data)
        self.assertEqual(result["filesystem"], "Btrfs")

    def test_apfs_signature_candidate(self):
        data = bytearray(4096)
        data[32:36] = b"NXSB"
        result = probe_filesystem_bytes(data)
        self.assertEqual(result["filesystem"], "Apple APFS")

    def test_supported_operations_include_signature_detection(self):
        capabilities = get_filesystem_capabilities("NTFS")
        self.assertIn("signature_detection", capabilities.supported_operations)
        self.assertNotIn("file_content_read", capabilities.supported_operations)

    def test_runtime_windows_operations_match_supported_operations(self):
        result = probe_partition_filesystem(
            lambda offset, length: b"",
            1024 * 1024,
            windows_filesystem="NTFS",
            windows_mounted=True,
        )
        operations = result["capabilities"]["supported_operations"]
        self.assertIn("signature_detection", operations)
        self.assertIn("windows_volume_browse", operations)
        self.assertIn("metadata_read", operations)
        self.assertIn("directory_browse", operations)
        self.assertIn("file_content_read", operations)
        self.assertNotIn("raw_file_content_read", operations)
        self.assertNotIn("repair", operations)
        self.assertNotIn("format", operations)

    def test_hfs_plus_catalog_metadata_not_raw_file_content(self):
        data = bytearray(4096)
        data[1024:1026] = b"H+"
        result = probe_filesystem_bytes(data)
        capabilities = result["capabilities"]
        self.assertTrue(capabilities["metadata_read"])
        self.assertTrue(capabilities["directory_browse"])
        self.assertFalse(capabilities["file_content_read"])
        self.assertFalse(capabilities["raw_file_content_read"])

    def test_ufs1_superblock_candidate(self):
        data = bytearray(16 * 1024)
        struct.pack_into("<I", data, 8192 + 1372, 0x00011954)
        result = probe_filesystem_bytes(data)
        self.assertEqual(result["filesystem"], "UFS1/FFS")
        self.assertEqual(result["validation"], "signature_only")

    def test_ufs2_superblock_candidate(self):
        data = bytearray(80 * 1024)
        struct.pack_into("<I", data, 65536 + 1372, 0x19540119)
        result = probe_filesystem_bytes(data)
        self.assertEqual(result["filesystem"], "UFS2/FFS")

    def test_zfs_uberblock_candidate(self):
        data = bytearray(2 * 1024 * 1024)
        offset = 128 * 1024
        struct.pack_into("<Q", data, offset, 0x00BAB10C)
        struct.pack_into("<Q", data, offset + 8, 5000)
        struct.pack_into("<Q", data, offset + 16, 1)
        result = probe_filesystem_bytes(data)
        self.assertEqual(result["filesystem"], "ZFS")
        self.assertEqual(result["validation"], "signature_only")

    def test_partition_type_inference_is_low_confidence(self):
        result = probe_filesystem_bytes(bytes(4096), "Linux Swap 分区类型")
        self.assertEqual(result["validation"], "partition_type_inference")
        self.assertEqual(result["confidence"], "low")

    def test_windows_volume_wins_but_reports_conflicting_raw_candidate(self):
        data = bytearray(4096)
        data[3:11] = b"NTFS    "
        result = probe_partition_filesystem(
            lambda offset, length: data[offset:offset + length],
            len(data),
            windows_filesystem="exFAT",
            windows_mounted=True,
        )
        self.assertEqual(result["filesystem"], "exFAT")
        self.assertEqual(result["source"], "windows_volume")
        self.assertTrue(result["raw_candidate"])
        self.assertTrue(result["warnings"])
        self.assertTrue(result["capabilities"]["windows_volume_browse"])

    def test_mutating_capabilities_remain_disabled(self):
        capabilities = get_filesystem_capabilities("NTFS")
        for field in (
            "check", "format", "resize", "shrink", "grow", "change_label",
            "clone", "repair", "decrypt", "file_recovery",
        ):
            self.assertFalse(getattr(capabilities, field), field)
        self.assertFalse(capabilities.writable)

    def test_unknown_signature_is_not_guessed(self):
        self.assertIsNone(probe_filesystem_bytes(bytes(4096)))


if __name__ == "__main__":
    unittest.main()
