"""Side-effect-free partition operation planning; no disk I/O occurs here."""
from __future__ import annotations

from dataclasses import dataclass, field

from .models import (
    OperationStatus,
    OperationType,
    PartitionLayout,
    PartitionRole,
    PartitionTableType,
)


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


@dataclass(frozen=True)
class PlanResult:
    plan: PlannedOperation | None
    errors: tuple[str, ...] = ()

    @property
    def valid(self) -> bool:
        return self.plan is not None and not self.errors


def _aligned(value: int, sector: int) -> bool:
    return value >= 0 and sector > 0 and value % sector == 0


def _available(layout: PartitionLayout, start: int, size: int) -> bool:
    if start < 0 or size <= 0:
        return False
    end = start + size
    return any(
        start >= extent.start_bytes and end <= extent.end_bytes_exclusive
        for extent in layout.free_extents()
    )


def _validate_layout(layout: PartitionLayout) -> tuple[str, ...]:
    return tuple(layout.validate())


def _mbr_create_error(layout: PartitionLayout, role: PartitionRole) -> str | None:
    if layout.table_type is not PartitionTableType.MBR:
        return None
    allowed = {
        PartitionRole.PRIMARY,
        PartitionRole.EXTENDED,
        PartitionRole.LOGICAL,
        PartitionRole.DATA,
    }
    if role not in allowed:
        return "partition role is not representable by MBR"
    if len(layout.partitions) >= 128:
        return "MBR partition safety limit reached"
    # The four top-level MBR entries and the EBR chain are not interchangeable.
    # Until the MBR-specific allocator models those rules, don't claim this plan
    # is a safe primary/extended/logical allocation.
    if role in {PartitionRole.PRIMARY, PartitionRole.EXTENDED, PartitionRole.LOGICAL}:
        return "MBR primary/extended/logical allocation requires the MBR-specific planner"
    top_level = [
        part for part in layout.partitions
        if part.role is not PartitionRole.LOGICAL
    ]
    if len(top_level) >= 4:
        return "MBR top-level partition entry limit reached"
    return None


def plan_create(
    layout: PartitionLayout,
    size_bytes: int,
    start_bytes: int | None = None,
    role: PartitionRole = PartitionRole.DATA,
    name: str = "",
) -> PlanResult:
    errors = _validate_layout(layout)
    if errors:
        return PlanResult(None, errors)
    sector = layout.disk.logical_sector_size
    if size_bytes <= 0 or not _aligned(size_bytes, sector):
        return PlanResult(None, ("partition size must be positive and sector-aligned",))
    extents = layout.free_extents()
    if start_bytes is None:
        candidates = [extent for extent in extents if extent.size_bytes >= size_bytes]
        if not candidates:
            return PlanResult(None, ("no contiguous free extent is large enough",))
        start_bytes = max(candidates, key=lambda extent: extent.size_bytes).start_bytes
    if not _aligned(start_bytes, sector):
        return PlanResult(None, ("partition start must be sector-aligned",))
    if not _available(layout, start_bytes, size_bytes):
        return PlanResult(None, ("requested extent is not entirely unallocated",))
    mbr_error = _mbr_create_error(layout, role)
    if mbr_error:
        return PlanResult(None, (mbr_error,))
    number = max((part.number for part in layout.partitions), default=0) + 1
    return PlanResult(PlannedOperation(
        OperationType.CREATE,
        layout.disk.device_path,
        f"Create partition {number} ({size_bytes} bytes)",
        target_start_bytes=start_bytes,
        target_size_bytes=size_bytes,
        metadata={"partition_number": number, "role": role.value, "name": name},
    ))


def plan_delete(layout: PartitionLayout, partition_number: int) -> PlanResult:
    errors = _validate_layout(layout)
    if errors:
        return PlanResult(None, errors)
    part = next((item for item in layout.partitions if item.number == partition_number), None)
    if part is None:
        return PlanResult(None, (f"partition {partition_number} does not exist",))
    protected = {
        PartitionRole.EFI_SYSTEM,
        PartitionRole.MICROSOFT_RESERVED,
        PartitionRole.RECOVERY,
    }
    if part.role in protected:
        return PlanResult(None, (
            "protected system/reserved/recovery partition cannot be deleted by the generic workflow",
        ))
    return PlanResult(PlannedOperation(
        OperationType.DELETE,
        layout.disk.device_path,
        f"Delete partition {partition_number}",
        source_partition_numbers=(partition_number,),
        target_start_bytes=part.start_bytes,
        target_size_bytes=part.size_bytes,
        warnings=("Removing a partition-table entry does not securely erase or recover its data.",),
    ))


