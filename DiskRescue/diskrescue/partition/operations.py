"""Side-effect-free partition operation planning; no disk I/O occurs here."""
from __future__ import annotations
from dataclasses import dataclass,field
from .models import OperationStatus,OperationType,PartitionLayout,PartitionRole,PartitionTableType

@dataclass(frozen=True)
class PlannedOperation:
    operation:OperationType
    disk_path:str
    description:str
    status:OperationStatus=OperationStatus.PLANNED
    source_partition_numbers:tuple[int,...]=()
    target_start_bytes:int|None=None
    target_size_bytes:int|None=None
    warnings:tuple[str,...]=()
    metadata:dict[str,object]=field(default_factory=dict)

@dataclass(frozen=True)
class PlanResult:
    plan:PlannedOperation|None
    errors:tuple[str,...]=()
    @property
    def valid(self): return self.plan is not None and not self.errors

def _aligned(value,sector): return value>=0 and value%sector==0
def _available(layout,start,size):
    end=start+size
    return any(start>=e.start_bytes and end<=e.end_bytes_exclusive for e in layout.free_extents())

def plan_create(layout,size_bytes,start_bytes=None,role=PartitionRole.DATA,name=""):
    errors=layout.validate()
    if errors:return PlanResult(None,tuple(errors))
    sector=layout.disk.logical_sector_size
    if size_bytes<=0 or not _aligned(size_bytes,sector):return PlanResult(None,("partition size must be positive and sector-aligned",))
    extents=layout.free_extents()
    if start_bytes is None:
        choices=[e for e in extents if e.size_bytes>=size_bytes]
        if not choices:return PlanResult(None,("no contiguous free extent is large enough",))
        start_bytes=max(choices,key=lambda e:e.size_bytes).start_bytes
    if not _aligned(start_bytes,sector):return PlanResult(None,("partition start must be sector-aligned",))
    if not _available(layout,start_bytes,size_bytes):return PlanResult(None,("requested extent is not entirely unallocated",))
    if layout.table_type is PartitionTableType.MBR:
        allowed={PartitionRole.PRIMARY,PartitionRole.EXTENDED,PartitionRole.LOGICAL,PartitionRole.DATA}
        if role not in allowed:return PlanResult(None,("partition role is not representable by MBR",))
        if len(layout.partitions)>=128:return PlanResult(None,("MBR partition safety limit reached",))
    number=max((p.number for p in layout.partitions),default=0)+1
    return PlanResult(PlannedOperation(OperationType.CREATE,layout.disk.device_path,
        f"Create partition {number} ({size_bytes} bytes)",target_start_bytes=start_bytes,
        target_size_bytes=size_bytes,metadata={"partition_number":number,"role":role.value,"name":name}))

def plan_delete(layout,partition_number):
    errors=layout.validate()
    if errors:return PlanResult(None,tuple(errors))
    part=next((p for p in layout.partitions if p.number==partition_number),None)
    if part is None:return PlanResult(None,(f"partition {partition_number} does not exist",))
    protected={PartitionRole.EFI_SYSTEM,PartitionRole.MICROSOFT_RESERVED,PartitionRole.RECOVERY}
    if part.role in protected:return PlanResult(None,("protected system/reserved/recovery partition cannot be deleted by the generic workflow",))
    return PlanResult(PlannedOperation(OperationType.DELETE,layout.disk.device_path,
        f"Delete partition {partition_number}",source_partition_numbers=(partition_number,),
        target_start_bytes=part.start_bytes,target_size_bytes=part.size_bytes,
        warnings=("Removing a partition-table entry does not securely erase or recover its data.",)))

