import unittest

from diskrescue.disk_layout import _detect_partition_table
from test_gpt_parser import GPTParserTests


class GPTDiskLayoutAdapterTests(unittest.TestCase):
    def test_detector_returns_verified_geometry_and_metadata_extents(self):
        fixture = GPTParserTests()
        disk = fixture.make_disk()
        style, partitions, source, metadata = _detect_partition_table(
            disk,
            {"LogicalSectorSize": 512, "Size": len(disk.data), "PartitionStyle": "GPT"},
        )
        self.assertEqual(style, "GPT")
        self.assertEqual(len(partitions), 1)
        self.assertIn("CRC32", source)
        self.assertTrue(metadata["geometry_verified"])
        self.assertGreaterEqual(len(metadata["metadata_extents"]), 5)
