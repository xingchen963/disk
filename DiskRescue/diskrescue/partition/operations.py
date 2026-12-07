"""Side-effect-free partition operation planning; no physical disk I/O occurs."""
from __future__ import annotations
from dataclasses import dataclass, field
from .models import OperationStatus, OperationType, PartitionLayout, PartitionRole, PartitionTableType

@dataclass(frozen=True)
class PlannedOperation:
    operation: OperationType
    disk_path: str
    description: str
    status: OperationStatus = OperationStatus.PLANNED
    source_partition_numbers: tuple[int, ...] = ()
    target_start_bytes: int | None = None
    target_size_bytes: int | None = None
    warnings: tuple[str, ...] = ()
    metadata: dict[str, object] = field(default_factory=dict)

    @property
    def target_end_bytes_exclusive(self):
        if self.target_start_bytes is None or self.target_size_bytes is None:
            return None
        return self.target_start_bytes + self.target_size_bytes

@dataclass(frozen=True)
class PlanResult:
    plan: PlannedOperation | None
    errors: tuple[str, ...] = ()
    @property
    def valid(self):
        return self.plan is not None and not self.errors

def _aligned(value, sector):
    return value >= 0 and sector > 0 and value % sector == 0

def _validate_writable_layout(layout):
    errors = list(layout.validate())
    if not layout.geometry_verified:
        errors.append("partition-table usable bounds and metadata extents have not been verified; write planning is blocked")
    return tuple(errors)

def _available(layout, start, size):
    if start < 0 or size <= 0:
        return False
    end = start + size
    return any(start >= extent.start_bytes and end <= extent.end_bytes_exclusive
               for extent in layout.free_extents())

def _is_protected(partition):
    roles = {PartitionRole.EFI_SYSTEM, PartitionRole.MICROSOFT_RESERVED, PartitionRole.RECOVERY}
    if partition.role in roles:
        return True
    flags = {"boot", "system", "esp", "efi_system", "recovery", "msftres", "microsoft_reserved"}
    if flags.intersection(flag.casefold() for flag in partition.flags):
        return True
    keys = ("is_boot", "is_system", "is_efi", "is_recovery", "is_microsoft_reserved")
    return any(bool(partition.attributes.get(key)) for key in keys)

def _is_mounted(partition):
    return bool(partition.mount_points) or bool(partition.attributes.get("is_mounted"))

def _same_physical_disk(first, second):
    if first.device_path.strip().casefold() == second.device_path.strip().casefold():
        return True
    return bool(first.serial and second.serial) and first.serial.strip().casefold() == second.serial.strip().casefold()

def plan_create(layout, size_bytes, start_bytes=None, role=PartitionRole.DATA, name=""):
    errors = _validate_writable_layout(layout)
    if errors:
        return PlanResult(None, errors)
    if layout.table_type is not PartitionTableType.GPT:
        return PlanResult(None, (f"create planning for {layout.table_type.value} requires its dedicated allocator",))
    if role in {PartitionRole.PRIMARY, PartitionRole.EXTENDED, PartitionRole.LOGICAL}:
        return PlanResult(None, ("GPT does not use MBR primary/extended/logical roles",))
    if layout.max_partition_entries is None:
        return PlanResult(None, ("GPT partition entry capacity has not been read",))
    if len(layout.partitions) >= layout.max_partition_entries:
        return PlanResult(None, ("GPT partition entry array is full",))
    sector = layout.disk.logical_sector_size
    if size_bytes <= 0 or not _aligned(size_bytes, sector):
        return PlanResult(None, ("partition size must be positive and sector-aligned",))
    extents = layout.free_extents()
    if start_bytes is None:
        choices = [extent for extent in extents if extent.size_bytes >= size_bytes]
        if not choices:
            return PlanResult(None, ("no contiguous usable free extent is large enough",))
        start_bytes = max(choices, key=lambda extent: extent.size_bytes).start_bytes
    if not _aligned(start_bytes, sector):
        return PlanResult(None, ("partition start must be sector-aligned",))
    if not _available(layout, start_bytes, size_bytes):
        return PlanResult(None, ("requested extent is not entirely unallocated",))
    used = {part.number for part in layout.partitions}
    number = next((n for n in range(1, layout.max_partition_entries + 1) if n not in used), None)
    if number is None:
        return PlanResult(None, ("no free GPT partition entry is available",))
    return PlanResult(PlannedOperation(
        OperationType.CREATE, layout.disk.device_path, f"Create GPT partition {number} ({size_bytes} bytes)",
        target_start_bytes=start_bytes, target_size_bytes=size_bytes,
        warnings=("Plan only: GPT serialization and write transaction are not implemented.",),
        metadata={"partition_number": number, "role": role.value, "name": name, "disk_serial": layout.disk.serial,
                  "expected_layout_fingerprint": layout.layout_fingerprint},
    ))

