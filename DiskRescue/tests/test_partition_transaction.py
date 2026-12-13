import json
import unittest
from dataclasses import replace

from diskrescue.partition.models import (
    DiskIdentity,
    FreeExtent,
    Partition,
    PartitionLayout,
    PartitionRole,
    PartitionTableType,
)
from diskrescue.partition.operations import plan_copy, plan_create
from diskrescue.partition.transaction import (
    BackupExtent,
    PartitionTableBackup,
    TransactionSafetyError,
    capture_partition_table_backup,
    verify_backup_matches_layout,
    verify_transaction_preflight,
)

MIB = 1024 * 1024


def make_disk(path=r"\\.\PhysicalDrive7", serial="TEST-001"):
    return DiskIdentity(
        device_path=path,
        model="Test disk",
        serial=serial,
        size_bytes=10 * MIB,
        logical_sector_size=512,
        physical_sector_size=4096,
        platform="windows",
        bus_type="USB",
    )


def make_layout(disk=None, partitions=None, verified=True):
    return PartitionLayout(
        disk=disk or make_disk(),
        table_type=PartitionTableType.GPT,
        partitions=list(partitions or []),
        usable_start_bytes=MIB,
        usable_end_bytes=9 * MIB,
        metadata_extents=[FreeExtent(0, MIB), FreeExtent(9 * MIB, MIB)],
        geometry_verified=verified,
        max_partition_entries=128,
    )


class TransactionPreflightTests(unittest.TestCase):
    def setUp(self):
        self.layout = make_layout(partitions=[
            Partition(
                1, MIB, 2 * MIB, PartitionTableType.GPT,
                PartitionRole.DATA, filesystem="NTFS",
            ),
            Partition(
                2, 3 * MIB, 2 * MIB, PartitionTableType.GPT,
                PartitionRole.DATA, filesystem="NTFS",
            ),
        ])
        result = plan_create(self.layout, MIB)
        self.assertTrue(result.valid, result.errors)
        self.plan = result.plan

    def test_preflight_passes_for_unchanged_disk_but_never_enables_writes(self):
        report = verify_transaction_preflight(self.layout, self.plan)

        self.assertTrue(report.passed, report.blockers)
        self.assertFalse(report.execution_enabled)
        self.assertEqual(report.disk_path, self.layout.disk.device_path)
        self.assertEqual(report.layout_fingerprint, self.layout.layout_fingerprint)
        self.assertTrue(any("not implemented" in warning for warning in report.warnings))

    def test_preflight_blocks_changed_partition_geometry(self):
        changed = make_layout(partitions=[
            self.layout.partitions[0],
            Partition(
                2, 3 * MIB + 512, 2 * MIB - 512, PartitionTableType.GPT,
                PartitionRole.DATA, filesystem="NTFS",
            ),
        ])

        report = verify_transaction_preflight(changed, self.plan)

        self.assertFalse(report.passed)
        self.assertTrue(any("fingerprint changed" in blocker for blocker in report.blockers))

    def test_preflight_blocks_device_path_or_serial_mismatch(self):
        wrong_path = make_layout(
            disk=make_disk(r"\\.\PhysicalDrive8", "TEST-001"),
            partitions=self.layout.partitions,
        )
        path_report = verify_transaction_preflight(wrong_path, self.plan)
        self.assertFalse(path_report.passed)
        self.assertTrue(any("device path" in blocker for blocker in path_report.blockers))

        wrong_serial = make_layout(
            disk=make_disk(r"\\.\PhysicalDrive7", "OTHER-SERIAL"),
            partitions=self.layout.partitions,
        )
        serial_report = verify_transaction_preflight(wrong_serial, self.plan)
        self.assertFalse(serial_report.passed)
        self.assertTrue(any("serial number" in blocker for blocker in serial_report.blockers))

    def test_preflight_blocks_unverified_or_invalid_geometry(self):
        unverified = make_layout(
            disk=self.layout.disk,
            partitions=self.layout.partitions,
            verified=False,
        )
        report = verify_transaction_preflight(unverified, self.plan)
        self.assertFalse(report.passed)
        self.assertTrue(any("not verified" in blocker for blocker in report.blockers))

        invalid = make_layout(
            disk=self.layout.disk,
            partitions=[
                Partition(1, MIB, 3 * MIB, PartitionTableType.GPT),
                Partition(2, 3 * MIB, 2 * MIB, PartitionTableType.GPT),
            ],
        )
        invalid_report = verify_transaction_preflight(invalid, self.plan)
        self.assertFalse(invalid_report.passed)
        self.assertTrue(any("overlaps previous" in blocker for blocker in invalid_report.blockers))

    def test_preflight_blocks_plan_without_expected_fingerprint(self):
        incomplete = replace(self.plan, metadata={"disk_serial": self.layout.disk.serial})

        report = verify_transaction_preflight(self.layout, incomplete)

        self.assertFalse(report.passed)
        self.assertTrue(any("expected target layout fingerprint" in blocker for blocker in report.blockers))

    def test_preflight_rejects_copy_plan_without_source_fingerprint_or_layout(self):
        target = make_layout(
            disk=make_disk(r"\\.\PhysicalDrive8", "TARGET-001"),
        )
        result = plan_copy(self.layout, 1, target, MIB)
        self.assertTrue(result.valid, result.errors)

        incomplete = replace(
            result.plan,
            metadata={
                key: value
                for key, value in result.plan.metadata.items()
                if key != "source_layout_fingerprint"
            },
        )
        with_layout = verify_transaction_preflight(
            target, incomplete, source_layout=self.layout
        )
        self.assertFalse(with_layout.passed)
        self.assertTrue(any("source layout fingerprint" in item for item in with_layout.blockers))

        without_layout = verify_transaction_preflight(target, result.plan)
        self.assertFalse(without_layout.passed)
        self.assertTrue(any("fresh source layout" in item for item in without_layout.blockers))

    def test_preflight_requires_byte_ranges_for_partition_mutations(self):
        incomplete = replace(
            self.plan,
            target_start_bytes=None,
            target_size_bytes=None,
        )
        report = verify_transaction_preflight(self.layout, incomplete)
        self.assertFalse(report.passed)
        self.assertTrue(any("complete target byte range" in item for item in report.blockers))

    def test_preflight_rechecks_copy_source_and_target_layouts(self):
        target = make_layout(
            disk=make_disk(r"\\.\PhysicalDrive8", "TARGET-001"),
        )
        result = plan_copy(self.layout, 1, target, MIB)
        self.assertTrue(result.valid, result.errors)

        good = verify_transaction_preflight(target, result.plan, source_layout=self.layout)
        self.assertTrue(good.passed, good.blockers)
        self.assertFalse(good.execution_enabled)

        changed_source = make_layout(
            disk=self.layout.disk,
            partitions=[
                Partition(
                    1, MIB, MIB, PartitionTableType.GPT,
                    PartitionRole.DATA, filesystem="NTFS",
                ),
                self.layout.partitions[1],
            ],
        )
        bad = verify_transaction_preflight(target, result.plan, source_layout=changed_source)
        self.assertFalse(bad.passed)
        self.assertTrue(any("source layout fingerprint changed" in blocker for blocker in bad.blockers))


