import json
import struct
import tempfile
import unittest
import uuid
import zlib
from pathlib import Path

from diskrescue.partition.models import (
    DiskIdentity,
    FreeExtent,
    Partition,
    PartitionLayout,
    PartitionRole,
    PartitionTableType,
)
from diskrescue.partition.tables.gpt import parse_gpt
from diskrescue.partition.transaction import capture_partition_table_backup
from diskrescue.partition.gpt_transaction import (
    JOURNAL_COMMITTED,
    JOURNAL_RECOVERY_REQUIRED,
    JOURNAL_ROLLED_BACK,
    FileGPTJournalStore,
    InMemoryGPTJournalStore,
    SparseMemoryVirtualDisk,
    VirtualDiskOnlyError,
    recover_interrupted_gpt_restore,
    restore_gpt_backup_to_virtual_disk,
)

SECTOR = 512
DISK_SIZE = 64 * 1024 * 1024
TOTAL_LBAS = DISK_SIZE // SECTOR
ENTRY_COUNT = 128
ENTRY_SIZE = 128
ENTRY_BYTES = ENTRY_COUNT * ENTRY_SIZE
ENTRY_SECTORS = ENTRY_BYTES // SECTOR
PRIMARY_ENTRIES_LBA = 2
BACKUP_HEADER_LBA = TOTAL_LBAS - 1
BACKUP_ENTRIES_LBA = BACKUP_HEADER_LBA - ENTRY_SECTORS
FIRST_USABLE_LBA = 34
LAST_USABLE_LBA = BACKUP_ENTRIES_LBA - 1
TYPE_GUID = "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7"
UNIQUE_GUID = "11111111-2222-3333-4444-555555555555"


class FixtureDisk:
    def __init__(self):
        self.size_bytes = DISK_SIZE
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
            out_start = overlap_start - start
            in_start = overlap_start - segment_start
            size = overlap_end - overlap_start
            output[out_start:out_start + size] = payload[in_start:in_start + size]
        return bytes(output)


def _make_header(current_lba, backup_lba, entries_lba, entries_crc):
    header = bytearray(SECTOR)
    header[:8] = b"EFI PART"
    struct.pack_into("<I", header, 8, 0x00010000)
    struct.pack_into("<I", header, 12, 92)
    struct.pack_into("<Q", header, 24, current_lba)
    struct.pack_into("<Q", header, 32, backup_lba)
    struct.pack_into("<Q", header, 40, FIRST_USABLE_LBA)
    struct.pack_into("<Q", header, 48, LAST_USABLE_LBA)
    header[56:72] = uuid.UUID("AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE").bytes_le
    struct.pack_into("<Q", header, 72, entries_lba)
    struct.pack_into("<I", header, 80, ENTRY_COUNT)
    struct.pack_into("<I", header, 84, ENTRY_SIZE)
    struct.pack_into("<I", header, 88, entries_crc)
    struct.pack_into("<I", header, 16, zlib.crc32(header[:92]) & 0xFFFFFFFF)
    return bytes(header)


