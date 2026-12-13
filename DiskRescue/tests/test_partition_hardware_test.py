import copy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from diskrescue.partition.transaction import capture_partition_table_backup
from diskrescue.partition.hardware_test import (
    HardwareValidationError,
    TARGET_DISK_NUMBER,
    _verify_target_identity,
    build_verified_layout,
    run_read_only_physical_disk_test,
    run_saved_backup_restore_simulation,
)

DISK_SIZE = 3_000_000_000_000
SECTOR = 512
MIB = 1024 * 1024
TIB = 1024 ** 4


def inventory_row(**overrides):
    row = {
        "Number": 2,
        "FriendlyName": "ST3000DM 001-1ER166",
        "SerialNumber": "Z1ABCDEF",
        "UniqueId": "USB\\VID_1234&PID_5678\\DISK2",
        "Guid": "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE",
        "Path": r"\\?\usbstor#disk2",
        "Size": DISK_SIZE,
        "BusType": "USB",
        "PartitionStyle": "GPT",
    }
    row.setdefault("LogicalSectorSize", 512)
    row.setdefault("PhysicalSectorSize", 4096)
    row.update(overrides)
    return row


def layout_snapshot(**overrides):
    snapshot = {
        "disk_number": 2,
        "friendly_name": "ST3000DM 001-1ER166",
        "serial_number": "Z1ABCDEF",
        "disk_size": DISK_SIZE,
        "logical_sector_size": 512,
        "physical_sector_size": 4096,
        "bus_type": "USB",
        "partition_style": "GPT",
        "partition_table_style": "GPT",
        "partition_table_source": "GPT 原始分区表",
        "geometry_verified": True,
        "usable_start_bytes": 34 * SECTOR,
        "usable_end_bytes": DISK_SIZE - 33 * SECTOR,
        "metadata_extents": [
            {"start_bytes": 0, "size_bytes": SECTOR},
            {"start_bytes": SECTOR, "size_bytes": SECTOR},
            {"start_bytes": 2 * SECTOR, "size_bytes": 32 * SECTOR},
            {"start_bytes": DISK_SIZE - 33 * SECTOR, "size_bytes": 32 * SECTOR},
            {"start_bytes": DISK_SIZE - SECTOR, "size_bytes": SECTOR},
        ],
        "partition_table_metadata": {
            "geometry_verified": True,
            "entry_count": 128,
            "entry_size": 128,
            "warnings": [],
        },
        "partition_warnings": [],
        "partitions": [
            {
                "PartitionNumber": 1,
                "Offset": MIB,
                "Size": 100 * MIB,
                "PartitionTypeGuid": "C12A7328-F81F-11D2-BA4B-00A0C93EC93B",
                "PartitionUniqueGuid": "11111111-1111-1111-1111-111111111111",
                "PartitionTypeName": "EFI system partition",
                "PartitionName": "EFI",
                "FileSystem": "FAT32",
                "DriveLetter": "",
                "AccessPaths": [],
                "IsBoot": False,
                "IsSystem": True,
                "IsHidden": False,
                "IsReadOnly": False,
                "IsOffline": False,
            },
            {
                "PartitionNumber": 2,
                "Offset": 101 * MIB,
                "Size": 16 * MIB,
                "PartitionTypeGuid": "E3C9E316-0B5C-4DB8-817D-F92DF00215AE",
                "PartitionUniqueGuid": "22222222-2222-2222-2222-222222222222",
                "PartitionTypeName": "Microsoft reserved partition",
                "PartitionName": "MSR",
                "FileSystem": "",
                "DriveLetter": "",
                "AccessPaths": [],
                "IsBoot": False,
                "IsSystem": False,
                "IsHidden": True,
                "IsReadOnly": False,
                "IsOffline": False,
            },
            {
                "PartitionNumber": 3,
                "Offset": 117 * MIB,
                "Size": TIB,
                "PartitionTypeGuid": "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7",
                "PartitionUniqueGuid": "33333333-3333-3333-3333-333333333333",
                "PartitionTypeName": "Microsoft Basic Data",
                "PartitionName": "Data F",
                "FileSystem": "NTFS",
                "DriveLetter": "F",
                "AccessPaths": ["F:\\", "\\\\?\\Volume{7f664c6c-4b02-4a61-9804-fe297d881700}\\"],
                "IsBoot": False,
                "IsSystem": False,
                "IsHidden": False,
                "IsReadOnly": False,
                "IsOffline": False,
            },
            {
                "PartitionNumber": 4,
                "Offset": 117 * MIB + TIB,
                "Size": TIB,
                "PartitionTypeGuid": "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7",
                "PartitionUniqueGuid": "44444444-4444-4444-4444-444444444444",
                "PartitionTypeName": "Microsoft Basic Data",
                "PartitionName": "Data G",
                "FileSystem": "NTFS",
                "DriveLetter": "G",
                "AccessPaths": [],
                "IsBoot": False,
                "IsSystem": False,
                "IsHidden": False,
                "IsReadOnly": False,
                "IsOffline": False,
            },
        ],
    }
    snapshot.update(overrides)
    return snapshot