class PartitionTableBackupTests(unittest.TestCase):
    def setUp(self):
        self.layout = make_layout()

    def make_reader(self, calls=None):
        calls = calls if calls is not None else []

        def read_at(offset, length):
            calls.append((offset, length))
            return bytes([offset // 512 % 251]) * length

        return read_at

    def test_capture_reads_only_parser_identified_metadata_extents(self):
        calls = []
        backup = capture_partition_table_backup(self.layout, self.make_reader(calls))

        self.assertEqual(
            calls,
            [(0, MIB), (9 * MIB, MIB)],
        )
        self.assertTrue(backup.verify() == ())
        self.assertEqual(
            [(item.start_bytes, item.size_bytes) for item in backup.extents],
            [(0, MIB), (9 * MIB, MIB)],
        )
        self.assertEqual(backup.table_type, "gpt")
        self.assertEqual(backup.serial, "TEST-001")

    def test_backup_serialization_round_trips_and_matches_original_layout(self):
        backup = capture_partition_table_backup(self.layout, self.make_reader())
        document = backup.to_bytes()
        restored = PartitionTableBackup.from_bytes(document)

        self.assertEqual(restored, backup)
        self.assertEqual(verify_backup_matches_layout(restored, self.layout), ())

    def test_backup_rejects_data_or_manifest_tampering(self):
        backup = capture_partition_table_backup(self.layout, self.make_reader())
        first = backup.extents[0]
        changed_data = bytes([first.data[0] ^ 0xFF]) + first.data[1:]
        changed_extent = BackupExtent(
            first.start_bytes, first.size_bytes, changed_data, first.sha256
        )
        corrupted = replace(backup, extents=(changed_extent, *backup.extents[1:]))

        errors = corrupted.verify()
        self.assertTrue(any("SHA-256 mismatch" in error for error in errors))
        self.assertTrue(any("manifest SHA-256 mismatch" in error for error in errors))

        parsed = json.loads(backup.to_bytes().decode("utf-8"))
        encoded = parsed["payload"]["extents"][0]["data_base64"]
        parsed["payload"]["extents"][0]["data_base64"] = (
            ("A" if encoded[0] != "A" else "B") + encoded[1:]
        )
        with self.assertRaises(TransactionSafetyError):
            PartitionTableBackup.from_bytes(json.dumps(parsed).encode("utf-8"))

    def test_backup_rejects_unverified_layout_and_missing_metadata_extents(self):
        unverified = make_layout(disk=self.layout.disk, verified=False)
        with self.assertRaisesRegex(TransactionSafetyError, "unverified"):
            capture_partition_table_backup(unverified, self.make_reader())

        missing = make_layout(disk=self.layout.disk)
        missing.metadata_extents = []
        with self.assertRaisesRegex(TransactionSafetyError, "did not provide"):
            capture_partition_table_backup(missing, self.make_reader())

    def test_backup_rejects_short_reads_and_oversized_metadata(self):
        with self.assertRaisesRegex(TransactionSafetyError, "short read"):
            capture_partition_table_backup(self.layout, lambda offset, length: b"x")

        with self.assertRaisesRegex(TransactionSafetyError, "exceeds backup limit"):
            capture_partition_table_backup(
                self.layout,
                self.make_reader(),
                max_backup_bytes=512,
            )

    def test_backup_must_match_current_disk_identity_and_layout(self):
        backup = capture_partition_table_backup(self.layout, self.make_reader())
        other_disk = make_layout(
            disk=make_disk(r"\\.\PhysicalDrive8", "OTHER"),
        )
        errors = verify_backup_matches_layout(backup, other_disk)

        self.assertTrue(any("device path" in error for error in errors))
        self.assertTrue(any("serial" in error for error in errors))
        self.assertTrue(any("fingerprint" in error for error in errors))


if __name__ == "__main__":
    unittest.main()