def plan_merge(layout,first_number,second_number):
    errors=layout.validate()
    if errors:return PlanResult(None,tuple(errors))
    if first_number==second_number:return PlanResult(None,("merge requires two different partitions",))
    by={p.number:p for p in layout.partitions}; first=by.get(first_number); second=by.get(second_number)
    if first is None or second is None:return PlanResult(None,("one or both partitions do not exist",))
    left,right=sorted((first,second),key=lambda p:p.start_bytes)
    if left.end_bytes_exclusive!=right.start_bytes:return PlanResult(None,("in-place merge requires adjacent partitions; otherwise use file-level migration",))
    if left.filesystem.casefold()!=right.filesystem.casefold():return PlanResult(None,("different filesystems cannot be merged in place; use file-level migration",))
    protected={PartitionRole.EFI_SYSTEM,PartitionRole.MICROSOFT_RESERVED,PartitionRole.RECOVERY}
    if left.role in protected or right.role in protected:return PlanResult(None,("system/reserved/recovery partitions cannot be merged",))
    return PlanResult(PlannedOperation(OperationType.MERGE,layout.disk.device_path,
        f"Merge adjacent partitions {left.number} and {right.number}",
        source_partition_numbers=(left.number,right.number),target_start_bytes=left.start_bytes,
        target_size_bytes=left.size_bytes+right.size_bytes,
        warnings=("Plan only: a filesystem-specific shrink/move/expand engine is required before any table write.",
                  "Back up user data and validate filesystem metadata before execution."),
        metadata={"retained_partition":left.number,"removed_partition":right.number}))

def plan_copy(source_layout,source_partition_number,target_layout,target_start_bytes,target_size_bytes=None):
    errors=source_layout.validate()+target_layout.validate()
    if errors:return PlanResult(None,tuple(errors))
    source=next((p for p in source_layout.partitions if p.number==source_partition_number),None)
    if source is None:return PlanResult(None,(f"source partition {source_partition_number} does not exist",))
    size=source.size_bytes if target_size_bytes is None else int(target_size_bytes)
    if size<=0 or size<source.size_bytes:return PlanResult(None,("target must be at least as large as source",))
    sector=target_layout.disk.logical_sector_size
    if not _aligned(target_start_bytes,sector) or not _aligned(size,sector):return PlanResult(None,("copy target must be sector-aligned",))
    if not _available(target_layout,target_start_bytes,size):return PlanResult(None,("copy target extent is not entirely unallocated",))
    same=(source_layout.disk.device_path==target_layout.disk.device_path and source_layout.disk.serial==target_layout.disk.serial)
    if same and target_start_bytes<source.end_bytes_exclusive and source.start_bytes<target_start_bytes+size:
        return PlanResult(None,("source and destination extents overlap",))
    return PlanResult(PlannedOperation(OperationType.COPY,target_layout.disk.device_path,
        f"Copy partition {source_partition_number} to {target_layout.disk.device_path}",
        source_partition_numbers=(source_partition_number,),target_start_bytes=target_start_bytes,target_size_bytes=size,
        warnings=("Plan only: verified block-copy/filesystem-copy backend is required.",
                  "Destination filesystem identifiers may need regeneration to avoid UUID conflicts."),
        metadata={"source_device_path":source_layout.disk.device_path,"source_start_bytes":source.start_bytes,
                  "source_size_bytes":source.size_bytes,"filesystem":source.filesystem}))

def plan_resize(layout,partition_number,new_size_bytes):
    errors=layout.validate()
    if errors:return PlanResult(None,tuple(errors))
    part=next((p for p in layout.partitions if p.number==partition_number),None)
    if part is None:return PlanResult(None,(f"partition {partition_number} does not exist",))
    sector=layout.disk.logical_sector_size
    if new_size_bytes<=0 or not _aligned(new_size_bytes,sector):return PlanResult(None,("new size must be positive and sector-aligned",))
    if new_size_bytes<part.size_bytes:return PlanResult(None,("shrinking requires a filesystem-specific safety check",))
    growth=new_size_bytes-part.size_bytes
    if growth==0:return PlanResult(None,("new size equals current size",))
    if not _available(layout,part.end_bytes_exclusive,growth):return PlanResult(None,("adjacent free space is insufficient",))
    return PlanResult(PlannedOperation(OperationType.RESIZE,layout.disk.device_path,
        f"Grow partition {partition_number}",source_partition_numbers=(partition_number,),
        target_start_bytes=part.start_bytes,target_size_bytes=new_size_bytes,
        warnings=("Filesystem-specific grow backend must be coordinated with the partition-table update.",)))

@dataclass
class OperationQueue:
    operations:list[PlannedOperation]=field(default_factory=list)
    def add(self,result):
        if not result.valid or result.plan is None:raise ValueError("; ".join(result.errors) or "invalid operation")
        self.operations.append(result.plan); return result.plan
    def clear(self):self.operations.clear()
    def __len__(self):return len(self.operations)
