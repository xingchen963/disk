import unittest

from diskrescue.partition.models import (
    DiskIdentity, FreeExtent, Partition, PartitionLayout, PartitionRole, PartitionTableType,
)
from diskrescue.partition.operations import (
    OperationQueue, OperationType, PlanResult, PlannedOperation,
    plan_copy, plan_create, plan_delete, plan_merge, plan_resize, plan_split,
)
from diskrescue.partition.validator import validate_layout

MIB = 1024 * 1024


class PartitionManagerCoreTests(unittest.TestCase):
    def make_disk(self, path=r"\\.\PhysicalDrive7", serial="TEST-001"):
        return DiskIdentity(
            device_path=path, model="Test disk", serial=serial,
            size_bytes=10 * MIB, logical_sector_size=512,
            physical_sector_size=4096, platform="windows",
        )

    def make_layout(self, disk=None, partitions=None, table_type=PartitionTableType.GPT):
        return PartitionLayout(
            disk=disk or self.make_disk(), table_type=table_type,
            partitions=list(partitions or []), usable_start_bytes=MIB,
            usable_end_bytes=9 * MIB,
            metadata_extents=[FreeExtent(0, MIB), FreeExtent(9 * MIB, MIB)],
            geometry_verified=True,
            max_partition_entries=128 if table_type is PartitionTableType.GPT else None,
        )

    def setUp(self):
        self.disk = self.make_disk()
        self.layout = self.make_layout(partitions=[
            Partition(1, MIB, 2 * MIB, PartitionTableType.GPT, PartitionRole.DATA, filesystem="NTFS"),
            Partition(2, 3 * MIB, 2 * MIB, PartitionTableType.GPT, PartitionRole.DATA, filesystem="NTFS"),
        ])
        self.target_layout = self.make_layout(
            disk=self.make_disk(r"\\.\PhysicalDrive8", "TARGET-001"),
        )

    def test_disk_identity_rejects_invalid_sector_geometry(self):
        with self.assertRaises(ValueError):
            DiskIdentity("disk0", size_bytes=10*MIB, logical_sector_size=4096, physical_sector_size=512)

    def test_free_extents_exclude_partition_table_metadata(self):
        self.assertEqual(
            [(x.start_bytes, x.size_bytes) for x in self.layout.free_extents()],
            [(5*MIB, 4*MIB)],
        )
        empty = self.make_layout()
        empty.metadata_extents.append(FreeExtent(4*MIB, MIB))
        self.assertEqual(
            [(x.start_bytes, x.size_bytes) for x in empty.free_extents()],
            [(MIB, 3*MIB), (5*MIB, 4*MIB)],
        )

    def test_layout_rejects_duplicate_numbers_and_overlaps(self):
        layout = self.make_layout(partitions=[
            Partition(1, MIB, 2*MIB, PartitionTableType.GPT),
            Partition(1, 2*MIB, 2*MIB, PartitionTableType.GPT),
        ])
        errors = validate_layout(layout)
        self.assertTrue(any("duplicate partition number" in e for e in errors))
        self.assertTrue(any("overlaps previous" in e for e in errors))

    def test_layout_rejects_out_of_bounds_and_reserved_metadata_overlap(self):
        outside = self.make_layout(partitions=[Partition(1, 0, MIB, PartitionTableType.GPT)])
        self.assertTrue(any("usable table range" in e for e in outside.validate()))
        overlap = self.make_layout(partitions=[Partition(1, 0, MIB, PartitionTableType.GPT)])
        self.assertTrue(any("overlaps partition" in e for e in overlap.validate()))

    def test_layout_rejects_duplicate_unique_ids(self):
        layout = self.make_layout(partitions=[
            Partition(1, MIB, MIB, PartitionTableType.GPT, unique_id="same"),
            Partition(2, 2*MIB, MIB, PartitionTableType.GPT, unique_id="SAME"),
        ])
        self.assertTrue(any("duplicate unique partition ID" in e for e in layout.validate()))

    def test_planning_requires_verified_geometry(self):
        layout = self.make_layout()
        layout.geometry_verified = False
        self.assertFalse(plan_create(layout, MIB).valid)

    def test_create_plan_uses_usable_space_and_entry_capacity(self):
        result = plan_create(self.layout, MIB)
        self.assertTrue(result.valid, result.errors)
        self.assertEqual(result.plan.operation, OperationType.CREATE)
        self.assertEqual(result.plan.target_start_bytes, 5*MIB)
        self.assertEqual(result.plan.metadata["partition_number"], 3)

    def test_create_blocks_unsupported_table_allocator_and_full_gpt(self):
        self.assertFalse(plan_create(self.make_layout(table_type=PartitionTableType.MBR), MIB).valid)
        full = self.make_layout()
        full.max_partition_entries = 2
        full.partitions = list(self.layout.partitions)
        self.assertFalse(plan_create(full, MIB).valid)

    def test_create_rejects_occupied_or_unaligned_extent(self):
        self.assertFalse(plan_create(self.layout, MIB, start_bytes=MIB).valid)
        self.assertFalse(plan_create(self.layout, 512, start_bytes=MIB+1).valid)

    def test_delete_blocks_protected_and_mounted_partitions(self):
        protected = self.make_layout(partitions=[
            Partition(1, MIB, MIB, PartitionTableType.GPT, PartitionRole.EFI_SYSTEM),
        ])
        self.assertFalse(plan_delete(protected, 1).valid)
        mounted = self.make_layout(partitions=[
            Partition(1, MIB, MIB, PartitionTableType.GPT, mount_points=("D:/",)),
        ])
        self.assertFalse(plan_delete(mounted, 1).valid)

    def test_delete_plan_does_not_mutate_layout(self):
        result = plan_delete(self.layout, 1)
        self.assertTrue(result.valid, result.errors)
        self.assertEqual(len(self.layout.partitions), 2)

    def test_merge_requires_adjacent_partitions_with_recognized_same_fs(self):
        result = plan_merge(self.layout, 1, 2)
        self.assertTrue(result.valid, result.errors)
        self.assertEqual(result.plan.target_size_bytes, 4*MIB)
        gap = self.make_layout(partitions=[
            Partition(1, MIB, MIB, PartitionTableType.GPT, filesystem="NTFS"),
            Partition(2, 3*MIB, MIB, PartitionTableType.GPT, filesystem="NTFS"),
        ])
        self.assertFalse(plan_merge(gap, 1, 2).valid)
        diff = self.make_layout(partitions=[
            Partition(1, MIB, MIB, PartitionTableType.GPT, filesystem="NTFS"),
            Partition(2, 2*MIB, MIB, PartitionTableType.GPT, filesystem="ext4"),
        ])
        self.assertFalse(plan_merge(diff, 1, 2).valid)

    def test_copy_plan_and_same_disk_overlap_guard(self):
        result = plan_copy(self.layout, 1, self.target_layout, MIB)
        self.assertTrue(result.valid, result.errors)
        self.assertFalse(plan_copy(self.layout, 1, self.target_layout, MIB, target_size_bytes=MIB).valid)
        same = self.make_layout(disk=self.disk)
        self.assertFalse(plan_copy(self.layout, 1, same, MIB).valid)

    def test_resize_only_plans_safe_growth(self):
        self.assertTrue(plan_resize(self.layout, 2, 3*MIB).valid)
        self.assertFalse(plan_resize(self.layout, 1, 3*MIB).valid)
        self.assertFalse(plan_resize(self.layout, 1, MIB).valid)

    def test_split_plan_describes_shrink_and_new_partition_steps(self):
        result = plan_split(self.layout, 1, MIB, "New volume")
        self.assertTrue(result.valid, result.errors)
        self.assertEqual(result.plan.operation, OperationType.SPLIT)
        self.assertEqual(result.plan.target_start_bytes, 2*MIB)
        self.assertEqual(result.plan.target_size_bytes, MIB)
        self.assertEqual(result.plan.metadata["new_partition_number"], 3)
        self.assertIn("expected_layout_fingerprint", result.plan.metadata)
        self.assertTrue(any("shrink" in warning for warning in result.plan.warnings))

    def test_split_requires_available_gpt_partition_entry(self):
        layout = self.make_layout()
        layout.max_partition_entries = 2
        self.assertFalse(plan_split(layout, 1, MIB).valid)
        mbr_layout = self.make_layout(table_type=PartitionTableType.MBR, partitions=[
            Partition(1, MIB, 2*MIB, PartitionTableType.MBR, filesystem="NTFS"),
        ])
        self.assertFalse(plan_split(mbr_layout, 1, MIB).valid)

    def test_layout_fingerprint_changes_when_partition_geometry_changes(self):
        before = self.layout.layout_fingerprint
        changed = self.make_layout(partitions=[
            Partition(1, MIB, MIB, PartitionTableType.GPT, filesystem="NTFS"),
            Partition(2, 2*MIB, 3*MIB, PartitionTableType.GPT, filesystem="NTFS"),
        ])
        self.assertNotEqual(before, changed.layout_fingerprint)
        self.assertEqual(before, self.layout.layout_fingerprint)

    def test_layout_fingerprint_changes_when_table_entry_capacity_changes(self):
        before = self.layout.layout_fingerprint
        changed = self.make_layout(partitions=self.layout.partitions)
        changed.max_partition_entries = 64
        self.assertNotEqual(before, changed.layout_fingerprint)

    def test_layout_fingerprint_changes_when_mount_state_changes(self):
        before = self.layout.layout_fingerprint
        changed = self.make_layout(partitions=[
            Partition(1, MIB, 2*MIB, PartitionTableType.GPT, PartitionRole.DATA,
                      filesystem="NTFS", mount_points=("F:\\",)),
            Partition(2, 3*MIB, 2*MIB, PartitionTableType.GPT, PartitionRole.DATA,
                      filesystem="NTFS"),
        ])
        self.assertNotEqual(before, changed.layout_fingerprint)

    def test_split_blocks_mounted_partition(self):
        layout = self.make_layout(partitions=[
            Partition(1, MIB, 2*MIB, PartitionTableType.GPT, mount_points=("D:/",)),
        ])
        self.assertFalse(plan_split(layout, 1, MIB).valid)

    def test_operation_queue_rejects_overlapping_target_ranges(self):
        queue = OperationQueue()
        first = PlannedOperation(OperationType.CREATE, self.disk.device_path, "first",
                                 target_start_bytes=5*MIB, target_size_bytes=MIB)
        second = PlannedOperation(OperationType.CREATE, self.disk.device_path, "second",
                                  target_start_bytes=5*MIB+512, target_size_bytes=MIB)
        queue.add(PlanResult(first))
        with self.assertRaises(ValueError):
            queue.add(PlanResult(second))

    def test_operation_queue_remove_and_clear(self):
        queue = OperationQueue()
        item = PlannedOperation(OperationType.DELETE, self.disk.device_path, "delete")
        queue.add(PlanResult(item))
        self.assertIs(queue.remove(0), item)
        queue.add(PlanResult(item))
        queue.clear()
        self.assertEqual(len(queue), 0)


    def test_metadata_extents_may_reside_outside_usable_partition_range(self):
        layout = self.make_layout(partitions=self.layout.partitions)
        self.assertEqual(layout.validate(), [])
        self.assertEqual(
            [(extent.start_bytes, extent.size_bytes) for extent in layout.free_extents()],
            [(5 * MIB, 4 * MIB)],
        )

    def test_free_extent_model_rejects_negative_or_zero_size(self):
        with self.assertRaises(ValueError):
            FreeExtent(2 * MIB, 0)
        with self.assertRaises(ValueError):
            FreeExtent(-512, 512)


if __name__ == "__main__":
    unittest.main()
