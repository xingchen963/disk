import hashlib
import struct
import unittest
import uuid
import zlib
from dataclasses import replace

from diskrescue.partition.models import (
    DiskIdentity,
    FreeExtent,
    Partition,
    PartitionLayout,
    PartitionRole,
    PartitionTableType,
)
from diskrescue.partition.recovery_simulation import (
    GPTRecoverySimulationError,
    simulate_gpt_backup_restore,
)
from diskrescue.partition.tables.gpt import parse_gpt
from diskrescue.partition.transaction import (
    BackupExtent,
    PartitionTableBackup,
    capture_partition_table_backup,
    _canonical_json,
)

SECTOR = 512
DISK_SIZE = 3_000_592_982_016
ENTRY_COUNT = 128
ENTRY_SIZE = 128
ENTRY_BYTES = ENTRY_COUNT * ENTRY_SIZE
ENTRY_SECTORS = (ENTRY_BYTES + SECTOR - 1) // SECTOR
TOTAL_LBAS = DISK_SIZE // SECTOR
PRIMARY_ENTRIES_LBA = 2
BACKUP_HEADER_LBA = TOTAL_LBAS - 1
BACKUP_ENTRIES_LBA = BACKUP_HEADER_LBA - ENTRY_SECTORS
FIRST_USABLE_LBA = 34
LAST_USABLE_LBA = BACKUP_ENTRIES_LBA - 1

EFI_GUID = "C12A7328-F81F-11D2-BA4B-00A0C93EC93B"
MSR_GUID = "E3C9E316-0B5C-4DB8-817D-F92DF00215AE"
BASIC_GUID = "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7"


class SparseFixtureDisk:
    def __init__(self, size_bytes):
        self.size_bytes = size_bytes
        self._segments = []

    def write(self, offset, data):
        self._segments.append((int(offset), bytes(data)))

    def read(self, offset, length):
        start = int(offset)
        count = int(length)
        if start < 0 or count < 0 or start + count > self.size_bytes:
            return b""
        output = bytearray(count)
        end = start + count
        for segment_start, payload in self._segments:
            segment_end = segment_start + len(payload)
            overlap_start = max(start, segment_start)
            overlap_end = min(end, segment_end)
            if overlap_start >= overlap_end:
                continue
            output_start = overlap_start - start
            payload_start = overlap_start - segment_start
            size = overlap_end - overlap_start
            output[output_start:output_start + size] = payload[payload_start:payload_start + size]
        return bytes(output)


def _guid_bytes(value):
    return uuid.UUID(value).bytes_le


def _write_gpt_header(disk, lba, current_lba, backup_lba, entries_lba,
                      entries_crc, disk_guid):
    header = bytearray(SECTOR)
    header[:8] = b"EFI PART"
    struct.pack_into("<I", header, 8, 0x00010000)
    struct.pack_into("<I", header, 12, 92)
    struct.pack_into("<Q", header, 24, current_lba)
    struct.pack_into("<Q", header, 32, backup_lba)
    struct.pack_into("<Q", header, 40, FIRST_USABLE_LBA)
    struct.pack_into("<Q", header, 48, LAST_USABLE_LBA)
    header[56:72] = uuid.UUID(disk_guid).bytes_le
    struct.pack_into("<Q", header, 72, entries_lba)
    struct.pack_into("<I", header, 80, ENTRY_COUNT)
    struct.pack_into("<I", header, 84, ENTRY_SIZE)
    struct.pack_into("<I", header, 88, entries_crc)
    struct.pack_into("<I", header, 16, zlib.crc32(header[:92]) & 0xFFFFFFFF)
    disk.write(lba * SECTOR, header)


