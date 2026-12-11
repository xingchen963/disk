import unittest
from types import SimpleNamespace

from diskrescue.partition.models import PartitionRole, PartitionTableType
from diskrescue.partition.operations import plan_create
from diskrescue.partition.ui import build_planning_layout

MIB = 1024 * 1024


def make_device():
    return SimpleNamespace(
        windows_disk_number=2,
        model="Test GPT disk",
        name="Test GPT disk",
        windows_serial="TEST-SERIAL",
        capacity_bytes=20 * MIB,
        logical_sector_size=512,
        physical_sector_size=4096,
        bus_type="USB",
        partition_style="GPT",
    )


def make_raw_layout(geometry_verified=True, table_style="GPT"):
    return {
        "disk_size": 20 * MIB,
        "logical_sector_size": 512,
        "physical_sector_size": 4096,
        "partition_table_style": table_style,
        "partition_table_source": "raw",
        "geometry_verified": geometry_verified,
        "usable_start_bytes": MIB,
        "usable_end_bytes": 19 * MIB,
        "metadata_extents": [
            {"start_bytes": 0, "size_bytes": MIB},
            {"start_bytes": 19 * MIB, "size_bytes": MIB},
        ],
        "partition_table_metadata": {
            "geometry_verified": geometry_verified,
            "entry_count": 128 if table_style == "GPT" else None,
            "warnings": [],
        },
        "partitions": [
            {
                "PartitionNumber": 1,
                "Offset": MIB,
                "Size": 4 * MIB,
                "PartitionTypeGuid": "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7",
                "PartitionUniqueGuid": "11111111-2222-3333-4444-555555555555",
                "PartitionTypeName": "Microsoft Basic Data",
                "PartitionName": "Data",
                "DetectedFileSystem": "NTFS",
                "DriveLetter": "",
                "AccessPaths": [],
                "IsBoot": False,
                "IsSystem": False,
                "IsHidden": False,
                "IsReadOnly": False,
                "IsOffline": False,
            }
        ],
    }


class PartitionUIPlanningAdapterTests(unittest.TestCase):
    def test_verified_gpt_layout_builds_byte_accurate_plan_model(self):
        model = build_planning_layout(make_device(), make_raw_layout())

        self.assertEqual(model.disk.device_path, r"\\.\PhysicalDrive2")
        self.assertEqual(model.disk.serial, "TEST-SERIAL")
        self.assertEqual(model.table_type, PartitionTableType.GPT)
        self.assertTrue(model.geometry_verified)
        self.assertEqual(model.max_partition_entries, 128)
        self.assertEqual(model.partitions[0].role, PartitionRole.DATA)
        self.assertEqual(model.validate(), [])

        result = plan_create(model, 2 * MIB, role=PartitionRole.DATA, name="New")
        self.assertTrue(result.valid, result.errors)
        self.assertEqual(result.plan.target_start_bytes, 5 * MIB)
        self.assertEqual(result.plan.target_size_bytes, 2 * MIB)

    def test_create_plan_targets_the_selected_unallocated_extent(self):
        raw = make_raw_layout()
        second_partition = dict(raw["partitions"][0])
        second_partition.update({
            "PartitionNumber": 2,
            "Offset": 10 * MIB,
            "Size": 2 * MIB,
            "PartitionUniqueGuid": "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE",
            "PartitionName": "Second",
        })
        raw["partitions"].append(second_partition)

        model = build_planning_layout(make_device(), raw)
        free_extents = model.free_extents()

        self.assertEqual(
            [(extent.start_bytes, extent.size_bytes) for extent in free_extents],
            [(5 * MIB, 5 * MIB), (12 * MIB, 7 * MIB)],
        )

        selected_extent = free_extents[1]
        result = plan_create(
            model,
            2 * MIB,
            start_bytes=selected_extent.start_bytes,
            role=PartitionRole.DATA,
            name="New in second gap",
        )

        self.assertTrue(result.valid, result.errors)
        self.assertEqual(result.plan.target_start_bytes, 12 * MIB)
        self.assertEqual(result.plan.target_size_bytes, 2 * MIB)

    def test_create_plan_rejects_capacity_larger_than_selected_extent(self):
        raw = make_raw_layout()
        model = build_planning_layout(make_device(), raw)
        selected_extent = model.free_extents()[0]

        result = plan_create(
            model,
            selected_extent.size_bytes + 512,
            start_bytes=selected_extent.start_bytes,
            role=PartitionRole.DATA,
        )

        self.assertFalse(result.valid)
        self.assertTrue(any("not entirely unallocated" in error for error in result.errors))

    def test_unverified_geometry_never_produces_a_valid_create_plan(self):
        model = build_planning_layout(
            make_device(),
            make_raw_layout(geometry_verified=False),
        )

        result = plan_create(model, 2 * MIB)
        self.assertFalse(result.valid)
        self.assertTrue(any("not been verified" in error for error in result.errors))

    def test_non_gpt_layout_remains_outside_first_create_allocator(self):
        model = build_planning_layout(
            make_device(),
            make_raw_layout(table_style="MBR"),
        )

        self.assertEqual(model.table_type, PartitionTableType.MBR)
        result = plan_create(model, 2 * MIB)
        self.assertFalse(result.valid)
        self.assertTrue(any("dedicated allocator" in error for error in result.errors))

    def test_missing_usable_bounds_keep_geometry_unverified(self):
        raw = make_raw_layout()
        raw.pop("usable_start_bytes")
        raw.pop("usable_end_bytes")

        model = build_planning_layout(make_device(), raw)

        self.assertFalse(model.geometry_verified)
        result = plan_create(model, 2 * MIB)
        self.assertFalse(result.valid)
        self.assertTrue(any("not been verified" in error for error in result.errors))

    def test_gpt_without_metadata_reservation_extents_cannot_be_planned(self):
        raw = make_raw_layout()
        raw["metadata_extents"] = []

        model = build_planning_layout(make_device(), raw)

        self.assertFalse(model.geometry_verified)
        result = plan_create(model, 2 * MIB)
        self.assertFalse(result.valid)

    def test_inconsistent_physical_sector_size_rejects_planning_model(self):
        raw = make_raw_layout()
        raw["physical_sector_size"] = 256

        with self.assertRaisesRegex(ValueError, "物理扇区大小"):
            build_planning_layout(make_device(), raw)

    def test_missing_windows_physical_disk_number_rejects_planning_model(self):
        device = make_device()
        device.windows_disk_number = None

        with self.assertRaisesRegex(ValueError, "Windows 物理磁盘编号"):
            build_planning_layout(device, make_raw_layout())

    def test_malformed_metadata_extent_blocks_model_creation(self):
        raw = make_raw_layout()
        raw["metadata_extents"] = [{"start_bytes": -512, "size_bytes": MIB}]

        with self.assertRaises(ValueError):
            build_planning_layout(make_device(), raw)

    def test_mounted_drive_path_is_preserved_and_duplicate_access_paths_are_removed(self):
        raw = make_raw_layout()
        raw["partitions"][0]["DriveLetter"] = "F"
        raw["partitions"][0]["AccessPaths"] = [
            "F:\\",
            "f:\\\\",
            "\\\\?\\Volume{11111111-1111-1111-1111-111111111111}\\",
        ]

        model = build_planning_layout(make_device(), raw)

        self.assertEqual(
            model.partitions[0].mount_points,
            ("F:\\", "\\\\?\\Volume{11111111-1111-1111-1111-111111111111}\\"),
        )
        self.assertTrue(model.partitions[0].attributes["is_mounted"])


if __name__ == "__main__":
    unittest.main()