def plan_delete(layout, partition_number):
    errors = _validate_writable_layout(layout)
    if errors:
        return PlanResult(None, errors)
    part = next((item for item in layout.partitions if item.number == partition_number), None)
    if part is None:
        return PlanResult(None, (f"partition {partition_number} does not exist",))
    if _is_protected(part):
        return PlanResult(None, ("protected system/reserved/recovery partition cannot be deleted by the generic workflow",))
    if _is_mounted(part):
        return PlanResult(None, ("mounted partition must be safely unmounted before a delete plan can be approved",))
    return PlanResult(PlannedOperation(
        OperationType.DELETE, layout.disk.device_path, f"Delete partition {partition_number}",
        source_partition_numbers=(partition_number,), target_start_bytes=part.start_bytes,
        target_size_bytes=part.size_bytes,
        warnings=("Removing a partition-table entry does not securely erase or recover its data.",),
        metadata={"disk_serial": layout.disk.serial,
                  "expected_layout_fingerprint": layout.layout_fingerprint},
    ))

def plan_merge(layout, first_number, second_number):
    errors = _validate_writable_layout(layout)
    if errors:
        return PlanResult(None, errors)
    if first_number == second_number:
        return PlanResult(None, ("merge requires two different partitions",))
    by_number = {part.number: part for part in layout.partitions}
    first, second = by_number.get(first_number), by_number.get(second_number)
    if first is None or second is None:
        return PlanResult(None, ("one or both partitions do not exist",))
    left, right = sorted((first, second), key=lambda part: part.start_bytes)
    if left.end_bytes_exclusive != right.start_bytes:
        return PlanResult(None, ("in-place merge requires adjacent partitions; otherwise use file-level migration",))
    if not left.filesystem or left.filesystem.casefold() != right.filesystem.casefold():
        return PlanResult(None, ("in-place merge requires the same recognized filesystem; otherwise use file-level migration",))
    if _is_protected(left) or _is_protected(right):
        return PlanResult(None, ("system/reserved/recovery partitions cannot be merged",))
    if _is_mounted(left) or _is_mounted(right):
        return PlanResult(None, ("both partitions must be safely unmounted before merge planning",))
    return PlanResult(PlannedOperation(
        OperationType.MERGE, layout.disk.device_path,
        f"Merge adjacent partitions {left.number} and {right.number}",
        source_partition_numbers=(left.number, right.number),
        target_start_bytes=left.start_bytes, target_size_bytes=left.size_bytes + right.size_bytes,
        warnings=("Plan only: filesystem shrink/move/expand is required before a table write.",
                  "Back up user data and validate filesystem metadata before execution."),
        metadata={"retained_partition": left.number, "removed_partition": right.number,
                  "disk_serial": layout.disk.serial,
                  "expected_layout_fingerprint": layout.layout_fingerprint},
    ))