def make_sparse_3tb_gpt():
    disk = SparseFixtureDisk(DISK_SIZE)

    mbr = bytearray(SECTOR)
    mbr[510:512] = b"\x55\xAA"
    protective = memoryview(mbr)[446:462]
    protective[4] = 0xEE
    struct.pack_into("<II", protective, 8, 1, min(TOTAL_LBAS - 1, 0xFFFFFFFF))
    disk.write(0, mbr)

    entries = bytearray(ENTRY_BYTES)
    specs = [
        (EFI_GUID, "11111111-1111-1111-1111-111111111111",
         1_048_576, 314_572_800, "EFI System"),
        (MSR_GUID, "22222222-2222-2222-2222-222222222222",
         315_621_376, 16_777_216, "Microsoft Reserved"),
        (BASIC_GUID, "33333333-3333-3333-3333-333333333333",
         332_398_592, 999_654_686_720, "Data F"),
        (BASIC_GUID, "44444444-4444-4444-4444-444444444444",
         999_987_085_312, 999_654_686_720, "Data G"),
    ]
    for index, (type_guid, unique_guid, offset, size, name) in enumerate(specs):
        entry_start = index * ENTRY_SIZE
        entry = memoryview(entries)[entry_start:entry_start + ENTRY_SIZE]
        entry[:16] = _guid_bytes(type_guid)
        entry[16:32] = _guid_bytes(unique_guid)
        first_lba = offset // SECTOR
        last_lba = (offset + size) // SECTOR - 1
        struct.pack_into("<Q", entry, 32, first_lba)
        struct.pack_into("<Q", entry, 40, last_lba)
        encoded_name = name.encode("utf-16le")
        entry[56:56 + len(encoded_name)] = encoded_name

    entries_crc = zlib.crc32(entries) & 0xFFFFFFFF
    disk_guid = "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"
    disk.write(PRIMARY_ENTRIES_LBA * SECTOR, entries)
    disk.write(BACKUP_ENTRIES_LBA * SECTOR, entries)
    _write_gpt_header(
        disk, 1, 1, BACKUP_HEADER_LBA, PRIMARY_ENTRIES_LBA,
        entries_crc, disk_guid,
    )
    _write_gpt_header(
        disk, BACKUP_HEADER_LBA, BACKUP_HEADER_LBA, 1,
        BACKUP_ENTRIES_LBA, entries_crc, disk_guid,
    )
    return disk


def make_source_layout_and_backup():
    disk = make_sparse_3tb_gpt()
    parsed = parse_gpt(disk, SECTOR, DISK_SIZE)
    if parsed is None or not parsed["metadata"]["geometry_verified"]:
        raise AssertionError("test GPT fixture failed its own parser verification")

    identity = DiskIdentity(
        device_path=r"\\.\PhysicalDrive2",
        model="ST3000DM 001-1ER166",
        serial="BB3931010220",
        size_bytes=DISK_SIZE,
        logical_sector_size=SECTOR,
        physical_sector_size=4096,
        platform="windows",
        bus_type="USB",
    )
    role_by_guid = {
        EFI_GUID: PartitionRole.EFI_SYSTEM,
        MSR_GUID: PartitionRole.MICROSOFT_RESERVED,
        BASIC_GUID: PartitionRole.DATA,
    }
    partitions = [
        Partition(
            number=int(row["PartitionNumber"]),
            start_bytes=int(row["Offset"]),
            size_bytes=int(row["Size"]),
            table_type=PartitionTableType.GPT,
            role=role_by_guid[row["PartitionTypeGuid"]],
            type_id=row["PartitionTypeGuid"],
            unique_id=row["PartitionUniqueGuid"],
            name=row["PartitionName"],
        )
        for row in parsed["partitions"]
    ]
    metadata = parsed["metadata"]
    layout = PartitionLayout(
        disk=identity,
        table_type=PartitionTableType.GPT,
        partitions=partitions,
        usable_start_bytes=metadata["usable_start_bytes"],
        usable_end_bytes=metadata["usable_end_bytes"],
        metadata_extents=[
            FreeExtent(item["start_bytes"], item["size_bytes"])
            for item in metadata["metadata_extents"]
        ],
        geometry_verified=True,
        max_partition_entries=metadata["entry_count"],
    )
    errors = layout.validate()
    if errors:
        raise AssertionError("test GPT layout is invalid: " + "; ".join(errors))
    backup = capture_partition_table_backup(layout, disk.read)
    return disk, layout, backup


def rehash_backup_with_extent_changes(backup, changes):
    """Build a validly checksummed backup containing intentionally altered bytes."""
    updated = []
    for extent in backup.extents:
        payload = bytes(changes.get(extent.start_bytes, extent.data))
        updated.append(BackupExtent(
            extent.start_bytes,
            extent.size_bytes,
            payload,
            hashlib.sha256(payload).hexdigest(),
        ))
    provisional = replace(
        backup,
        extents=tuple(updated),
        manifest_sha256="",
    )
    manifest = hashlib.sha256(_canonical_json(provisional._payload())).hexdigest()
    return replace(provisional, manifest_sha256=manifest)


