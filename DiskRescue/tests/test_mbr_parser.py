import struct
import unittest

from diskrescue.disk_layout import (\n    MBR_TYPE_NAMES, _detect_partition_table, _parse_mbr,\n    _reconcile_partition_sources,\n)
from diskrescue.partition.tables.mbr import parse_mbr


class MemoryDisk:
    def __init__(self, sectors, sector_size=512):
        self.sector_size = sector_size
        self.data = bytearray(sectors * sector_size)
        self.error = ""

    def read(self, offset, length):
        if offset < 0 or offset >= len(self.data) or length <= 0:
            return b""
        return bytes(self.data[offset:offset + length])


class MBRParserTests(unittest.TestCase):
    SECTOR = 512
    TOTAL = 10000

    def make_disk(self):
        disk = MemoryDisk(self.TOTAL, self.SECTOR)
        disk.data[510:512] = b"\x55\xAA"
        return disk

    @staticmethod
    def write_entry(sector, slot, part_type, start_lba, sectors, boot=0):
        offset = 446 + slot * 16
        sector[offset] = boot
        sector[offset + 4] = part_type
        struct.pack_into("<II", sector, offset + 8, start_lba, sectors)

    def write_mbr_entry(self, disk, slot, part_type, start_lba, sectors, boot=0):
        self.write_entry(disk.data, slot, part_type, start_lba, sectors, boot)

    def write_ebr(self, disk, ebr_lba, data_type=0x83, data_relative=1,
                  data_sectors=100, link_type=0, link_relative=0,
                  link_sectors=0, boot=0, signature=True):
        offset = ebr_lba * self.SECTOR
        sector = memoryview(disk.data)[offset:offset + self.SECTOR]
        if signature:
            sector[510:512] = b"\x55\xAA"
        self.write_entry(sector, 0, data_type, data_relative, data_sectors, boot)
        self.write_entry(sector, 1, link_type, link_relative, link_sectors)

    def make_two_logical_partition_disk(self):
        disk = self.make_disk()
        self.write_mbr_entry(disk, 0, 0x0F, 1000, 3000)
        self.write_ebr(
            disk, 1000, 0x83, 1, 100, 0x0F, 1000, 2000
        )
        self.write_ebr(disk, 2000, 0x07, 1, 200)
        return disk

    def test_single_primary_partition_is_verified(self):
        disk = self.make_disk()
        self.write_mbr_entry(disk, 0, 0x07, 2048, 4096, 0x80)
        parsed = parse_mbr(disk, self.SECTOR, len(disk.data), MBR_TYPE_NAMES)
        self.assertEqual(parsed["style"], "MBR")
        self.assertTrue(parsed["metadata"]["geometry_verified"])
        self.assertEqual(len(parsed["partitions"]), 1)
        part = parsed["partitions"][0]
        self.assertEqual(part["PartitionNumber"], 1)
        self.assertEqual(part["Offset"], 2048 * self.SECTOR)
        self.assertEqual(part["Size"], 4096 * self.SECTOR)
        self.assertTrue(part["IsBoot"])
        self.assertIn("NTFS", part["PartitionTypeName"])

    def test_all_four_primary_slots_keep_their_original_numbers(self):
        disk = self.make_disk()
        for slot, start in enumerate((100, 300, 500, 700)):
            self.write_mbr_entry(disk, slot, 0x83, start, 100)
        parsed = parse_mbr(disk, self.SECTOR, len(disk.data), MBR_TYPE_NAMES)
        self.assertTrue(parsed["metadata"]["geometry_verified"])
        self.assertEqual(
            [part["PartitionNumber"] for part in parsed["partitions"]],
            [1, 2, 3, 4],
        )

    def test_overlapping_primary_partitions_are_rejected(self):
        disk = self.make_disk()
        self.write_mbr_entry(disk, 0, 0x83, 100, 250)
        self.write_mbr_entry(disk, 1, 0x07, 300, 100)
        parsed = parse_mbr(disk, self.SECTOR, len(disk.data), MBR_TYPE_NAMES)
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(any("overlap" in item for item in parsed["metadata"]["warnings"]))

    def test_out_of_disk_partition_is_not_returned_as_a_valid_partition(self):
        disk = self.make_disk()
        self.write_mbr_entry(disk, 0, 0x83, self.TOTAL - 10, 20)
        parsed = parse_mbr(disk, self.SECTOR, len(disk.data), MBR_TYPE_NAMES)
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertEqual(parsed["partitions"], [])
        self.assertTrue(any("outside the disk" in item for item in parsed["metadata"]["warnings"]))

    def test_invalid_boot_indicator_blocks_geometry_verification(self):
        disk = self.make_disk()
        self.write_mbr_entry(disk, 0, 0x83, 100, 100, 0x7F)
        parsed = parse_mbr(disk, self.SECTOR, len(disk.data), MBR_TYPE_NAMES)
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(any("boot indicator" in item for item in parsed["metadata"]["warnings"]))

    def test_fourth_primary_entry_and_mbr_type_are_preserved(self):
        disk = self.make_disk()
        self.write_mbr_entry(disk, 3, 0xAF, 100, 100)
        parsed = parse_mbr(disk, self.SECTOR, len(disk.data), MBR_TYPE_NAMES)
        self.assertEqual(parsed["partitions"][0]["PartitionNumber"], 4)
        self.assertEqual(parsed["partitions"][0]["MbrType"], "0xAF")
        self.assertEqual(parsed["partitions"][0]["PartitionTypeName"], "Apple HFS/HFS+")

    def test_extended_partition_and_two_ebr_logical_partitions_are_verified(self):
        disk = self.make_two_logical_partition_disk()
        parsed = parse_mbr(disk, self.SECTOR, len(disk.data), MBR_TYPE_NAMES)
        self.assertEqual(parsed["style"], "MBR")
        self.assertTrue(parsed["metadata"]["geometry_verified"], parsed["metadata"]["warnings"])
        self.assertEqual(parsed["metadata"]["ebr_count"], 2)
        self.assertEqual(parsed["metadata"]["logical_partition_count"], 2)
        self.assertEqual(
            [part["PartitionNumber"] for part in parsed["partitions"]],
            [5, 6],
        )
        self.assertEqual(
            [part["Offset"] for part in parsed["partitions"]],
            [1001 * self.SECTOR, 2001 * self.SECTOR],
        )
        self.assertTrue(all(part["IsLogical"] for part in parsed["partitions"]))
        self.assertIn(
            {"start_bytes": 1000 * self.SECTOR, "size_bytes": self.SECTOR},
            parsed["metadata"]["metadata_extents"],
        )
        self.assertIn(
            {"start_bytes": 2000 * self.SECTOR, "size_bytes": self.SECTOR},
            parsed["metadata"]["metadata_extents"],
        )

    def test_legacy_mbr_wrapper_remains_compatible(self):
        disk = self.make_disk()
        self.write_mbr_entry(disk, 0, 0x07, 2048, 4096)
        first_sector = bytes(disk.data[:self.SECTOR])
        parsed = _parse_mbr(disk, self.SECTOR, first_sector)
        self.assertIsNotNone(parsed)
        partitions, style = parsed
        self.assertEqual(style, "MBR")
        self.assertEqual(len(partitions), 1)

    def test_unmatched_windows_partition_disables_verified_geometry(self):
        raw = [{
            "PartitionNumber": 1, "Offset": 1024 * 1024,
            "Size": 8 * 1024 * 1024, "PartitionTypeName": "Linux",
        }]
        windows = [
            {
                "PartitionNumber": 1, "Offset": 1024 * 1024,
                "Size": 8 * 1024 * 1024, "DriveLetter": "D",
            },
            {
                "PartitionNumber": 2, "Offset": 16 * 1024 * 1024,
                "Size": 4 * 1024 * 1024, "DriveLetter": "E",
            },
        ]
        metadata = {"geometry_verified": True, "warnings": []}
        parts, result_metadata = _reconcile_partition_sources(raw, windows, metadata)
        self.assertEqual(len(parts), 2)
        self.assertFalse(result_metadata["geometry_verified"])
        self.assertTrue(any("could not be matched" in item
                            for item in result_metadata["warnings"]))

    def test_windows_only_partitions_cannot_be_marked_as_raw_verified(self):
        windows = [{
            "PartitionNumber": 1, "Offset": 1024 * 1024,
            "Size": 8 * 1024 * 1024, "DriveLetter": "D",
        }]
        metadata = {"geometry_verified": True, "warnings": []}
        parts, result_metadata = _reconcile_partition_sources([], windows, metadata)
        self.assertEqual(len(parts), 1)
        self.assertFalse(result_metadata["geometry_verified"])

    def test_detector_propagates_verified_mbr_geometry(self):
        disk = self.make_two_logical_partition_disk()
        style, partitions, source, metadata = _detect_partition_table(
            disk,
            {
                "LogicalSectorSize": self.SECTOR,
                "Size": len(disk.data),
                "PartitionStyle": "MBR",
            },
        )
        self.assertEqual(style, "MBR")
        self.assertIn("EBR", source)
        self.assertEqual(len(partitions), 2)
        self.assertTrue(metadata["geometry_verified"])
        self.assertEqual(metadata["logical_partition_count"], 2)

    def test_ebr_loop_is_detected_and_never_verified(self):
        disk = self.make_disk()
        self.write_mbr_entry(disk, 0, 0x0F, 1000, 3000)
        self.write_ebr(disk, 1000, 0x83, 1, 100, 0x0F, 1000, 2000)
        self.write_ebr(disk, 2000, 0x83, 1, 100, 0x0F, 0, 3000)
        parsed = parse_mbr(disk, self.SECTOR, len(disk.data), MBR_TYPE_NAMES)
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(any("loop detected" in item for item in parsed["metadata"]["warnings"]))

    def test_invalid_ebr_signature_blocks_verification(self):
        disk = self.make_disk()
        self.write_mbr_entry(disk, 0, 0x0F, 1000, 3000)
        self.write_ebr(disk, 1000, signature=False)
        parsed = parse_mbr(disk, self.SECTOR, len(disk.data), MBR_TYPE_NAMES)
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(any("invalid signature" in item for item in parsed["metadata"]["warnings"]))

    def test_logical_partition_cannot_escape_extended_partition(self):
        disk = self.make_disk()
        self.write_mbr_entry(disk, 0, 0x0F, 1000, 3000)
        self.write_ebr(disk, 1000, 0x83, 2900, 200)
        parsed = parse_mbr(disk, self.SECTOR, len(disk.data), MBR_TYPE_NAMES)
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertEqual(parsed["partitions"], [])
        self.assertTrue(any("outside the extended partition" in item
                            for item in parsed["metadata"]["warnings"]))

    def test_multiple_extended_partitions_are_rejected(self):
        disk = self.make_disk()
        self.write_mbr_entry(disk, 0, 0x0F, 1000, 2000)
        self.write_mbr_entry(disk, 1, 0x05, 4000, 2000)
        self.write_ebr(disk, 1000)
        self.write_ebr(disk, 4000)
        parsed = parse_mbr(disk, self.SECTOR, len(disk.data), MBR_TYPE_NAMES)
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertEqual(len(parsed["metadata"]["extended_partitions"]), 2)
        self.assertTrue(any("more than one extended" in item
                            for item in parsed["metadata"]["warnings"]))

    def test_primary_partition_cannot_overlap_extended_container(self):
        disk = self.make_disk()
        self.write_mbr_entry(disk, 0, 0x0F, 1000, 3000)
        self.write_mbr_entry(disk, 1, 0x83, 1500, 100)
        self.write_ebr(disk, 1000)
        parsed = parse_mbr(disk, self.SECTOR, len(disk.data), MBR_TYPE_NAMES)
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(any("overlaps extended partition" in item
                            for item in parsed["metadata"]["warnings"]))

    def test_ebr_next_link_outside_extended_partition_is_rejected(self):
        disk = self.make_disk()
        self.write_mbr_entry(disk, 0, 0x0F, 1000, 3000)
        self.write_ebr(disk, 1000, 0x83, 1, 100, 0x0F, 4000, 100)
        parsed = parse_mbr(disk, self.SECTOR, len(disk.data), MBR_TYPE_NAMES)
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(any("points outside" in item
                            for item in parsed["metadata"]["warnings"]))

    def test_ebr_unsupported_extra_slots_are_reported(self):
        disk = self.make_disk()
        self.write_mbr_entry(disk, 0, 0x0F, 1000, 3000)
        self.write_ebr(disk, 1000)
        ebr_view = memoryview(disk.data)[1000 * self.SECTOR:(1000 + 1) * self.SECTOR]
        self.write_entry(ebr_view, 2, 0x83, 1, 50)
        parsed = parse_mbr(disk, self.SECTOR, len(disk.data), MBR_TYPE_NAMES)
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(any("unsupported entry slot 3" in item
                            for item in parsed["metadata"]["warnings"]))

    def test_more_than_one_hundred_twenty_eight_ebr_entries_is_bounded(self):
        disk = self.make_disk()
        ext_start, ext_sectors = 100, 9000
        self.write_mbr_entry(disk, 0, 0x0F, ext_start, ext_sectors)
        # Each EBR points to the next EBR; the final link remains in-range.
        for index in range(129):
            ebr_lba = ext_start + index * 2
            next_lba = ebr_lba + 2
            if index < 128:
                self.write_ebr(
                    disk, ebr_lba, 0, 0, 0, 0x0F,
                    next_lba - ext_start,
                    ext_start + ext_sectors - next_lba,
                )
            else:
                self.write_ebr(disk, ebr_lba, 0, 0, 0)
        parsed = parse_mbr(disk, self.SECTOR, len(disk.data), MBR_TYPE_NAMES)
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(any("128 logical-partition safety limit" in item
                            for item in parsed["metadata"]["warnings"]))

    def test_disk_without_mbr_signature_is_not_claimed_as_mbr(self):
        disk = MemoryDisk(self.TOTAL, self.SECTOR)
        self.assertIsNone(parse_mbr(disk, self.SECTOR, len(disk.data), MBR_TYPE_NAMES))


if __name__ == "__main__":
    unittest.main()