def plan_merge(
    layout: PartitionLayout,
    first_number: int,
    second_number: int,
) -> PlanResult:
    errors = _validate_layout(layout)
    if errors:
        return PlanResult(None, errors)
    if first_number == second_number:
        return PlanResult(None, ("merge requires two different partitions",))
    by_number = {part.number: part for part in layout.partitions}
    first = by_number.get(first_number)
    second = by_number.get(second_number)
    if first is None or second is None:
        return PlanResult(None, ("one or both partitions do not exist",))
    left, right = sorted((first, second), key=lambda part: part.start_bytes)
    if left.end_bytes_exclusive != right.start_bytes:
        return PlanResult(None, (
            "in-place merge requires adjacent partitions; otherwise use file-level migration",
        ))
    if left.filesystem.casefold() != right.filesystem.casefold():
        return PlanResult(None, (
            "different filesystems cannot be merged in place; use file-level migration",
        ))
    protected = {
        PartitionRole.EFI_SYSTEM,
        PartitionRole.MICROSOFT_RESERVED,
        PartitionRole.RECOVERY,
    }
    if left.role in protected or right.role in protected:
        return PlanResult(None, ("system/reserved/recovery partitions cannot be merged",))
    return PlanResult(PlannedOperation(
        OperationType.MERGE,
        layout.disk.device_path,
        f"Merge adjacent partitions {left.number} and {right.number}",
        source_partition_numbers=(left.number, right.number),
        target_start_bytes=left.start_bytes,
        target_size_bytes=left.size_bytes + right.size_bytes,
        warnings=(
            "Plan only: a filesystem-specific shrink/move/expand engine is required before any table write.",
            "Back up user data and validate filesystem metadata before execution.",
        ),
        metadata={"retained_partition": left.number, "removed_partition": right.number},
    ))


def plan_copy(
    source_layout: PartitionLayout,
    source_partition_number: int,
    target_layout: PartitionLayout,
    target_start_bytes: int,
    target_size_bytes: int | None = None,
) -> PlanResult:
    source_errors = _validate_layout(source_layout)
    target_errors = _validate_layout(target_layout)
    if source_errors or target_errors:
        return PlanResult(None, source_errors + target_errors)
    source = next(
        (part for part in source_layout.partitions if part.number == source_partition_number),
        None,
    )
    if source is None:
        return PlanResult(None, (f"source partition {source_partition_number} does not exist",))
    size = source.size_bytes if target_size_bytes is None else int(target_size_bytes)
    if size < source.size_bytes:
        return PlanResult(None, ("target must be at least as large as source",))
    target_sector = target_layout.disk.logical_sector_size
    if not _aligned(target_start_bytes, target_sector) or not _aligned(size, target_sector):
        return PlanResult(None, ("copy target must be positive and sector-aligned",))
    if not _available(target_layout, target_start_bytes, size):
        return PlanResult(None, ("copy target extent is not entirely unallocated",))
    same_device = source_layout.disk.device_path == target_layout.disk.device_path
    same_serial = (
        bool(source_layout.disk.serial)
        and source_layout.disk.serial == target_layout.disk.serial
    )
    if same_device or same_serial:
        target_end = target_start_bytes + size
        if target_start_bytes < source.end_bytes_exclusive and source.start_bytes < target_end:
            return PlanResult(None, ("source and destination extents overlap on the same physical disk",))
    return PlanResult(PlannedOperation(
        OperationType.COPY,
        target_layout.disk.device_path,
        f"Copy partition {source_partition_number} to {target_layout.disk.device_path}",
        source_partition_numbers=(source_partition_number,),
        target_start_bytes=target_start_bytes,
        target_size_bytes=size,
        warnings=(
            "Plan only: verified block-copy/filesystem-copy backend is required.",
            "Destination filesystem identifiers may need regeneration to avoid UUID conflicts.",
        ),
        metadata={
            "source_device_path": source_layout.disk.device_path,
            "source_serial": source_layout.disk.serial,
            "source_start_bytes": source.start_bytes,
            "source_size_bytes": source.size_bytes,
            "filesystem": source.filesystem,
        },
    ))


def plan_resize(
    layout: PartitionLayout,
    partition_number: int,
    new_size_bytes: int,
) -> PlanResult:
    errors = _validate_layout(layout)
    if errors:
        return PlanResult(None, errors)
    part = next((item for item in layout.partitions if item.number == partition_number), None)
    if part is None:
        return PlanResult(None, (f"partition {partition_number} does not exist",))
    sector = layout.disk.logical_sector_size
    if new_size_bytes <= 0 or not _aligned(new_size_bytes, sector):
        return PlanResult(None, ("new size must be positive and sector-aligned",))
    if new_size_bytes < part.size_bytes:
        return PlanResult(None, ("shrinking requires a filesystem-specific safety check",))
    growth = new_size_bytes - part.size_bytes
    if growth == 0:
        return PlanResult(None, ("new size equals current size",))
    if not _available(layout, part.end_bytes_exclusive, growth):
        return PlanResult(None, ("adjacent free space is insufficient",))
    return PlanResult(PlannedOperation(
        OperationType.RESIZE,
        layout.disk.device_path,
        f"Grow partition {partition_number}",
        source_partition_numbers=(partition_number,),
        target_start_bytes=part.start_bytes,
        target_size_bytes=new_size_bytes,
        warnings=("Filesystem-specific grow backend must be coordinated with the partition-table update.",),
    ))


@dataclass
class OperationQueue:
    """In-memory operation preview queue. It never performs I/O."""

    operations: list[PlannedOperation] = field(default_factory=list)

    def add(self, result: PlanResult) -> PlannedOperation:
        if not result.valid or result.plan is None:
            raise ValueError("; ".join(result.errors) or "invalid operation")
        self.operations.append(result.plan)
        return result.plan

    def clear(self) -> None:
        self.operations.clear()

    def __len__(self) -> int:
        return len(self.operations)
