import struct
import unittest
import uuid
import zlib

from diskrescue.disk_layout import _guid_name, _parse_gpt
from diskrescue.partition.tables.gpt import parse_gpt


class MemoryDisk:
    def __init__(self, size):
        self.data = bytearray(size)
        self.error = ""

    def read(self, offset, length):
        if offset < 0 or offset >= len(self.data):
            return b""
        return bytes(self.data[offset:offset + length])


class GPTParserTests(unittest.TestCase):
    SECTOR = 512
    TOTAL_SECTORS = 4096
    ENTRY_COUNT = 128
    ENTRY_SIZE = 128
    ENTRY_BYTES = ENTRY_COUNT * ENTRY_SIZE
    ENTRY_SECTORS = ENTRY_BYTES // SECTOR
    PRIMARY_ENTRIES_LBA = 2
    BACKUP_HEADER_LBA = TOTAL_SECTORS - 1
    BACKUP_ENTRIES_LBA = BACKUP_HEADER_LBA - ENTRY_SECTORS
    FIRST_USABLE_LBA = 34
    LAST_USABLE_LBA = TOTAL_SECTORS - ENTRY_SECTORS - 2

    def _write_header(self, disk, lba, current_lba, backup_lba,
                      entries_lba, entry_crc, disk_guid):
        header = bytearray(self.SECTOR)
        header[:8] = b"EFI PART"
        struct.pack_into("<I", header, 8, 0x00010000)
        struct.pack_into("<I", header, 12, 92)
        struct.pack_into("<Q", header, 24, current_lba)
        struct.pack_into("<Q", header, 32, backup_lba)
        struct.pack_into("<Q", header, 40, self.FIRST_USABLE_LBA)
        struct.pack_into("<Q", header, 48, self.LAST_USABLE_LBA)
        header[56:72] = disk_guid.bytes_le
        struct.pack_into("<Q", header, 72, entries_lba)
        struct.pack_into("<I", header, 80, self.ENTRY_COUNT)
        struct.pack_into("<I", header, 84, self.ENTRY_SIZE)
        struct.pack_into("<I", header, 88, entry_crc)
        struct.pack_into("<I", header, 16, zlib.crc32(header[:92]) & 0xFFFFFFFF)
        start = lba * self.SECTOR
        disk.data[start:start + self.SECTOR] = header

    def make_disk(self):
        disk = MemoryDisk(self.TOTAL_SECTORS * self.SECTOR)
        mbr = memoryview(disk.data)[:self.SECTOR]
        mbr[510:512] = b"\x55\xAA"
        protective = mbr[446:462]
        protective[4] = 0xEE
        struct.pack_into("<II", protective, 8, 1, self.TOTAL_SECTORS - 1)

        entries = bytearray(self.ENTRY_BYTES)
        entry = memoryview(entries)[:self.ENTRY_SIZE]
        entry[:16] = uuid.UUID("0FC63DAF-8483-4772-8E79-3D69D8477DE4").bytes_le
        entry[16:32] = uuid.UUID("11111111-2222-3333-4444-555555555555").bytes_le
        struct.pack_into("<Q", entry, 32, 2048)
        struct.pack_into("<Q", entry, 40, 3000)
        name = "Linux root".encode("utf-16le")
        entry[56:56 + len(name)] = name

        primary_start = self.PRIMARY_ENTRIES_LBA * self.SECTOR
        backup_start = self.BACKUP_ENTRIES_LBA * self.SECTOR
        disk.data[primary_start:primary_start + self.ENTRY_BYTES] = entries
        disk.data[backup_start:backup_start + self.ENTRY_BYTES] = entries
        entries_crc = zlib.crc32(entries) & 0xFFFFFFFF
        disk_guid = uuid.UUID("AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE")

        self._write_header(
            disk, 1, 1, self.BACKUP_HEADER_LBA,
            self.PRIMARY_ENTRIES_LBA, entries_crc, disk_guid,
        )
        self._write_header(
            disk, self.BACKUP_HEADER_LBA, self.BACKUP_HEADER_LBA, 1,
            self.BACKUP_ENTRIES_LBA, entries_crc, disk_guid,
        )
        return disk

    def test_primary_backup_headers_and_entry_arrays_are_verified(self):
        disk = self.make_disk()
        parsed = parse_gpt(disk, self.SECTOR, len(disk.data), _guid_name)
        self.assertEqual(parsed["style"], "GPT")
        metadata = parsed["metadata"]
        self.assertTrue(metadata["geometry_verified"])
        self.assertTrue(metadata["primary_header_crc_valid"])
        self.assertTrue(metadata["primary_entries_crc_valid"])
        self.assertTrue(metadata["backup_header_crc_valid"])
        self.assertTrue(metadata["backup_entries_crc_valid"])
        self.assertTrue(metadata["copies_consistent"])
        self.assertTrue(metadata["protective_mbr_valid"])
        self.assertTrue(metadata["protective_mbr_size_matches_disk"])
        self.assertFalse(metadata["protective_mbr_size_saturated"])
        self.assertEqual(metadata["usable_start_bytes"], self.FIRST_USABLE_LBA * self.SECTOR)
        self.assertEqual(metadata["usable_end_bytes"], (self.LAST_USABLE_LBA + 1) * self.SECTOR)
        self.assertEqual(len(parsed["partitions"]), 1)
        self.assertEqual(parsed["partitions"][0]["PartitionName"], "Linux root")

    def test_legacy_parse_gpt_wrapper_remains_compatible(self):
        parsed = _parse_gpt(self.make_disk(), self.SECTOR)
        self.assertIsNotNone(parsed)
        partitions, style = parsed
        self.assertEqual(style, "GPT")
        self.assertEqual(len(partitions), 1)
        self.assertEqual(partitions[0]["PartitionTypeName"], "Linux 文件系统分区")
        self.assertEqual(partitions[0]["PartitionName"], "Linux root")
        self.assertEqual(partitions[0]["Offset"], 2048 * self.SECTOR)

    def test_primary_header_crc_failure_falls_back_to_backup_but_is_not_write_safe(self):
        disk = self.make_disk()
        disk.data[self.SECTOR + 40] ^= 1
        parsed = parse_gpt(disk, self.SECTOR, len(disk.data), _guid_name)
        self.assertEqual(parsed["metadata"]["source_copy"], "backup")
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(parsed["metadata"]["backup_header_crc_valid"])
        self.assertEqual(len(parsed["partitions"]), 1)
        self.assertIn("主表损坏", parsed["style"])

    def test_backup_header_crc_failure_keeps_primary_readable_but_not_write_safe(self):
        disk = self.make_disk()
        backup_offset = self.BACKUP_HEADER_LBA * self.SECTOR
        disk.data[backup_offset + 40] ^= 1
        parsed = parse_gpt(disk, self.SECTOR, len(disk.data), _guid_name)
        self.assertEqual(parsed["metadata"]["source_copy"], "primary")
        self.assertTrue(parsed["metadata"]["primary_header_crc_valid"])
        self.assertFalse(parsed["metadata"]["backup_header_crc_valid"])
        self.assertFalse(parsed["metadata"]["geometry_verified"])

    def test_primary_entry_array_crc_failure_falls_back_to_backup(self):
        disk = self.make_disk()
        disk.data[self.PRIMARY_ENTRIES_LBA * self.SECTOR + 200] ^= 1
        parsed = parse_gpt(disk, self.SECTOR, len(disk.data), _guid_name)
        self.assertEqual(parsed["metadata"]["source_copy"], "backup")
        self.assertTrue(parsed["metadata"]["primary_header_crc_valid"])
        self.assertFalse(parsed["metadata"]["primary_entries_crc_valid"])
        self.assertTrue(parsed["metadata"]["backup_header_crc_valid"])
        self.assertTrue(parsed["metadata"]["backup_entries_crc_valid"])
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertEqual(len(parsed["partitions"]), 1)

    def test_partition_outside_usable_lba_range_is_rejected(self):
        disk = self.make_disk()
        first_lba_offset = self.PRIMARY_ENTRIES_LBA * self.SECTOR + 40
        backup_lba_offset = self.BACKUP_ENTRIES_LBA * self.SECTOR + 40
        struct.pack_into("<Q", disk.data, first_lba_offset, self.LAST_USABLE_LBA + 1)
        struct.pack_into("<Q", disk.data, backup_lba_offset, self.LAST_USABLE_LBA + 1)
        primary_entries = bytes(disk.data[
            self.PRIMARY_ENTRIES_LBA * self.SECTOR:
            self.PRIMARY_ENTRIES_LBA * self.SECTOR + self.ENTRY_BYTES
        ])
        backup_entries = bytes(disk.data[
            self.BACKUP_ENTRIES_LBA * self.SECTOR:
            self.BACKUP_ENTRIES_LBA * self.SECTOR + self.ENTRY_BYTES
        ])
        self.assertEqual(primary_entries, backup_entries)
        entries_crc = zlib.crc32(primary_entries) & 0xFFFFFFFF
        for header_lba, entries_lba in (
            (1, self.PRIMARY_ENTRIES_LBA),
            (self.BACKUP_HEADER_LBA, self.BACKUP_ENTRIES_LBA),
        ):
            offset = header_lba * self.SECTOR
            header = bytearray(disk.data[offset:offset + self.SECTOR])
            struct.pack_into("<Q", header, 72, entries_lba)
            struct.pack_into("<I", header, 88, entries_crc)
            struct.pack_into("<I", header, 16, 0)
            struct.pack_into("<I", header, 16, zlib.crc32(header[:92]) & 0xFFFFFFFF)
            disk.data[offset:offset + self.SECTOR] = header

        parsed = parse_gpt(disk, self.SECTOR, len(disk.data), _guid_name)
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(parsed["metadata"]["primary_header_crc_valid"])
        self.assertTrue(parsed["metadata"]["primary_entries_crc_valid"])
        self.assertTrue(parsed["metadata"]["backup_header_crc_valid"])
        self.assertTrue(parsed["metadata"]["backup_entries_crc_valid"])
        self.assertEqual(parsed["partitions"], [])
        self.assertTrue(any("usable-LBA" in item for item in parsed["metadata"]["warnings"]))

    def test_invalid_protective_mbr_prevents_write_verification(self):
        disk = self.make_disk()
        disk.data[510:512] = b"\x00\x00"
        parsed = parse_gpt(disk, self.SECTOR, len(disk.data), _guid_name)
        self.assertFalse(parsed["metadata"]["protective_mbr_valid"])
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertEqual(len(parsed["partitions"]), 1)

    def test_saturated_protective_mbr_size_is_accepted_with_warning(self):
        disk = self.make_disk()
        struct.pack_into("<I", disk.data, 446 + 12, 0xFFFFFFFF)
        parsed = parse_gpt(disk, self.SECTOR, len(disk.data), _guid_name)
        metadata = parsed["metadata"]
        self.assertTrue(metadata["protective_mbr_valid"])
        self.assertFalse(metadata["protective_mbr_size_matches_disk"])
        self.assertTrue(metadata["protective_mbr_size_saturated"])
        self.assertTrue(metadata["geometry_verified"])
        self.assertEqual(parsed["style"], "GPT")
        self.assertTrue(any("0xFFFFFFFF" in warning for warning in metadata["warnings"]))
        self.assertEqual(len(parsed["partitions"]), 1)

    def test_invalid_protective_mbr_length_blocks_write_verification(self):
        disk = self.make_disk()
        struct.pack_into("<I", disk.data, 446 + 12, 0)
        parsed = parse_gpt(disk, self.SECTOR, len(disk.data), _guid_name)
        self.assertFalse(parsed["metadata"]["protective_mbr_valid"])
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertEqual(len(parsed["partitions"]), 1)

    def test_different_primary_and_backup_partition_arrays_are_not_write_safe(self):
        disk = self.make_disk()
        backup_entry = self.BACKUP_ENTRIES_LBA * self.SECTOR
        disk.data[backup_entry + 200] ^= 1
        backup_array = bytes(disk.data[
            backup_entry:backup_entry + self.ENTRY_BYTES
        ])
        backup_crc = zlib.crc32(backup_array) & 0xFFFFFFFF
        header_offset = self.BACKUP_HEADER_LBA * self.SECTOR
        header = bytearray(disk.data[header_offset:header_offset + self.SECTOR])
        struct.pack_into("<I", header, 88, backup_crc)
        struct.pack_into("<I", header, 16, 0)
        struct.pack_into("<I", header, 16, zlib.crc32(header[:92]) & 0xFFFFFFFF)
        disk.data[header_offset:header_offset + self.SECTOR] = header

        parsed = parse_gpt(disk, self.SECTOR, len(disk.data), _guid_name)
        self.assertFalse(parsed["metadata"]["copies_consistent"])
        self.assertFalse(parsed["metadata"]["geometry_verified"])
        self.assertTrue(any(
            "different partition data" in item
            for item in parsed["metadata"]["warnings"]
        ))


if __name__ == "__main__":
    unittest.main()
