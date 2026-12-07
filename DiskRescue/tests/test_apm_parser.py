import struct
import unittest

from diskrescue.disk_layout import _detect_partition_table
from diskrescue.partition.tables.apm import parse_apm


class MemoryDisk:
    def __init__(self, size):
        self.data = bytearray(size)
        self.error = ""

    def read(self, offset, length):
        if offset < 0 or offset >= len(self.data) or length <= 0:
            return b""
        return bytes(self.data[offset:offset + length])


class APMParserTests(unittest.TestCase):
    BLOCK_SIZE = 512
    TOTAL_BLOCKS = 10000

    def make_disk(self, block_size=512, total_blocks=10000, map_count=3,
                  declared_blocks=None):
        disk = MemoryDisk(block_size * total_blocks)
        ddm = memoryview(disk.data)[:block_size]
        ddm[:2] = b"ER"
        struct.pack_into(">H", ddm, 2, block_size)
        struct.pack_into(
            ">I", ddm, 4,
            total_blocks if declared_blocks is None else declared_blocks,
        )
        return disk

    @staticmethod
    def write_entry(disk, block_size, index, map_count, start, count,
                    name, part_type, status=0x33, reserved=0):
        offset = (index + 1) * block_size
        entry = memoryview(disk.data)[offset:offset + block_size]
        entry[:2] = b"PM"
        struct.pack_into(">H", entry, 2, reserved)
        struct.pack_into(">I", entry, 4, map_count)
        struct.pack_into(">II", entry, 8, start, count)
        name_bytes = name.encode("mac_roman")[:32]
        type_bytes = part_type.encode("ascii")[:32]
        entry[16:48] = name_bytes.ljust(32, b"\x00")
        entry[48:80] = type_bytes.ljust(32, b"\x00")
        struct.pack_into(">I", entry, 88, status)

    def make_valid_disk(self):
        disk = self.make_disk(map_count=3)
        self.write_entry(
            disk, self.BLOCK_SIZE, 0, 3, 1, 3,
            "Apple partition map", "Apple_partition_map",
        )
        self.write_entry(
            disk, self.BLOCK_SIZE, 1, 3, 64, 512,
            "Macintosh HD", "Apple_HFS",
            status=0x33 | 0x80000000,
        )
        self.write_entry(
            disk, self.BLOCK_SIZE, 2, 3, 576, 1000,
            "Free space", "Apple_Free",
        )
        return disk

    def test_valid_map_extracts_data_partition_and_excludes_map_and_free_entries(self):
        disk = self.make_valid_disk()
        parsed = parse_apm(disk, len(disk.data))

        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["style"], "Apple Partition Map（APM）")
        self.assertTrue(parsed["metadata"]["geometry_verified"], parsed["metadata"]["warnings"])
        self.assertEqual(parsed["metadata"]["map_entry_count"], 3)
        self.assertTrue(parsed["metadata"]["apm_map_partition_valid"])
        self.assertEqual(parsed["metadata"]["free_entry_count"], 1)
        self.assertEqual(len(parsed["partitions"]), 1)

        partition = parsed["partitions"][0]
        self.assertEqual(partition["PartitionNumber"], 2)
        self.assertEqual(partition["PartitionName"], "Macintosh HD")
        self.assertEqual(partition["PartitionTypeName"], "Apple_HFS")
        self.assertEqual(partition["Offset"], 64 * self.BLOCK_SIZE)
        self.assertEqual(partition["Size"], 512 * self.BLOCK_SIZE)
        self.assertTrue(partition["IsBoot"])

        self.assertEqual(
            parsed["metadata"]["metadata_extents"],
            [
                {"start_bytes": 0, "size_bytes": self.BLOCK_SIZE},
                {"start_bytes": self.BLOCK_SIZE, "size_bytes": 3 * self.BLOCK_SIZE},
            ],
        )
        self.assertEqual(parsed["metadata"]["usable_start_bytes"], 4 * self.BLOCK_SIZE)
        self.assertEqual(parsed["metadata"]["usable_end_bytes"], len(disk.data))

    def test_non_512_device_block_size_is_supported(self):
        block_size = 2048
        disk = self.make_disk(block_size=block_size, total_blocks=100)
        self.write_entry(
            disk, block_size, 0, 2, 1, 2,
            "Partition map", "Apple_partition_map",
        )
        self.write_entry(
            disk, block_size, 1, 2, 4, 96,
            "CD volume", "Apple_HFS",
        )

        parsed = parse_apm(disk, len(disk.data))
        self.assertTrue(parsed["metadata"]["geometry_verified"], parsed["metadata"]["warnings"])
        self.assertEqual(parsed["metadata"]["block_size"], 2048)
        self.assertEqual(parsed["partitions"][0]["Offset"], 4 * 2048)
        self.assertEqual(parsed["partitions"][0]["Size"], 96 * 2048)

    def test_repeated_map_count_mismatch_blocks_geometry_verification(self):
        disk = self.make_valid_disk()
        entry_offset = 2 * self.BLOCK_SIZE
        struct.pack_into(">I", disk.data, entry_offset + 4, 2)

        parsed = parse_apm(disk, len(disk.data))
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(any("disagrees with the partition-map entry count" in item
                            for item in parsed["metadata"]["warnings"]))

    def test_invalid_entry_signature_blocks_geometry_verification(self):
        disk = self.make_valid_disk()
        disk.data[2 * self.BLOCK_SIZE:2 * self.BLOCK_SIZE + 2] = b"XX"

        parsed = parse_apm(disk, len(disk.data))
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertEqual(parsed["partitions"], [])
        self.assertTrue(any("invalid PM signature" in item
                            for item in parsed["metadata"]["warnings"]))

    def test_overlapping_partitions_are_reported_and_not_verified(self):
        disk = self.make_valid_disk()
        self.write_entry(
            disk, self.BLOCK_SIZE, 2, 3, 400, 100,
            "Overlapping volume", "Apple_HFS",
        )

        parsed = parse_apm(disk, len(disk.data))
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(any("overlaps a previous partition" in item
                            for item in parsed["metadata"]["warnings"]))

    def test_partition_outside_declared_device_bounds_is_rejected(self):
        disk = self.make_valid_disk()
        self.write_entry(
            disk, self.BLOCK_SIZE, 1, 3, 9900, 200,
            "Out of range", "Apple_HFS",
        )

        parsed = parse_apm(disk, len(disk.data))
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertEqual(parsed["partitions"], [])
        self.assertTrue(any("exceeds the declared device bounds" in item
                            for item in parsed["metadata"]["warnings"]))

    def test_missing_self_map_entry_blocks_geometry_verification(self):
        disk = self.make_disk(map_count=2)
        self.write_entry(
            disk, self.BLOCK_SIZE, 0, 2, 64, 512,
            "Macintosh HD", "Apple_HFS",
        )
        self.write_entry(
            disk, self.BLOCK_SIZE, 1, 2, 600, 100,
            "Other volume", "Apple_HFS",
        )

        parsed = parse_apm(disk, len(disk.data))
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(any("self-map entry is missing" in item
                            for item in parsed["metadata"]["warnings"]))

    def test_zero_ddm_block_count_keeps_candidates_but_is_not_verified(self):
        disk = self.make_disk(map_count=3, declared_blocks=0)
        self.write_entry(
            disk, self.BLOCK_SIZE, 0, 3, 1, 3,
            "Partition map", "Apple_partition_map",
        )
        self.write_entry(
            disk, self.BLOCK_SIZE, 1, 3, 64, 100,
            "Macintosh HD", "Apple_HFS",
        )
        self.write_entry(
            disk, self.BLOCK_SIZE, 2, 3, 164, 10,
            "Free space", "Apple_Free",
        )

        parsed = parse_apm(disk, len(disk.data))
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertEqual(len(parsed["partitions"]), 1)
        self.assertTrue(any("zero device block count" in item
                            for item in parsed["metadata"]["warnings"]))

    def test_oversized_map_is_bounded(self):
        block_size = 32768
        map_count = 513
        disk = self.make_disk(
            map_count=map_count, block_size=block_size, total_blocks=600
        )
        first_entry = memoryview(disk.data)[block_size:block_size + 512]
        first_entry[:2] = b"PM"
        struct.pack_into(">I", first_entry, 4, map_count)

        parsed = parse_apm(disk, len(disk.data))
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(any("memory limit" in item
                            for item in parsed["metadata"]["warnings"]))

    def test_unrecognized_disk_is_not_claimed_as_apm(self):
        disk = MemoryDisk(512 * 100)
        self.assertIsNone(parse_apm(disk, len(disk.data)))

    def test_detector_uses_strict_apm_metadata(self):
        disk = self.make_valid_disk()
        style, partitions, source, metadata = _detect_partition_table(
            disk,
            {
                "LogicalSectorSize": self.BLOCK_SIZE,
                "Size": len(disk.data),
                "PartitionStyle": "RAW",
            },
        )
        self.assertEqual(style, "Apple Partition Map（APM）")
        self.assertEqual(len(partitions), 1)
        self.assertIn("Driver Descriptor Record", source)
        self.assertTrue(metadata["geometry_verified"])
        self.assertEqual(metadata["map_entry_count"], 3)


if __name__ == "__main__":
    unittest.main()
