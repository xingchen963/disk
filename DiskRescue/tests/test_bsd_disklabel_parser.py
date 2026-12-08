import struct
import unittest

from diskrescue.disk_layout import _detect_partition_table
from diskrescue.partition.tables.bsd import (
    DISKMAGIC,
    parse_bsd_disklabel,
)


class MemoryDisk:
    def __init__(self, size):
        self.data = bytearray(size)
        self.error = ""

    def read(self, offset, length):
        if offset < 0 or offset >= len(self.data) or length <= 0:
            return b""
        return bytes(self.data[offset:offset + length])


class BSDDisklabelParserTests(unittest.TestCase):
    SECTOR = 512
    TOTAL_SECTORS = 10000
    LABEL_OFFSET = SECTOR
    PARTITION_OFFSET = 148
    PARTITION_SIZE = 16

    def make_disk(self, offset=None, endian="<", version=0, nparts=8):
        disk = MemoryDisk(self.TOTAL_SECTORS * self.SECTOR)
        if offset is None:
            offset = self.LABEL_OFFSET

        label_size = self.PARTITION_OFFSET + nparts * self.PARTITION_SIZE
        label = bytearray(label_size)
        struct.pack_into(endian + "I", label, 0, DISKMAGIC)
        struct.pack_into(endian + "H", label, 4, 4)  # SCSI
        label[8:24] = b"test-disk".ljust(16, b"\x00")
        label[24:40] = b"DISKRESCUE".ljust(16, b"\x00")
        struct.pack_into(endian + "I", label, 40, self.SECTOR)
        struct.pack_into(endian + "I", label, 44, 32)
        struct.pack_into(endian + "I", label, 48, 4)
        struct.pack_into(endian + "I", label, 52, 1000)
        struct.pack_into(endian + "I", label, 56, 128)
        struct.pack_into(endian + "I", label, 60, self.TOTAL_SECTORS)
        struct.pack_into(endian + "I", label, 132, DISKMAGIC)
        struct.pack_into(endian + "H", label, 138, nparts)
        struct.pack_into(endian + "I", label, 140, 8192)
        struct.pack_into(endian + "I", label, 144, 65536)
        struct.pack_into(endian + "H", label, 114, version)

        self.write_partition(label, 0, 64, 100, 7, endian)
        self.write_partition(label, 1, 164, 200, 1, endian)
        # The conventional whole-disk 'c' entry is commonly unused. The
        # parser should not expose it as a data partition.
        self.write_partition(label, 2, 0, self.TOTAL_SECTORS, 0, endian)

        checksum = self.xor_words(label, endian)
        struct.pack_into(endian + "H", label, 136, checksum)
        disk.data[offset:offset + label_size] = label
        return disk, label_size

    @staticmethod
    def write_partition(label, index, start, size, fstype, endian="<",
                        start_high=0, size_high=0):
        entry_offset = 148 + index * 16
        struct.pack_into(endian + "II", label, entry_offset, size, start)
        if struct.unpack_from(endian + "H", label, 114)[0] == 1:
            struct.pack_into(
                endian + "HH", label, entry_offset + 8, start_high, size_high
            )
        else:
            struct.pack_into(endian + "I", label, entry_offset + 8, 2048)
        label[entry_offset + 12] = fstype
        label[entry_offset + 13] = 8
        struct.pack_into(endian + "H", label, entry_offset + 14, 16)

    @staticmethod
    def xor_words(data, endian):
        value = 0
        for offset in range(0, len(data), 2):
            value ^= struct.unpack_from(endian + "H", data, offset)[0]
        return value

    def test_valid_freebsd_style_label_at_sector_one(self):
        disk, _ = self.make_disk()
        parsed = parse_bsd_disklabel(disk, len(disk.data), self.SECTOR)

        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["style"], "BSD Disklabel")
        self.assertTrue(parsed["metadata"]["geometry_verified"], parsed["metadata"]["warnings"])
        self.assertTrue(parsed["metadata"]["checksum_valid"])
        self.assertEqual(parsed["metadata"]["label_offset_bytes"], self.SECTOR)
        self.assertEqual(parsed["metadata"]["disk_name"], "test-disk")
        self.assertEqual(
            [item["BSDPartitionLetter"] for item in parsed["partitions"]],
            ["a", "b"],
        )
        self.assertEqual(
            [item["PartitionTypeName"] for item in parsed["partitions"]],
            ["4.2BSD", "swap"],
        )
        self.assertEqual(
            [item["Offset"] for item in parsed["partitions"]],
            [64 * self.SECTOR, 164 * self.SECTOR],
        )
        self.assertEqual(
            [item["Size"] for item in parsed["partitions"]],
            [100 * self.SECTOR, 200 * self.SECTOR],
        )
        self.assertEqual(
            parsed["metadata"]["metadata_extents"],
            [{"start_bytes": self.SECTOR, "size_bytes": self.SECTOR}],
        )

    def test_legacy_label_at_byte_offset_64_is_supported(self):
        disk, _ = self.make_disk(offset=64)
        parsed = parse_bsd_disklabel(disk, len(disk.data), self.SECTOR)
        self.assertEqual(parsed["style"], "BSD Disklabel")
        self.assertTrue(parsed["metadata"]["geometry_verified"])
        self.assertEqual(parsed["metadata"]["label_offset_bytes"], 64)

    def test_big_endian_magic_and_checksum_are_supported(self):
        disk, _ = self.make_disk(endian=">")
        parsed = parse_bsd_disklabel(disk, len(disk.data), self.SECTOR)
        self.assertEqual(parsed["style"], "BSD Disklabel")
        self.assertEqual(parsed["metadata"]["byte_order"], "big")
        self.assertTrue(parsed["metadata"]["checksum_valid"])

    def test_invalid_xor_checksum_retains_candidates_but_blocks_verification(self):
        disk, _ = self.make_disk()
        disk.data[self.LABEL_OFFSET + 24] ^= 1
        parsed = parse_bsd_disklabel(disk, len(disk.data), self.SECTOR)
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertFalse(parsed["metadata"]["checksum_valid"])
        self.assertEqual(len(parsed["partitions"]), 2)
        self.assertTrue(any("XOR checksum" in item
                            for item in parsed["metadata"]["warnings"]))

    def test_secondary_magic_mismatch_is_not_claimed_as_a_disklabel(self):
        disk, _ = self.make_disk()
        struct.pack_into("<I", disk.data, self.LABEL_OFFSET + 132, 0)
        parsed = parse_bsd_disklabel(disk, len(disk.data), self.SECTOR)
        self.assertIsNone(parsed)

    def test_partition_array_count_is_bounded(self):
        disk, _ = self.make_disk(nparts=8)
        struct.pack_into("<H", disk.data, self.LABEL_OFFSET + 138, 53)
        parsed = parse_bsd_disklabel(disk, len(disk.data), self.SECTOR)
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(any("exceeds the parser limit" in item
                            for item in parsed["metadata"]["warnings"]))

    def test_partition_past_disk_end_is_rejected(self):
        disk, _ = self.make_disk()
        self.write_partition(memoryview(disk.data)[self.LABEL_OFFSET:], 0,
                             self.TOTAL_SECTORS - 10, 100, 7)
        # Recalculate the checksum after changing the partition entry.
        start = self.LABEL_OFFSET
        label_size = self.PARTITION_OFFSET + 8 * self.PARTITION_SIZE
        label = bytearray(disk.data[start:start + label_size])
        struct.pack_into("<H", label, 136, 0)
        checksum = self.xor_words(label, "<")
        struct.pack_into("<H", label, 136, checksum)
        disk.data[start:start + label_size] = label

        parsed = parse_bsd_disklabel(disk, len(disk.data), self.SECTOR)
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertEqual(len(parsed["partitions"]), 1)
        self.assertTrue(any("exceeds the physical disk capacity" in item
                            for item in parsed["metadata"]["warnings"]))

    def test_overlapping_partitions_are_detected(self):
        disk, _ = self.make_disk()
        start = self.LABEL_OFFSET
        self.write_partition(memoryview(disk.data)[start:], 1, 100, 100, 1)
        label_size = self.PARTITION_OFFSET + 8 * self.PARTITION_SIZE
        label = bytearray(disk.data[start:start + label_size])
        struct.pack_into("<H", label, 136, 0)
        struct.pack_into("<H", label, 136, self.xor_words(label, "<"))
        disk.data[start:start + label_size] = label

        parsed = parse_bsd_disklabel(disk, len(disk.data), self.SECTOR)
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(any("overlaps a previous partition" in item
                            for item in parsed["metadata"]["warnings"]))

    def test_partition_overlapping_label_metadata_is_detected(self):
        disk, _ = self.make_disk()
        start = self.LABEL_OFFSET
        self.write_partition(memoryview(disk.data)[start:], 0, 1, 10, 7)
        label_size = self.PARTITION_OFFSET + 8 * self.PARTITION_SIZE
        label = bytearray(disk.data[start:start + label_size])
        struct.pack_into("<H", label, 136, 0)
        struct.pack_into("<H", label, 136, self.xor_words(label, "<"))
        disk.data[start:start + label_size] = label

        parsed = parse_bsd_disklabel(disk, len(disk.data), self.SECTOR)
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(any("disklabel metadata sector" in item
                            for item in parsed["metadata"]["warnings"]))

    def test_device_sector_size_mismatch_blocks_verified_geometry(self):
        disk, _ = self.make_disk()
        parsed = parse_bsd_disklabel(
            disk, len(disk.data), 4096, label_offsets=[self.LABEL_OFFSET]
        )
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(any("differs from the device logical sector size" in item
                            for item in parsed["metadata"]["warnings"]))

    def test_openbsd_version_one_uses_extended_partition_fields(self):
        disk = MemoryDisk(2 * 1024 * 1024)
        offset = self.LABEL_OFFSET
        nparts = 4
        label_size = self.PARTITION_OFFSET + nparts * self.PARTITION_SIZE
        label = bytearray(label_size)
        struct.pack_into("<I", label, 0, DISKMAGIC)
        struct.pack_into("<I", label, 132, DISKMAGIC)
        struct.pack_into("<I", label, 40, self.SECTOR)
        struct.pack_into("<H", label, 138, nparts)
        struct.pack_into("<I", label, 60, 1000)
        struct.pack_into("<H", label, 112, 1)
        struct.pack_into("<H", label, 114, 1)
        self.write_partition(label, 0, 64, 100, 7, "<", start_high=1)
        struct.pack_into("<H", label, 136, self.xor_words(label, "<"))
        disk.data[offset:offset + label_size] = label

        parsed = parse_bsd_disklabel(
            disk, ((1 << 32) + 500) * self.SECTOR, self.SECTOR
        )
        self.assertTrue(parsed["metadata"]["supports_64bit_partition_extents"])
        self.assertEqual(
            parsed["partitions"][0]["Offset"],
            ((1 << 32) + 64) * self.SECTOR,
        )
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(any("declared disk size exceeds" in item
                            for item in parsed["metadata"]["warnings"]))

    def test_unsupported_label_version_blocks_geometry_verification(self):
        disk, _ = self.make_disk(version=2)
        parsed = parse_bsd_disklabel(disk, len(disk.data), self.SECTOR)
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(any("version 2 is not supported" in item
                            for item in parsed["metadata"]["warnings"]))

    def test_detector_propagates_verified_bsd_disklabel(self):
        disk, _ = self.make_disk()
        style, partitions, source, metadata = _detect_partition_table(
            disk,
            {
                "LogicalSectorSize": self.SECTOR,
                "Size": len(disk.data),
                "PartitionStyle": "RAW",
            },
        )
        self.assertEqual(style, "BSD Disklabel")
        self.assertIn("XOR", source)
        self.assertEqual(len(partitions), 2)
        self.assertTrue(metadata["geometry_verified"])

    def test_standalone_label_is_checked_before_empty_mbr_boot_signature(self):
        disk, _ = self.make_disk()
        disk.data[510:512] = b"\x55\xAA"

        style, partitions, source, metadata = _detect_partition_table(
            disk,
            {
                "LogicalSectorSize": self.SECTOR,
                "Size": len(disk.data),
                "PartitionStyle": "RAW",
            },
        )
        self.assertEqual(style, "BSD Disklabel")
        self.assertEqual(len(partitions), 2)
        self.assertIn("XOR", source)
        self.assertTrue(metadata["geometry_verified"])

    def test_unrecognized_disk_is_not_claimed_as_bsd(self):
        disk = MemoryDisk(1024 * 1024)
        self.assertIsNone(parse_bsd_disklabel(disk, len(disk.data), self.SECTOR))

    def test_multiple_valid_label_locations_are_reported_as_ambiguous(self):
        disk, _ = self.make_disk(offset=64)
        second_disk, _ = self.make_disk(offset=self.LABEL_OFFSET)
        disk.data[self.LABEL_OFFSET:] = second_disk.data[self.LABEL_OFFSET:]
        parsed = parse_bsd_disklabel(disk, len(disk.data), self.SECTOR)
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(any("ambiguous" in item
                            for item in parsed["metadata"]["warnings"]))


    def test_nested_freebsd_disklabel_uses_slice_relative_offsets(self):
        parent_start_lba = 2048
        parent_size_sectors = 6000
        total_sectors = 10000
        parent_start = parent_start_lba * self.SECTOR

        label_disk, label_size = self.make_disk()
        label = bytearray(label_disk.data[self.LABEL_OFFSET:self.LABEL_OFFSET + label_size])
        struct.pack_into("<I", label, 60, parent_size_sectors)
        struct.pack_into("<H", label, 136, 0)
        struct.pack_into("<H", label, 136, self.xor_words(label, "<"))

        disk = MemoryDisk(total_sectors * self.SECTOR)
        # MBR primary partition 1, FreeBSD type 0xA5.
        entry = 446
        disk.data[entry + 4] = 0xA5
        struct.pack_into("<II", disk.data, entry + 8, parent_start_lba, parent_size_sectors)
        disk.data[510:512] = b"\\x55\\xAA"
        # BSD label is at block 1 within the FreeBSD slice.
        label_offset = parent_start + self.SECTOR
        disk.data[label_offset:label_offset + label_size] = label

        style, parts, source, metadata = _detect_partition_table(
            disk,
            {
                "LogicalSectorSize": self.SECTOR,
                "Size": len(disk.data),
                "PartitionStyle": "RAW",
            },
        )

        self.assertEqual(style, "MBR")
        self.assertIn("BSD", source)
        self.assertTrue(metadata["geometry_verified"], metadata["warnings"])
        self.assertEqual(metadata["nested_partition_tables"][0]["style"], "BSD Disklabel")
        self.assertEqual(metadata["nested_partition_count"], 2)
        parent = next(part for part in parts if part.get("PartitionNumber") == 1)
        self.assertTrue(parent["IsContainer"])
        children = [part for part in parts if part.get("IsNestedPartition")]
        self.assertEqual(len(children), 2)
        self.assertEqual([part["BSDPartitionLetter"] for part in children], ["a", "b"])
        self.assertEqual(
            [part["Offset"] for part in children],
            [
                parent_start + 64 * self.SECTOR,
                parent_start + 164 * self.SECTOR,
            ],
        )
        self.assertEqual(
            [part["PartitionDisplayNumber"] for part in children],
            ["1/a", "1/b"],
        )

    def test_nested_openbsd_disklabel_keeps_absolute_offsets(self):
        parent_start_lba = 2048
        parent_size_sectors = 6000
        total_sectors = 10000
        parent_start = parent_start_lba * self.SECTOR

        label_disk, label_size = self.make_disk()
        label = bytearray(label_disk.data[self.LABEL_OFFSET:self.LABEL_OFFSET + label_size])
        # OpenBSD-style MBR slice uses absolute disk-sector offsets. Set the
        # data extents to the physical-disk sector locations, not slice-relative.
        for index, start in ((0, parent_start_lba + 64), (1, parent_start_lba + 164)):
            struct.pack_into("<I", label, self.PARTITION_OFFSET + index * 16 + 4, start)
        struct.pack_into("<I", label, 60, total_sectors)
        struct.pack_into("<H", label, 136, 0)
        struct.pack_into("<H", label, 136, self.xor_words(label, "<"))

        disk = MemoryDisk(total_sectors * self.SECTOR)
        entry = 446
        disk.data[entry + 4] = 0xA6
        struct.pack_into("<II", disk.data, entry + 8, parent_start_lba, parent_size_sectors)
        disk.data[510:512] = b"\\x55\\xAA"
        label_offset = parent_start + self.SECTOR
        disk.data[label_offset:label_offset + label_size] = label

        style, parts, _source, metadata = _detect_partition_table(
            disk,
            {
                "LogicalSectorSize": self.SECTOR,
                "Size": len(disk.data),
                "PartitionStyle": "RAW",
            },
        )

        self.assertEqual(style, "MBR")
        self.assertTrue(metadata["geometry_verified"], metadata["warnings"])
        children = [part for part in parts if part.get("IsNestedPartition")]
        self.assertEqual(len(children), 2)
        self.assertEqual(
            [part["Offset"] for part in children],
            [
                (parent_start_lba + 64) * self.SECTOR,
                (parent_start_lba + 164) * self.SECTOR,
            ],
        )

if __name__ == "__main__":
    unittest.main()
