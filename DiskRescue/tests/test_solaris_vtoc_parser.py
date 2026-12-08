import struct
import unittest

from diskrescue.disk_layout import _detect_partition_table
from diskrescue.partition.tables.solaris_vtoc import (
    DKL_MAGIC,
    VTOC_SANITY,
    parse_solaris_vtoc,
)


class MemoryDisk:
    def __init__(self, size):
        self.data = bytearray(size)
        self.error = ""

    def read(self, offset, length):
        if offset < 0 or offset >= len(self.data) or length <= 0:
            return b""
        return bytes(self.data[offset:offset + length])


class SolarisVtocParserTests(unittest.TestCase):
    SECTOR = 512
    TOTAL_SECTORS = 10000

    @staticmethod
    def xor_words(label):
        value = 0
        for offset in range(0, 512, 2):
            value ^= struct.unpack_from(">H", label, offset)[0]
        return value

    def seal(self, label):
        struct.pack_into(">H", label, 508, DKL_MAGIC)
        struct.pack_into(">H", label, 510, 0)
        struct.pack_into(">H", label, 510, self.xor_words(label))
        self.assertEqual(self.xor_words(label), 0)

    def make_vtoc8(self, offset=0, total_sectors=None):
        if total_sectors is None:
            total_sectors = self.TOTAL_SECTORS
        disk = MemoryDisk(total_sectors * self.SECTOR)
        label = bytearray(512)
        label[:32] = b"SunOS test disk".ljust(32, b"\x00")
        struct.pack_into(">I", label, 128, 1)  # VTOC version
        label[132:140] = b"TESTVOL\x00"
        struct.pack_into(">H", label, 140, 3)
        # VTOC8 tag / flags table. Slice s1 is the whole-disk backup entry.
        struct.pack_into(">HH", label, 142, 2, 0)  # root
        struct.pack_into(">HH", label, 146, 5, 0)  # backup / whole disk
        struct.pack_into(">HH", label, 150, 3, 0)  # swap
        struct.pack_into(">I", label, 188, VTOC_SANITY)
        struct.pack_into(">H", label, 436, 4)  # heads
        struct.pack_into(">H", label, 438, 16)  # sectors per track
        # Slice start values are cylinders; sectors per cylinder = 4 * 16.
        struct.pack_into(">II", label, 444, 2, 64)
        struct.pack_into(">II", label, 452, 0, total_sectors)
        struct.pack_into(">II", label, 460, 4, 128)
        self.seal(label)
        disk.data[offset:offset + 512] = label
        return disk

    def make_vtoc16(self, offset=512, total_sectors=None):
        if total_sectors is None:
            total_sectors = self.TOTAL_SECTORS
        disk = MemoryDisk(total_sectors * self.SECTOR)
        label = bytearray(512)
        struct.pack_into(">I", label, 12, VTOC_SANITY)
        struct.pack_into(">I", label, 16, 1)
        label[20:28] = b"TESTVOL\x00"
        struct.pack_into(">H", label, 28, self.SECTOR)
        struct.pack_into(">H", label, 30, 3)
        # VTOC16 uses direct sector addresses in 12-byte partition records.
        struct.pack_into(">HHII", label, 72, 2, 0, 64, 100)
        struct.pack_into(">HHII", label, 84, 5, 0, 0, total_sectors)
        struct.pack_into(">HHII", label, 96, 3, 0, 256, 200)
        struct.pack_into(">I", label, 468, 4)  # heads
        struct.pack_into(">I", label, 472, 16)  # sectors per track
        self.seal(label)
        disk.data[offset:offset + 512] = label
        return disk

    def test_valid_vtoc8_uses_cylinder_based_offsets_and_ignores_backup_slice(self):
        disk = self.make_vtoc8()
        parsed = parse_solaris_vtoc(disk, len(disk.data), self.SECTOR)

        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["style"], "Solaris VTOC8")
        self.assertTrue(parsed["metadata"]["geometry_verified"], parsed["metadata"]["warnings"])
        self.assertTrue(parsed["metadata"]["checksum_valid"])
        self.assertEqual(parsed["metadata"]["label_offset_bytes"], 0)
        self.assertEqual(parsed["metadata"]["volume_name"], "TESTVOL")
        self.assertEqual(
            [part["SolarisSlice"] for part in parsed["partitions"]],
            ["s0", "s2"],
        )
        self.assertEqual(
            [part["Offset"] for part in parsed["partitions"]],
            [128 * self.SECTOR, 256 * self.SECTOR],
        )
        self.assertEqual(
            [part["Size"] for part in parsed["partitions"]],
            [64 * self.SECTOR, 200 * self.SECTOR],
        )
        self.assertEqual(parsed["metadata"]["sectors_per_cylinder"], 64)

    def test_valid_vtoc16_uses_direct_sector_offsets(self):
        disk = self.make_vtoc16()
        parsed = parse_solaris_vtoc(disk, len(disk.data), self.SECTOR)

        self.assertEqual(parsed["style"], "Solaris VTOC16")
        self.assertTrue(parsed["metadata"]["geometry_verified"], parsed["metadata"]["warnings"])
        self.assertEqual(parsed["metadata"]["label_offset_bytes"], self.SECTOR)
        self.assertEqual(
            [part["SolarisSlice"] for part in parsed["partitions"]],
            ["s0", "s2"],
        )
        self.assertEqual(
            [part["Offset"] for part in parsed["partitions"]],
            [64 * self.SECTOR, 256 * self.SECTOR],
        )

    def test_invalid_checksum_keeps_candidate_but_blocks_geometry_verification(self):
        disk = self.make_vtoc8()
        disk.data[20] ^= 0x01
        parsed = parse_solaris_vtoc(disk, len(disk.data), self.SECTOR)

        self.assertIsNotNone(parsed)
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertFalse(parsed["metadata"]["checksum_valid"])
        self.assertTrue(any("XOR checksum" in item for item in parsed["metadata"]["warnings"]))

    def test_vtoc8_zero_chs_geometry_blocks_verification(self):
        disk = self.make_vtoc8()
        struct.pack_into(">H", disk.data, 436, 0)
        label = bytearray(disk.data[:512])
        struct.pack_into(">H", label, 510, 0)
        struct.pack_into(">H", label, 510, self.xor_words(label))
        disk.data[:512] = label
        parsed = parse_solaris_vtoc(disk, len(disk.data), self.SECTOR)

        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(any("zero heads" in item for item in parsed["metadata"]["warnings"]))

    def test_vtoc16_sector_size_mismatch_blocks_verification(self):
        disk = self.make_vtoc16()
        struct.pack_into(">H", disk.data, 512 + 28, 4096)
        label = bytearray(disk.data[512:1024])
        struct.pack_into(">H", label, 510, 0)
        struct.pack_into(">H", label, 510, self.xor_words(label))
        disk.data[512:1024] = label
        parsed = parse_solaris_vtoc(disk, len(disk.data), self.SECTOR)

        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(any("differs from the device" in item
                            for item in parsed["metadata"]["warnings"]))

    def test_slice_beyond_disk_end_is_reported(self):
        disk = self.make_vtoc16()
        struct.pack_into(">I", disk.data, 512 + 76, self.TOTAL_SECTORS - 10)
        struct.pack_into(">I", disk.data, 512 + 80, 100)
        label = bytearray(disk.data[512:1024])
        struct.pack_into(">H", label, 510, 0)
        struct.pack_into(">H", label, 510, self.xor_words(label))
        disk.data[512:1024] = label
        parsed = parse_solaris_vtoc(disk, len(disk.data), self.SECTOR)

        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(any("beyond the physical disk" in item
                            for item in parsed["metadata"]["warnings"]))

    def test_overlapping_slices_are_reported(self):
        disk = self.make_vtoc16()
        struct.pack_into(">I", disk.data, 512 + 96 + 4, 100)
        label = bytearray(disk.data[512:1024])
        struct.pack_into(">H", label, 510, 0)
        struct.pack_into(">H", label, 510, self.xor_words(label))
        disk.data[512:1024] = label
        parsed = parse_solaris_vtoc(disk, len(disk.data), self.SECTOR)

        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(any("overlaps a previous slice" in item
                            for item in parsed["metadata"]["warnings"]))

    def test_vtoc16_partition_count_is_bounded(self):
        disk = self.make_vtoc16()
        struct.pack_into(">H", disk.data, 512 + 30, 17)
        label = bytearray(disk.data[512:1024])
        struct.pack_into(">H", label, 510, 0)
        struct.pack_into(">H", label, 510, self.xor_words(label))
        disk.data[512:1024] = label
        parsed = parse_solaris_vtoc(disk, len(disk.data), self.SECTOR)

        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(any("exceeds 16" in item for item in parsed["metadata"]["warnings"]))

    def test_both_label_locations_are_reported_as_ambiguous(self):
        disk = self.make_vtoc8()
        vtoc16 = self.make_vtoc16()
        disk.data[512:1024] = vtoc16.data[512:1024]
        parsed = parse_solaris_vtoc(disk, len(disk.data), self.SECTOR)

        self.assertEqual(parsed["style"], "Solaris VTOC（候选歧义）")
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertEqual(parsed["metadata"]["candidate_offsets"], [0, 512])

    def test_unrecognized_disk_is_not_claimed_as_vtoc(self):
        disk = MemoryDisk(1024 * 1024)
        self.assertIsNone(parse_solaris_vtoc(disk, len(disk.data), self.SECTOR))

    def test_detector_integrates_vtoc8_and_reports_validation_source(self):
        disk = self.make_vtoc8()
        style, partitions, source, metadata = _detect_partition_table(
            disk,
            {
                "LogicalSectorSize": self.SECTOR,
                "Size": len(disk.data),
                "PartitionStyle": "RAW",
            },
        )

        self.assertEqual(style, "Solaris VTOC8")
        self.assertIn("XOR", source)
        self.assertEqual(len(partitions), 2)
        self.assertTrue(metadata["geometry_verified"])


if __name__ == "__main__":
    unittest.main()
