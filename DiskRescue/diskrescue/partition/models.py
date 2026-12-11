"""Platform-neutral partition domain models; all geometry is byte-based."""
from __future__ import annotations
from dataclasses import dataclass, field
from enum import Enum
from typing import Any
import hashlib
import json

class PartitionTableType(str, Enum):
    GPT="gpt"; MBR="mbr"; APM="apm"; BSD_DISKLABEL="bsd_disklabel"
    SOLARIS_VTOC="solaris_vtoc"; SGI_DVH="sgi_dvh"; AIX="aix"
    AMIGA_RDB="amiga_rdb"; PC98="pc98"; UNKNOWN="unknown"

class PartitionRole(str, Enum):
    PRIMARY="primary"; EXTENDED="extended"; LOGICAL="logical"
    EFI_SYSTEM="efi_system"; MICROSOFT_RESERVED="microsoft_reserved"
    RECOVERY="recovery"; DATA="data"; SWAP="swap"; LVM="lvm"
    RAID="raid"; UNKNOWN="unknown"

class OperationType(str, Enum):
    APPLY_CHANGES="apply_changes"; QUICK_PARTITION="quick_partition"
    CREATE="create"; DELETE="delete"; RESIZE="resize"; MOVE="move"
    MERGE="merge"; SPLIT="split"; COPY="copy"; FORMAT="format"
    CHANGE_TYPE="change_type"; CHANGE_LABEL="change_label"
    SET_VOLUME_SERIAL="set_volume_serial"; HIDE="hide"; UNHIDE="unhide"
    SET_FLAG="set_flag"; BACKUP_PARTITION="backup_partition"
    BACKUP_TABLE="backup_table"; RESTORE_TABLE="restore_table"
    REPAIR_TABLE="repair_table"; CLONE_DISK="clone_disk"; SEARCH_LOST="search_lost"

class OperationStatus(str, Enum):
    PLANNED="planned"; VALIDATED="validated"; BLOCKED="blocked"
    EXECUTING="executing"; SUCCEEDED="succeeded"; FAILED="failed"
    CANCELLED="cancelled"

@dataclass(frozen=True)
class DiskIdentity:
    device_path: str
    model: str = ""
    serial: str = ""
    size_bytes: int = 0
    logical_sector_size: int = 512
    physical_sector_size: int = 512
    bus_type: str = ""
    platform: str = ""

    def __post_init__(self):
        if not isinstance(self.device_path, str) or not self.device_path.strip():
            raise ValueError("device_path must not be empty")
        if self.size_bytes <= 0:
            raise ValueError("size_bytes must be positive")
        if self.logical_sector_size <= 0 or self.physical_sector_size <= 0:
            raise ValueError("sector sizes must be positive")
        if self.physical_sector_size % self.logical_sector_size:
            raise ValueError("physical sector size must be a multiple of logical sector size")
        if self.size_bytes % self.logical_sector_size:
            raise ValueError("disk size must align to logical sector size")

    @property
    def identity_key(self):
        return (self.serial.strip().casefold(), self.device_path.strip().casefold(),
                self.size_bytes, self.model.strip().casefold())

@dataclass(frozen=True)
class Partition:
    number: int
    start_bytes: int
    size_bytes: int
    table_type: PartitionTableType
    role: PartitionRole = PartitionRole.UNKNOWN
    type_id: str = ""
    unique_id: str = ""
    name: str = ""
    filesystem: str = ""
    filesystem_label: str = ""
    mount_points: tuple[str, ...] = ()
    flags: tuple[str, ...] = ()
    attributes: dict[str, Any] = field(default_factory=dict)

    @property
    def end_bytes_exclusive(self):
        return self.start_bytes + self.size_bytes

    def validate_bounds(self, disk):
        if self.number < 1:
            raise ValueError("partition number must be positive")
        if self.start_bytes < 0 or self.size_bytes <= 0:
            raise ValueError("partition extent must have a non-negative start and positive size")
        if self.end_bytes_exclusive > disk.size_bytes:
            raise ValueError("partition exceeds disk capacity")
        if self.start_bytes % disk.logical_sector_size:
            raise ValueError("partition start is not logically sector-aligned")
        if self.size_bytes % disk.logical_sector_size:
            raise ValueError("partition size is not logically sector-aligned")

@dataclass(frozen=True)
class FreeExtent:
    start_bytes: int
    size_bytes: int

    def __post_init__(self):
        if self.start_bytes < 0 or self.size_bytes <= 0:
            raise ValueError("extent must have a non-negative start and positive size")

    @property
    def end_bytes_exclusive(self):
        return self.start_bytes + self.size_bytes

@dataclass
class PartitionLayout:
    disk: DiskIdentity
    table_type: PartitionTableType
    partitions: list[Partition] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    source: str = "raw"
    usable_start_bytes: int = 0
    usable_end_bytes: int | None = None
    metadata_extents: list[FreeExtent] = field(default_factory=list)
    geometry_verified: bool = False
    max_partition_entries: int | None = None

    def validate(self):
        from .validator import validate_layout
        return validate_layout(self)

    def free_extents(self):
        from .validator import calculate_free_extents
        return calculate_free_extents(self)

    @property
    def effective_usable_end_bytes(self):
        return self.disk.size_bytes if self.usable_end_bytes is None else self.usable_end_bytes

    @property
    def layout_fingerprint(self) -> str:
        """Stable digest used to detect stale layouts before future write operations."""
        payload = {
            "disk_identity": self.disk.identity_key,
            "disk_size_bytes": self.disk.size_bytes,
            "logical_sector_size": self.disk.logical_sector_size,
            "physical_sector_size": self.disk.physical_sector_size,
            "table_type": self.table_type.value,
            "usable_start_bytes": self.usable_start_bytes,
            "usable_end_bytes": self.effective_usable_end_bytes,
            "max_partition_entries": self.max_partition_entries,
            "metadata_extents": sorted(
                (item.start_bytes, item.size_bytes) for item in self.metadata_extents
            ),
            "geometry_verified": self.geometry_verified,
            "partitions": [
                {
                    "number": item.number,
                    "start_bytes": item.start_bytes,
                    "size_bytes": item.size_bytes,
                    "table_type": item.table_type.value,
                    "role": item.role.value,
                    "type_id": item.type_id,
                    "unique_id": item.unique_id,
                    "name": item.name,
                    "filesystem": item.filesystem,
                    "mount_points": sorted(item.mount_points),
                    "flags": sorted(item.flags),
                    "attributes": item.attributes,
                }
                for item in sorted(self.partitions, key=lambda part: part.number)
            ],
        }
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), default=str
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()