def plan_copy(source_layout, source_partition_number, target_layout, target_start_bytes, target_size_bytes=None):
    source_errors = _validate_writable_layout(source_layout)
    target_errors = _validate_writable_layout(target_layout)
    if source_errors or target_errors:
        return PlanResult(None, source_errors + target_errors)
    source = next((part for part in source_layout.partitions if part.number == source_partition_number), None)
    if source is None:
        return PlanResult(None, (f"source partition {source_partition_number} does not exist",))
    if _is_mounted(source):
        return PlanResult(None, ("source must be safely dismounted or snapshotted before a consistent clone",))
    size = source.size_bytes if target_size_bytes is None else int(target_size_bytes)
    if size < source.size_bytes:
        return PlanResult(None, ("target must be at least as large as source",))
    sector = target_layout.disk.logical_sector_size
    if not _aligned(target_start_bytes, sector) or not _aligned(size, sector):
        return PlanResult(None, ("copy target must be sector-aligned",))
    if not _available(target_layout, target_start_bytes, size):
        return PlanResult(None, ("copy target extent is not entirely unallocated",))
    if _same_physical_disk(source_layout.disk, target_layout.disk):
        target_end = target_start_bytes + size
        if target_start_bytes < source.end_bytes_exclusive and source.start_bytes < target_end:
            return PlanResult(None, ("source and destination extents overlap on the same physical disk",))
    warnings = [
        "Plan only: verified block-copy/filesystem-copy backend is required.",
        "Destination filesystem identifiers may need regeneration to avoid UUID conflicts.",
    ]
    if size > source.size_bytes:
        warnings.append("Destination is larger than source; filesystem expansion is a separate operation.")
    return PlanResult(PlannedOperation(
        OperationType.COPY, target_layout.disk.device_path,
        f"Copy partition {source_partition_number} to {target_layout.disk.device_path}",
        source_partition_numbers=(source_partition_number,), target_start_bytes=target_start_bytes,
        target_size_bytes=size, warnings=tuple(warnings),
        metadata={
            "source_device_path": source_layout.disk.device_path,
            "source_serial": source_layout.disk.serial,
            "source_start_bytes": source.start_bytes,
            "source_size_bytes": source.size_bytes,
            "filesystem": source.filesystem,
            "disk_serial": target_layout.disk.serial,
            "source_layout_fingerprint": source_layout.layout_fingerprint,
            "target_layout_fingerprint": target_layout.layout_fingerprint,
        },
    ))

def plan_resize(layout, partition_number, new_size_bytes):
    errors = _validate_writable_layout(layout)
    if errors:
        return PlanResult(None, errors)
    part = next((item for item in layout.partitions if item.number == partition_number), None)
    if part is None:
        return PlanResult(None, (f"partition {partition_number} does not exist",))
    if _is_protected(part):
        return PlanResult(None, ("protected system/reserved/recovery partition cannot be resized generically",))
    if _is_mounted(part):
        return PlanResult(None, ("partition must be safely unmounted before resize planning",))
    sector = layout.disk.logical_sector_size
    if new_size_bytes <= 0 or not _aligned(new_size_bytes, sector):
        return PlanResult(None, ("new size must be positive and sector-aligned",))
    if new_size_bytes < part.size_bytes:
        return PlanResult(None, ("shrinking requires a filesystem-specific safety check",))
    growth = new_size_bytes - part.size_bytes
    if growth == 0:
        return PlanResult(None, ("new size equals current size",))
    if not _available(layout, part.end_bytes_exclusive, growth):
        return PlanResult(None, ("adjacent usable free space is insufficient",))
    return PlanResult(PlannedOperation(
        OperationType.RESIZE, layout.disk.device_path, f"Grow partition {partition_number}",
        source_partition_numbers=(partition_number,), target_start_bytes=part.start_bytes,
        target_size_bytes=new_size_bytes,
        warnings=("Filesystem-specific grow backend must be coordinated with the partition-table update.",),
        metadata={"disk_serial": layout.disk.serial,
                  "expected_layout_fingerprint": layout.layout_fingerprint},
    ))