class GPTRecoverySimulationTests(unittest.TestCase):
    def setUp(self):
        self.disk, self.layout, self.backup = make_source_layout_and_backup()

    def test_restores_realistic_3tb_gpt_to_sparse_memory_and_verifies_all_crcs(self):
        result = simulate_gpt_backup_restore(self.backup, self.layout)

        self.assertTrue(result.passed, result.blockers)
        self.assertEqual(result.result, "PASS")
        self.assertEqual(result.disk_size_bytes, DISK_SIZE)
        self.assertEqual(result.restored_extent_count, 5)
        self.assertEqual(result.restored_metadata_bytes, 34_304)
        self.assertEqual(len(result.restored_partitions), 4)
        self.assertEqual(
            [item["number"] for item in result.restored_partitions],
            [1, 2, 3, 4],
        )
        self.assertEqual(
            [item["start_bytes"] for item in result.restored_partitions],
            [1_048_576, 315_621_376, 332_398_592, 999_987_085_312],
        )
        self.assertEqual(
            [item["size_bytes"] for item in result.restored_partitions],
            [314_572_800, 16_777_216, 999_654_686_720, 999_654_686_720],
        )
        self.assertTrue(all(result.checks.values()))
        self.assertFalse(result.physical_disk_write_attempted)
        self.assertEqual(result.backend, "sparse in-memory virtual disk")

    def test_rejects_backup_from_a_different_physical_disk(self):
        other = replace(
            self.layout,
            disk=replace(self.layout.disk, serial="DIFFERENT-SERIAL"),
        )
        with self.assertRaisesRegex(GPTRecoverySimulationError, "serial"):
            simulate_gpt_backup_restore(self.backup, other)

    def test_rejects_a_backup_whose_manifest_or_extent_hash_was_not_resealed(self):
        first = self.backup.extents[0]
        damaged = bytearray(first.data)
        damaged[0] ^= 0x01
        broken_extent = replace(first, data=bytes(damaged))
        broken = replace(
            self.backup,
            extents=(broken_extent, *self.backup.extents[1:]),
        )
        with self.assertRaisesRegex(GPTRecoverySimulationError, "SHA-256"):
            simulate_gpt_backup_restore(broken, self.layout)

    def test_parser_detects_primary_entry_crc_failure_after_resealed_tampering(self):
        primary_entries = next(
            item for item in self.backup.extents
            if item.start_bytes == PRIMARY_ENTRIES_LBA * SECTOR
        )
        damaged = bytearray(primary_entries.data)
        damaged[56] ^= 0x01
        altered = rehash_backup_with_extent_changes(
            self.backup,
            {primary_entries.start_bytes: bytes(damaged)},
        )

        result = simulate_gpt_backup_restore(altered, self.layout)

        self.assertFalse(result.passed)
        self.assertFalse(result.checks["primary_entry_array_crc32"])
        self.assertTrue(result.checks["backup_entry_array_crc32"])
        self.assertIn(
            "primary_entry_array_crc32 check failed",
            result.blockers,
        )
        self.assertFalse(result.physical_disk_write_attempted)

    def test_parser_detects_crc_valid_but_different_primary_and_backup_tables(self):
        primary_entries = next(
            item for item in self.backup.extents
            if item.start_bytes == PRIMARY_ENTRIES_LBA * SECTOR
        )
        primary_header = next(
            item for item in self.backup.extents
            if item.start_bytes == SECTOR
        )
        altered_entries = bytearray(primary_entries.data)
        altered_entries[56] ^= 0x01

        header = bytearray(primary_header.data)
        struct.pack_into(
            "<I", header, 88,
            zlib.crc32(altered_entries) & 0xFFFFFFFF,
        )
        struct.pack_into("<I", header, 16, 0)
        struct.pack_into(
            "<I", header, 16,
            zlib.crc32(header[:92]) & 0xFFFFFFFF,
        )
        altered = rehash_backup_with_extent_changes(
            self.backup,
            {
                primary_entries.start_bytes: bytes(altered_entries),
                primary_header.start_bytes: bytes(header),
            },
        )

        result = simulate_gpt_backup_restore(altered, self.layout)

        self.assertFalse(result.passed)
        self.assertTrue(result.checks["primary_header_crc32"])
        self.assertTrue(result.checks["primary_entry_array_crc32"])
        self.assertTrue(result.checks["backup_header_crc32"])
        self.assertTrue(result.checks["backup_entry_array_crc32"])
        self.assertFalse(result.checks["primary_backup_consistency"])
        self.assertFalse(result.checks["geometry_verified"])

    def test_parser_rejects_protective_mbr_damage_even_when_backup_hashes_match(self):
        mbr = next(item for item in self.backup.extents if item.start_bytes == 0)
        damaged = bytearray(mbr.data)
        damaged[510:512] = b"\x00\x00"
        altered = rehash_backup_with_extent_changes(
            self.backup,
            {mbr.start_bytes: bytes(damaged)},
        )

        result = simulate_gpt_backup_restore(altered, self.layout)

        self.assertFalse(result.passed)
        self.assertFalse(result.checks["protective_mbr"])
        self.assertFalse(result.checks["geometry_verified"])

    def test_wrong_table_type_is_rejected_before_simulation(self):
        other = replace(self.backup, table_type="mbr")
        with self.assertRaisesRegex(GPTRecoverySimulationError, "does not support"):
            simulate_gpt_backup_restore(other, self.layout)


if __name__ == "__main__":
    unittest.main()