def _make_verified_fixture():
    disk = FixtureDisk()
    mbr = bytearray(SECTOR)
    mbr[510:512] = b"\x55\xAA"
    mbr[446 + 4] = 0xEE
    struct.pack_into("<II", mbr, 446 + 8, 1, min(TOTAL_LBAS - 1, 0xFFFFFFFF))
    disk.write(0, mbr)

    entries = bytearray(ENTRY_BYTES)
    entry = memoryview(entries)[:ENTRY_SIZE]
    entry[:16] = uuid.UUID(TYPE_GUID).bytes_le
    entry[16:32] = uuid.UUID(UNIQUE_GUID).bytes_le
    first_lba = 2048
    last_lba = 4095
    struct.pack_into("<Q", entry, 32, first_lba)
    struct.pack_into("<Q", entry, 40, last_lba)
    name = "Virtual data".encode("utf-16le")
    entry[56:56 + len(name)] = name
    entries_crc = zlib.crc32(entries) & 0xFFFFFFFF

    disk.write(PRIMARY_ENTRIES_LBA * SECTOR, entries)
    disk.write(BACKUP_ENTRIES_LBA * SECTOR, entries)
    disk.write(
        SECTOR,
        _make_header(1, BACKUP_HEADER_LBA, PRIMARY_ENTRIES_LBA, entries_crc),
    )
    disk.write(
        BACKUP_HEADER_LBA * SECTOR,
        _make_header(BACKUP_HEADER_LBA, 1, BACKUP_ENTRIES_LBA, entries_crc),
    )

    parsed = parse_gpt(disk, SECTOR, DISK_SIZE)
    if parsed is None or not parsed["metadata"]["geometry_verified"]:
        raise AssertionError("synthetic GPT fixture is not valid")

    identity = DiskIdentity(
        device_path=r"\\.\VirtualDisk0",
        model="DiskRescue Virtual GPT",
        serial="VIRTUAL-GPT-001",
        size_bytes=DISK_SIZE,
        logical_sector_size=SECTOR,
        physical_sector_size=4096,
        bus_type="VIRTUAL",
        platform="test",
    )
    partition_row = parsed["partitions"][0]
    partition = Partition(
        number=1,
        start_bytes=int(partition_row["Offset"]),
        size_bytes=int(partition_row["Size"]),
        table_type=PartitionTableType.GPT,
        role=PartitionRole.DATA,
        type_id=partition_row["PartitionTypeGuid"],
        unique_id=partition_row["PartitionUniqueGuid"],
        name=partition_row["PartitionName"],
    )
    metadata = parsed["metadata"]
    layout = PartitionLayout(
        disk=identity,
        table_type=PartitionTableType.GPT,
        partitions=[partition],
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
        raise AssertionError("synthetic GPT layout is invalid: " + "; ".join(errors))
    backup = capture_partition_table_backup(layout, disk.read)
    return layout, backup


def _make_backend(layout, backup, *, fail_on_write_numbers=(), partial_failure_bytes=64):
    damaged = []
    for extent in backup.extents:
        payload = bytearray(extent.data)
        if extent.start_bytes == 0:
            payload[510:512] = b"\x00\x00"
        damaged.append((extent.start_bytes, bytes(payload)))
    return SparseMemoryVirtualDisk(
        size_bytes=layout.disk.size_bytes,
        logical_sector_size=layout.disk.logical_sector_size,
        physical_sector_size=layout.disk.physical_sector_size,
        device_path=layout.disk.device_path,
        model=layout.disk.model,
        serial=layout.disk.serial,
        initial_extents=damaged,
        fail_on_write_numbers=fail_on_write_numbers,
        partial_failure_bytes=partial_failure_bytes,
    )


class GPTVirtualTransactionTests(unittest.TestCase):
    def setUp(self):
        self.layout, self.backup = _make_verified_fixture()

    def test_restore_commits_in_backup_first_primary_second_pmbr_last_order(self):
        backend = _make_backend(self.layout, self.backup)
        store = InMemoryGPTJournalStore()
        result = restore_gpt_backup_to_virtual_disk(
            self.backup, self.layout, backend, journal_store=store
        )

        expected_order = (
            BACKUP_ENTRIES_LBA * SECTOR,
            BACKUP_HEADER_LBA * SECTOR,
            PRIMARY_ENTRIES_LBA * SECTOR,
            SECTOR,
            0,
        )
        self.assertEqual(result.status, JOURNAL_COMMITTED, result.blockers)
        self.assertTrue(result.passed)
        self.assertEqual(result.write_order_bytes, expected_order)
        self.assertEqual(tuple(offset for offset, _ in backend.write_log), expected_order)
        self.assertEqual(result.written_extent_count, 5)
        self.assertEqual(result.rollback_extent_count, 0)
        self.assertTrue(all(result.checks.values()))
        self.assertEqual(result.journal_state, JOURNAL_COMMITTED)
        self.assertFalse(result.physical_disk_write_attempted)
        for extent in self.backup.extents:
            self.assertEqual(
                backend.read(extent.start_bytes, extent.size_bytes),
                extent.data,
            )

    def test_partial_write_failure_rolls_back_every_attempted_extent(self):
        backend = _make_backend(
            self.layout,
            self.backup,
            fail_on_write_numbers={2},
            partial_failure_bytes=128,
        )
        before = {
            item.start_bytes: backend.read(item.start_bytes, item.size_bytes)
            for item in self.backup.extents
        }
        result = restore_gpt_backup_to_virtual_disk(
            self.backup, self.layout, backend,
            journal_store=InMemoryGPTJournalStore(),
        )

        self.assertEqual(result.status, JOURNAL_ROLLED_BACK)
        self.assertFalse(result.passed)
        self.assertTrue(result.checks["rollback_verified"])
        self.assertEqual(result.rollback_extent_count, 2)
        for extent in self.backup.extents:
            self.assertEqual(
                backend.read(extent.start_bytes, extent.size_bytes),
                before[extent.start_bytes],
            )
        self.assertFalse(result.physical_disk_write_attempted)

    def test_failed_rollback_can_be_recovered_from_the_saved_preimage(self):
        backend = _make_backend(
            self.layout,
            self.backup,
            fail_on_write_numbers={2, 3},
            partial_failure_bytes=128,
        )
        store = InMemoryGPTJournalStore()
        before = {
            item.start_bytes: backend.read(item.start_bytes, item.size_bytes)
            for item in self.backup.extents
        }
        failed = restore_gpt_backup_to_virtual_disk(
            self.backup,
            self.layout,
            backend,
            journal_store=store,
        )
        self.assertEqual(failed.status, JOURNAL_RECOVERY_REQUIRED)
        self.assertEqual(store.load().state, JOURNAL_RECOVERY_REQUIRED)

        backend.fail_on_write_numbers.clear()
        recovered = recover_interrupted_gpt_restore(backend, store)

        self.assertEqual(recovered.status, JOURNAL_ROLLED_BACK, recovered.blockers)
        self.assertTrue(recovered.checks["pre_transaction_image_restored"])
        for extent in self.backup.extents:
            self.assertEqual(
                backend.read(extent.start_bytes, extent.size_bytes),
                before[extent.start_bytes],
            )
        self.assertFalse(recovered.physical_disk_write_attempted)


    def test_file_journal_survives_store_recreation_and_recovers_preimage(self):
        with tempfile.TemporaryDirectory() as folder:
            journal_path = Path(folder) / "gpt-transaction.json"
            backend = _make_backend(
                self.layout,
                self.backup,
                fail_on_write_numbers={2, 3},
                partial_failure_bytes=128,
            )
            before = {
                item.start_bytes: backend.read(item.start_bytes, item.size_bytes)
                for item in self.backup.extents
            }
            first_store = FileGPTJournalStore(journal_path)
            failed = restore_gpt_backup_to_virtual_disk(
                self.backup,
                self.layout,
                backend,
                journal_store=first_store,
            )
            self.assertEqual(failed.status, JOURNAL_RECOVERY_REQUIRED)
            self.assertTrue(journal_path.exists())
            self.assertGreater(journal_path.stat().st_size, 0)

            # A new store instance models a fresh process loading its durable journal.
            restarted_store = FileGPTJournalStore(journal_path)
            reloaded = restarted_store.load()
            self.assertEqual(reloaded.transaction_id, failed.transaction_id)
            self.assertEqual(reloaded.state, JOURNAL_RECOVERY_REQUIRED)
            self.assertTrue(reloaded.attempted_indices)
            self.assertEqual(len(reloaded.extents), 5)

            backend.fail_on_write_numbers.clear()
            recovered = recover_interrupted_gpt_restore(backend, restarted_store)

            self.assertEqual(recovered.status, JOURNAL_ROLLED_BACK, recovered.blockers)
            self.assertTrue(recovered.checks["pre_transaction_image_restored"])
            for extent in self.backup.extents:
                self.assertEqual(
                    backend.read(extent.start_bytes, extent.size_bytes),
                    before[extent.start_bytes],
                )
            self.assertEqual(restarted_store.load().state, JOURNAL_ROLLED_BACK)
            self.assertFalse(recovered.physical_disk_write_attempted)

    def test_file_journal_rejects_manifest_tampering(self):
        with tempfile.TemporaryDirectory() as folder:
            journal_path = Path(folder) / "gpt-transaction.json"
            backend = _make_backend(self.layout, self.backup)
            store = FileGPTJournalStore(journal_path)
            result = restore_gpt_backup_to_virtual_disk(
                self.backup,
                self.layout,
                backend,
                journal_store=store,
            )
            self.assertEqual(result.status, JOURNAL_COMMITTED)

            document = json.loads(journal_path.read_text(encoding="utf-8"))
            document["payload"]["state"] = JOURNAL_RECOVERY_REQUIRED
            journal_path.write_text(json.dumps(document), encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "manifest SHA-256 mismatch"):
                FileGPTJournalStore(journal_path).load()

    def test_file_journal_requires_an_absolute_path(self):
        with self.assertRaisesRegex(ValueError, "absolute"):
            FileGPTJournalStore("relative-journal.json")

    def test_physical_or_unrecognized_backend_is_rejected_before_any_write(self):
        with self.assertRaises(VirtualDiskOnlyError):
            restore_gpt_backup_to_virtual_disk(
                self.backup, self.layout, object(),
                journal_store=InMemoryGPTJournalStore(),
            )

    def test_virtual_disk_identity_mismatch_is_rejected_before_any_write(self):
        backend = SparseMemoryVirtualDisk(
            size_bytes=self.layout.disk.size_bytes,
            logical_sector_size=self.layout.disk.logical_sector_size,
            physical_sector_size=self.layout.disk.physical_sector_size,
            device_path=self.layout.disk.device_path,
            model=self.layout.disk.model,
            serial="WRONG-SERIAL",
        )
        with self.assertRaisesRegex(ValueError, "identity or geometry"):
            restore_gpt_backup_to_virtual_disk(
                self.backup, self.layout, backend,
                journal_store=InMemoryGPTJournalStore(),
            )
        self.assertEqual(backend.write_log, [])


if __name__ == "__main__":
    unittest.main()
