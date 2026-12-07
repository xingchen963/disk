import unittest
from diskrescue.partition.models import DiskIdentity,Partition,PartitionLayout,PartitionRole,PartitionTableType
from diskrescue.partition.operations import OperationQueue,OperationType,plan_copy,plan_create,plan_delete,plan_merge,plan_resize

class PartitionManagerCoreTests(unittest.TestCase):
    def setUp(self):
        self.disk=DiskIdentity(r"\\.\PhysicalDrive7","Test disk","TEST-001",10*1024*1024,512,4096,"","windows")
        self.layout=PartitionLayout(self.disk,PartitionTableType.GPT,[
            Partition(1,1024*1024,2*1024*1024,PartitionTableType.GPT,PartitionRole.DATA,filesystem="NTFS"),
            Partition(2,3*1024*1024,2*1024*1024,PartitionTableType.GPT,PartitionRole.DATA,filesystem="NTFS")])
        target=DiskIdentity(r"\\.\PhysicalDrive8","Target","TARGET-001",10*1024*1024,512,4096,"","windows")
        self.target=PartitionLayout(target,PartitionTableType.GPT,[])

    def test_free_extents(self):
        self.assertEqual([(x.start_bytes,x.size_bytes) for x in self.layout.free_extents()],
                         [(0,1024*1024),(5*1024*1024,5*1024*1024)])
    def test_create_plan(self):
        p=plan_create(self.layout,1024*1024); self.assertTrue(p.valid,p.errors)
        self.assertEqual(p.plan.operation,OperationType.CREATE)
        self.assertEqual(p.plan.target_start_bytes,5*1024*1024)
    def test_create_rejects_occupied_or_unaligned(self):
        self.assertFalse(plan_create(self.layout,512,start_bytes=1024*1024).valid)
        self.assertFalse(plan_create(self.layout,512,start_bytes=1).valid)
    def test_delete_blocks_efi(self):
        self.layout.partitions.append(Partition(3,6*1024*1024,1024*1024,PartitionTableType.GPT,PartitionRole.EFI_SYSTEM))
        result=plan_delete(self.layout,3); self.assertFalse(result.valid)
    def test_delete_is_plan_only(self):
        result=plan_delete(self.layout,1); self.assertTrue(result.valid)
        self.assertEqual(len(self.layout.partitions),2)
    def test_merge_adjacent_same_fs(self):
        result=plan_merge(self.layout,1,2); self.assertTrue(result.valid,result.errors)
        self.assertEqual(result.plan.target_size_bytes,4*1024*1024)
        self.assertTrue(result.plan.warnings)
    def test_merge_rejects_incompatible_fs(self):
        self.layout.partitions[1]=Partition(2,3*1024*1024,2*1024*1024,PartitionTableType.GPT,PartitionRole.DATA,filesystem="ext4")
        self.assertFalse(plan_merge(self.layout,1,2).valid)
    def test_copy_plan(self):
        result=plan_copy(self.layout,1,self.target,1024*1024); self.assertTrue(result.valid,result.errors)
        self.assertEqual(result.plan.operation,OperationType.COPY)
    def test_copy_rejects_small_target(self):
        self.assertFalse(plan_copy(self.layout,1,self.target,1024*1024,512).valid)
    def test_resize_grow_only(self):
        self.assertTrue(plan_resize(self.layout,2,3*1024*1024).valid)
        self.assertFalse(plan_resize(self.layout,1,1024*1024).valid)
    def test_queue_rejects_invalid_plan(self):
        q=OperationQueue(); q.add(plan_create(self.layout,512*1024))
        with self.assertRaises(ValueError):q.add(plan_delete(self.layout,999))

if __name__=="__main__":unittest.main()