def plan_split(layout, partition_number, retained_size_bytes, new_partition_name=""):
    errors = _validate_writable_layout(layout)
    if errors:
        return PlanResult(None, errors)
    part = next((item for item in layout.partitions if item.number == partition_number), None)
    if part is None:
        return PlanResult(None, (f"partition {partition_number} does not exist",))
    if _is_protected(part):
        return PlanResult(None, ("protected system/reserved/recovery partition cannot be split generically",))
    if _is_mounted(part):
        return PlanResult(None, ("partition must be safely unmounted before split planning",))
    if layout.table_type is not PartitionTableType.GPT:
        return PlanResult(None, (
            f"split planning for {layout.table_type.value} requires its dedicated allocator",
        ))
    if layout.max_partition_entries is None:
        return PlanResult(None, ("GPT partition entry capacity has not been read",))
    if len(layout.partitions) >= layout.max_partition_entries:
        return PlanResult(None, ("GPT partition entry array is full",))
    used_numbers = {item.number for item in layout.partitions}
    new_partition_number = next(
        (number for number in range(1, layout.max_partition_entries + 1)
         if number not in used_numbers),
        None,
    )
    if new_partition_number is None:
        return PlanResult(None, ("no free GPT partition entry is available",))
    sector = layout.disk.logical_sector_size
    if not _aligned(retained_size_bytes, sector):
        return PlanResult(None, ("retained size must be sector-aligned",))
    if retained_size_bytes <= 0 or retained_size_bytes >= part.size_bytes:
        return PlanResult(None, ("retained size must be smaller than the original partition",))
    new_size = part.size_bytes - retained_size_bytes
    new_start = part.start_bytes + retained_size_bytes
    return PlanResult(PlannedOperation(
        OperationType.SPLIT, layout.disk.device_path,
        f"Split partition {partition_number} into {retained_size_bytes} and {new_size} bytes",
        source_partition_numbers=(partition_number,), target_start_bytes=new_start, target_size_bytes=new_size,
        warnings=("Plan only: shrink the existing filesystem before changing its partition boundary.",
                  "The new partition requires a separate filesystem creation or migration step."),
        metadata={
            "retained_partition": partition_number,
            "retained_size_bytes": retained_size_bytes,
            "new_partition_size_bytes": new_size,
            "new_partition_name": new_partition_name,
            "new_partition_number": new_partition_number,
            "filesystem": part.filesystem,
            "disk_serial": layout.disk.serial,
            "expected_layout_fingerprint": layout.layout_fingerprint,
        },
    ))

@dataclass
class OperationQueue:
    operations: list[PlannedOperation] = field(default_factory=list)

    @staticmethod
    def _overlap(first, second):
        if first.target_start_bytes is None or second.target_start_bytes is None:
            return False
        first_end, second_end = first.target_end_bytes_exclusive, second.target_end_bytes_exclusive
        if first_end is None or second_end is None:
            return False
        return first.target_start_bytes < second_end and second.target_start_bytes < first_end

    @staticmethod
    def _same_disk(first, second):
        serial_a = str(first.metadata.get("disk_serial") or "").strip().casefold()
        serial_b = str(second.metadata.get("disk_serial") or "").strip().casefold()
        if serial_a and serial_b and serial_a == serial_b:
            return True
        return first.disk_path.strip().casefold() == second.disk_path.strip().casefold()

    def add(self, result):
        if not result.valid or result.plan is None:
            raise ValueError("; ".join(result.errors) or "invalid operation")
        for existing in self.operations:
            if self._same_disk(existing, result.plan) and self._overlap(existing, result.plan):
                raise ValueError("operation target range conflicts with an operation already in the queue")
        self.operations.append(result.plan)
        return result.plan

    def remove(self, index):
        return self.operations.pop(index)

    def clear(self):
        self.operations.clear()

    def __len__(self):
        return len(self.operations)