class FakeRawDisk:
    def __init__(self, *, unstable=False, handle=True):
        self.handle = object() if handle else None
        self.error = "" if handle else "open denied"
        self.closed = False
        self.unstable = unstable
        self.read_count = 0
        self.reads = []

    def read(self, offset, length):
        self.read_count += 1
        self.reads.append((offset, length))
        marker = (offset // SECTOR + (self.read_count if self.unstable else 0)) % 251
        return bytes([marker]) * length

    def close(self):
        self.closed = True
        self.handle = None


class HardwareTargetIdentityTests(unittest.TestCase):
    def test_only_disk_two_model_three_tb_usb_gpt_is_accepted(self):
        _verify_target_identity(
            2, "ST3000DM 001-1ER166", "Z1ABCDEF",
            DISK_SIZE, "USB", "GPT",
        )

    def test_wrong_disk_number_model_capacity_bus_or_partition_style_is_rejected(self):
        cases = [
            ({"number": 1}, "磁盘 2"),
            ({"model": "Samsung SSD"}, "型号不匹配"),
            ({"size_bytes": 1_000_000_000}, "容量"),
            ({"bus_type": "SATA"}, "USB"),
            ({"partition_style": "MBR"}, "GPT"),
        ]
        for changes, message in cases:
            values = {
                "number": 2,
                "model": "ST3000DM001-1ER166",
                "serial": "Z1ABCDEF",
                "size_bytes": DISK_SIZE,
                "bus_type": "USB",
                "partition_style": "GPT",
            }
            values.update(changes)
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(HardwareValidationError, message):
                    _verify_target_identity(**values)

    def test_optional_exact_serial_is_an_additional_guard(self):
        with self.assertRaisesRegex(HardwareValidationError, "序列号"):
            _verify_target_identity(
                2, "ST3000DM001-1ER166", "OTHER",
                DISK_SIZE, "USB", "GPT", expected_serial="Z1ABCDEF",
            )


class HardwareLayoutAdapterTests(unittest.TestCase):
    def test_builds_verified_byte_layout_with_real_partition_metadata(self):
        layout = build_verified_layout(layout_snapshot())

        self.assertEqual(layout.disk.device_path, r"\\.\PhysicalDrive2")
        self.assertEqual(layout.disk.model, "ST3000DM 001-1ER166")
        self.assertEqual(layout.disk.serial, "Z1ABCDEF")
        self.assertEqual(layout.disk.size_bytes, DISK_SIZE)
        self.assertEqual(layout.disk.logical_sector_size, 512)
        self.assertEqual(layout.disk.physical_sector_size, 4096)
        self.assertTrue(layout.geometry_verified)
        self.assertEqual(layout.max_partition_entries, 128)
        self.assertEqual([part.role.value for part in layout.partitions],
                         ["efi_system", "microsoft_reserved", "data", "data"])
        self.assertEqual(
            layout.partitions[2].mount_points,
            ("F:\\", "\\\\?\\Volume{7f664c6c-4b02-4a61-9804-fe297d881700}\\"),
        )
        self.assertEqual(layout.partitions[3].mount_points, ("G:\\",))
        self.assertEqual(layout.validate(), [])

    def test_rejects_unverified_or_non_gpt_snapshot(self):
        with self.assertRaisesRegex(HardwareValidationError, "尚未通过"):
            build_verified_layout(layout_snapshot(geometry_verified=False))
        with self.assertRaisesRegex(HardwareValidationError, "仅接受"):
            build_verified_layout(layout_snapshot(partition_table_style="MBR"))

    def test_rejects_missing_metadata_ranges(self):
        with self.assertRaisesRegex(HardwareValidationError, "没有提供"):
            build_verified_layout(layout_snapshot(metadata_extents=[]))


class ReadOnlyPhysicalDiskRunnerTests(unittest.TestCase):
    def make_inventory_reader(self, first=None, second=None):
        rows = [first or inventory_row(), second or inventory_row()]
        iterator = iter(rows)
        return lambda: [copy.deepcopy(next(iterator, rows[-1]))]

    def make_layout_reader(self, snapshots=None):
        calls = []
        snapshots = snapshots or [layout_snapshot(), layout_snapshot()]

        def read_layout(**kwargs):
            calls.append(kwargs)
            index = min(len(calls) - 1, len(snapshots) - 1)
            return copy.deepcopy(snapshots[index])

        read_layout.calls = calls
        return read_layout

    def test_completes_read_only_backup_after_two_identity_and_layout_checks(self):
        with tempfile.TemporaryDirectory() as folder:
            destination = Path(folder) / "disk2-partition-table-backup.json"
            raw = FakeRawDisk()
            layout_reader = self.make_layout_reader()
            report = run_read_only_physical_disk_test(
                output_path=destination,
                expected_serial="Z1ABCDEF",
                inventory_reader=self.make_inventory_reader(),
                layout_reader=layout_reader,
                raw_disk_factory=lambda number: raw,
            )

            self.assertEqual(report["result"], "PASS")
            self.assertEqual(report["test_mode"], "READ_ONLY")
            self.assertEqual(report["physical_disk_number"], TARGET_DISK_NUMBER)
            self.assertEqual(report["model"], "ST3000DM 001-1ER166")
            self.assertEqual(report["windows_unique_id"], "USB\\VID_1234&PID_5678\\DISK2")
            self.assertEqual(report["partition_table"], "gpt")
            self.assertTrue(report["geometry_verified"])
            self.assertTrue(report["backup"]["verified"])
            self.assertTrue(report["backup"]["readback_verified"])
            self.assertGreater(report["backup"]["file_size_bytes"], report["backup"]["total_bytes"])
            self.assertFalse(report["physical_disk_write_attempted"])
            self.assertTrue(destination.exists())
            from diskrescue.partition.transaction import PartitionTableBackup
            self.assertTrue(PartitionTableBackup.from_bytes(destination.read_bytes()).verify() == ())
            self.assertEqual(report["partitions"][2]["mount_points"][0], "F:\\")
            self.assertEqual(len(report["partitions"][2]["mount_points"]), 2)
            self.assertTrue(raw.closed)
            self.assertEqual(len(layout_reader.calls), 2)
            self.assertEqual(len(raw.reads), 10)  # five extents, read twice

    def test_refuses_wrong_disk_before_opening_raw_device(self):
        with tempfile.TemporaryDirectory() as folder:
            raw_factory = Mock()
            with self.assertRaisesRegex(HardwareValidationError, "型号不匹配"):
                run_read_only_physical_disk_test(
                    output_path=Path(folder) / "backup.json",
                    inventory_reader=self.make_inventory_reader(
                        first=inventory_row(FriendlyName="Samsung SSD")
                    ),
                    layout_reader=self.make_layout_reader(),
                    raw_disk_factory=raw_factory,
                )
            raw_factory.assert_not_called()

    def test_refuses_when_raw_disk_cannot_be_opened(self):
        with tempfile.TemporaryDirectory() as folder:
            raw = FakeRawDisk(handle=False)
            with self.assertRaisesRegex(HardwareValidationError, "无法只读打开"):
                run_read_only_physical_disk_test(
                    output_path=Path(folder) / "backup.json",
                    inventory_reader=self.make_inventory_reader(),
                    layout_reader=self.make_layout_reader(),
                    raw_disk_factory=lambda number: raw,
                )
            self.assertFalse(raw.closed)

    def test_refuses_if_metadata_changes_between_two_read_passes(self):
        with tempfile.TemporaryDirectory() as folder:
            destination = Path(folder) / "backup.json"
            raw = FakeRawDisk(unstable=True)
            with self.assertRaisesRegex(HardwareValidationError, "重复读取时发生变化"):
                run_read_only_physical_disk_test(
                    output_path=destination,
                    inventory_reader=self.make_inventory_reader(),
                    layout_reader=self.make_layout_reader(),
                    raw_disk_factory=lambda number: raw,
                )
            self.assertFalse(destination.exists())
            self.assertTrue(raw.closed)

    def test_refuses_if_windows_unique_id_changes_before_backup_completion(self):
        with tempfile.TemporaryDirectory() as folder:
            destination = Path(folder) / "backup.json"
            raw = FakeRawDisk()
            with self.assertRaisesRegex(HardwareValidationError, "UniqueId"):
                run_read_only_physical_disk_test(
                    output_path=destination,
                    inventory_reader=self.make_inventory_reader(
                        second=inventory_row(UniqueId="DIFFERENT-USB-DEVICE")
                    ),
                    layout_reader=self.make_layout_reader(),
                    raw_disk_factory=lambda number: raw,
                )
            self.assertFalse(destination.exists())

    def test_refuses_if_device_identity_changes_before_backup_completion(self):
        with tempfile.TemporaryDirectory() as folder:
            destination = Path(folder) / "backup.json"
            raw = FakeRawDisk()
            with self.assertRaisesRegex(HardwareValidationError, "型号不匹配"):
                run_read_only_physical_disk_test(
                    output_path=destination,
                    inventory_reader=self.make_inventory_reader(
                        second=inventory_row(FriendlyName="Different device")
                    ),
                    layout_reader=self.make_layout_reader(),
                    raw_disk_factory=lambda number: raw,
                )
            self.assertFalse(destination.exists())

    def test_refuses_if_layout_changes_after_metadata_capture(self):
        changed = layout_snapshot()
        changed["partitions"][3]["Offset"] += SECTOR
        with tempfile.TemporaryDirectory() as folder:
            destination = Path(folder) / "backup.json"
            raw = FakeRawDisk()
            with self.assertRaisesRegex(HardwareValidationError, "分区布局发生变化"):
                run_read_only_physical_disk_test(
                    output_path=destination,
                    inventory_reader=self.make_inventory_reader(),
                    layout_reader=self.make_layout_reader([layout_snapshot(), changed]),
                    raw_disk_factory=lambda number: raw,
                )
            self.assertFalse(destination.exists())

    def test_refuses_if_saved_backup_file_fails_readback_verification(self):
        with tempfile.TemporaryDirectory() as folder:
            destination = Path(folder) / "backup.json"
            raw = FakeRawDisk()

            def write_corrupt(path, backup, forbidden_drive_letters):
                target = Path(path)
                target.write_bytes(backup.to_bytes()[:-1] + b"x")
                return target

            with patch(
                "diskrescue.partition.hardware_test._write_backup_exclusive",
                side_effect=write_corrupt,
            ):
                with self.assertRaisesRegex(HardwareValidationError, "落盘后"):
                    run_read_only_physical_disk_test(
                        output_path=destination,
                        inventory_reader=self.make_inventory_reader(),
                        layout_reader=self.make_layout_reader(),
                        raw_disk_factory=lambda number: raw,
                    )
            self.assertFalse(destination.exists())
            self.assertTrue(raw.closed)

    def test_saved_backup_is_revalidated_and_simulated_without_physical_writes(self):
        with tempfile.TemporaryDirectory() as folder:
            destination = Path(folder) / "disk2-backup.json"
            snapshot = layout_snapshot()
            layout = build_verified_layout(snapshot)
            backup = capture_partition_table_backup(
                layout,
                lambda offset, length: bytes([offset // SECTOR % 251]) * length,
            )
            destination.write_bytes(backup.to_bytes())

            simulation = SimpleNamespace(
                result="PASS",
                passed=True,
                blockers=(),
                warnings=("synthetic simulation result",),
                checks={"all_gpt_checks": True},
                disk_size_bytes=DISK_SIZE,
                restored_extent_count=5,
                restored_metadata_bytes=34304,
                restored_partitions=({"number": 1, "start_bytes": MIB, "size_bytes": 100 * MIB},),
                parser_style="GPT",
                physical_disk_write_attempted=False,
                backend="sparse in-memory virtual disk",
            )
            with patch(
                "diskrescue.partition.hardware_test.simulate_gpt_backup_restore",
                return_value=simulation,
            ) as simulate:
                report = run_saved_backup_restore_simulation(
                    destination,
                    inventory_reader=lambda: [inventory_row()],
                    layout_reader=lambda **kwargs: copy.deepcopy(snapshot),
                )

            self.assertEqual(report["result"], "PASS")
            self.assertEqual(report["test_mode"], "IN_MEMORY_RESTORE_SIMULATION")
            self.assertEqual(report["restored_metadata_bytes"], 34304)
            self.assertTrue(report["checks"]["all_gpt_checks"])
            self.assertFalse(report["physical_disk_write_attempted"])
            self.assertEqual(len(report["restored_partitions"]), 1)
            simulate.assert_called_once()
            self.assertEqual(simulate.call_args.args[0], backup)
            self.assertEqual(
                simulate.call_args.args[1].layout_fingerprint,
                layout.layout_fingerprint,
            )

    def test_refuses_to_overwrite_an_existing_backup_file(self):
        with tempfile.TemporaryDirectory() as folder:
            destination = Path(folder) / "backup.json"
            destination.write_text("do not overwrite", encoding="utf-8")
            raw = FakeRawDisk()
            with self.assertRaisesRegex(HardwareValidationError, "拒绝覆盖"):
                run_read_only_physical_disk_test(
                    output_path=destination,
                    inventory_reader=self.make_inventory_reader(),
                    layout_reader=self.make_layout_reader(),
                    raw_disk_factory=lambda number: raw,
                )
            self.assertEqual(destination.read_text(encoding="utf-8"), "do not overwrite")


if __name__ == "__main__":
    unittest.main()
