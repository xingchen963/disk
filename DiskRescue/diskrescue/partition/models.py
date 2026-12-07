"""Platform-neutral partition domain models."""
from __future__ import annotations
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

class PartitionTableType(str, Enum):
    GPT="gpt"; MBR="mbr"; APM="apm"; BSD_DISKLABEL="bsd_disklabel"
    SOLARIS_VTOC="solaris_vtoc"; SGI_DVH="sgi_dvh"; AIX="aix"
    AMIGA_RDB="amiga_rdb"; PC98="pc98"; UNKNOWN="unknown"

class PartitionRole(str, Enum):
    PRIMARY="primary"; EXTENDED="extended"; LOGICAL="logical"
    EFI_SYSTEM="efi_system"; MICROSOFT_RESERVED="microsoft_reserved"
    RECOVERY="recovery"; DATA="data"; SWAP="swap"; LVM="lvm"; RAID="raid"; UNKNOWN="unknown"

class OperationType(str, Enum):
    APPLY_CHANGES="apply_changes"
    QUICK_PARTITION="quick_partition"
    CREATE="create"; DELETE="delete"; RESIZE="resize"; MOVE="move"; MERGE="merge"; SPLIT="split"; COPY="copy"
    FORMAT="format"; CHANGE_TYPE="change_type"; CHANGE_LABEL="change_label"
    SET_VOLUME_SERIAL="set_volume_serial"; HIDE="hide"; UNHIDE="unhide"; SET_FLAG="set_flag"
    BACKUP_PARTITION="backup_partition"; BACKUP_TABLE="backup_table"
    RESTORE_TABLE="restore_table"; REPAIR_TABLE="repair_table"
    CLONE_DISK="clone_disk"; SEARCH_LOST="search_lost"

class OperationStatus(str, Enum):
    PLANNED="planned"; VALIDATED="validated"; BLOCKED="blocked"; EXECUTING="executing"
    SUCCEEDED="succeeded"; FAILED="failed"; CANCELLED="cancelled"

@dataclass(frozen=True)
class DiskIdentity:
    device_path: str
    model: str=""
    serial: str=""
    size_bytes: int=0
    logical_sector_size: int=512
    physical_sector_size: int=512
    bus_type: str=""
    platform: str=""
    def __post_init__(self):
        if not self.device_path.strip(): raise ValueError("device_path must not be empty")
        if self.size_bytes < 0: raise ValueError("size_bytes must be non-negative")
        if self.logical_sector_size <= 0 or self.physical_sector_size <= 0: raise ValueError("sector sizes must be positive")
        if self.size_bytes and self.size_bytes % self.logical_sector_size: raise ValueError("disk size must align to logical sector size")

@dataclass(frozen=True)
class Partition:
    number: int
    start_bytes: int
    size_bytes: int
    table_type: PartitionTableType
    role: PartitionRole=PartitionRole.UNKNOWN
    type_id: str=""
    unique_id: str=""
    name: str=""
    filesystem: str=""
    filesystem_label: str=""
    mount_points: tuple[str,...]=()
    flags: tuple[str,...]=()
    attributes: dict[str,Any]=field(default_factory=dict)
    @property
    def end_bytes_exclusive(self): return self.start_bytes+self.size_bytes
    def validate_bounds(self,disk:DiskIdentity):
        if self.number<1: raise ValueError("partition number must be positive")
        if self.start_bytes<0 or self.size_bytes<=0: raise ValueError("partition extent must be positive")
        if self.end_bytes_exclusive>disk.size_bytes: raise ValueError("partition exceeds disk capacity")
        if self.start_bytes%disk.logical_sector_size: raise ValueError("partition start is not sector-aligned")
        if self.size_bytes%disk.logical_sector_size: raise ValueError("partition size is not sector-aligned")

@dataclass(frozen=True)
class FreeExtent:
    start_bytes:int
    size_bytes:int
    @property
    def end_bytes_exclusive(self): return self.start_bytes+self.size_bytes

@dataclass
class PartitionLayout:
    disk:DiskIdentity
    table_type:PartitionTableType
    partitions:list[Partition]=field(default_factory=list)
    warnings:list[str]=field(default_factory=list)
    source:str="raw"
    def validate(self)->list[str]:
        errors=[]; seen=set(); previous_end=0
        for part in sorted(self.partitions,key=lambda p:p.start_bytes):
            if part.number in seen: errors.append(f"duplicate partition number: {part.number}")
            seen.add(part.number)
            try: part.validate_bounds(self.disk)
            except ValueError as exc: errors.append(f"partition {part.number}: {exc}")
            if part.start_bytes<previous_end: errors.append(f"partition {part.number}: overlaps previous partition")
            previous_end=max(previous_end,part.end_bytes_exclusive)
        if self.table_type is PartitionTableType.MBR and len(self.partitions)>128:
            errors.append("MBR partition entry/logical-chain safety limit reached")
        return errors
    def free_extents(self)->list[FreeExtent]:
        errors=self.validate()
        if errors: raise ValueError("invalid layout: "+"; ".join(errors))
        result=[]; cursor=0
        for part in sorted(self.partitions,key=lambda p:p.start_bytes):
            if part.start_bytes>cursor: result.append(FreeExtent(cursor,part.start_bytes-cursor))
            cursor=part.end_bytes_exclusive
        if cursor<self.disk.size_bytes: result.append(FreeExtent(cursor,self.disk.size_bytes-cursor))
        return result
