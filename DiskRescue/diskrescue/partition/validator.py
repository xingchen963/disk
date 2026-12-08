"""Partition geometry validation and free-space calculation."""
from __future__ import annotations

from .models import FreeExtent, PartitionLayout


def _overlaps(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    return a_start < b_end and b_start < a_end


def validate_layout(layout: PartitionLayout) -> list[str]:
    """Validate normalized partition geometry without performing device I/O."""
    errors: list[str] = []
    disk = layout.disk
    sector = disk.logical_sector_size
    usable_start = layout.usable_start_bytes
    usable_end = layout.effective_usable_end_bytes

    if usable_start < 0 or usable_start % sector:
        errors.append("usable start must be non-negative and sector-aligned")
    if usable_end > disk.size_bytes or usable_end % sector:
        errors.append("usable end must be within disk capacity and sector-aligned")
    if usable_end <= usable_start:
        errors.append("usable range is empty or inverted")
    if layout.max_partition_entries is not None and layout.max_partition_entries <= 0:
        errors.append("max_partition_entries must be positive")
    if (
        layout.max_partition_entries is not None
        and len(layout.partitions) > layout.max_partition_entries
    ):
        errors.append("partition count exceeds the table entry capacity")

    seen_numbers: set[int] = set()
    seen_ids: set[str] = set()
    ordered = sorted(layout.partitions, key=lambda part: (part.start_bytes, part.number))
    previous_end = usable_start

    for part in ordered:
        if part.number in seen_numbers:
            errors.append(f"duplicate partition number: {part.number}")
        seen_numbers.add(part.number)

        if (
            layout.max_partition_entries is not None
            and part.number > layout.max_partition_entries
        ):
            errors.append(f"partition {part.number}: number exceeds table entry capacity")
        if part.table_type is not layout.table_type:
            errors.append(
                f"partition {part.number}: partition-table type does not match layout"
            )

        try:
            part.validate_bounds(disk)
        except (TypeError, ValueError) as exc:
            errors.append(f"partition {part.number}: {exc}")
            continue

        if part.start_bytes < usable_start or part.end_bytes_exclusive > usable_end:
            errors.append(
                f"partition {part.number}: extent falls outside the usable table range"
            )
        if part.start_bytes < previous_end:
            errors.append(f"partition {part.number}: overlaps previous partition")
        previous_end = max(previous_end, part.end_bytes_exclusive)

        unique_id = part.unique_id.strip().casefold()
        if unique_id:
            if unique_id in seen_ids:
                errors.append(f"partition {part.number}: duplicate unique partition ID")
            seen_ids.add(unique_id)

    reserved = sorted(layout.metadata_extents, key=lambda extent: extent.start_bytes)
    previous_reserved_end = -1
    for index, extent in enumerate(reserved):
        if extent.start_bytes < 0 or extent.size_bytes <= 0:
            errors.append(
                f"metadata extent {index + 1}: must have a non-negative start and positive size"
            )
            continue
        if (
            extent.start_bytes < usable_start
            or extent.end_bytes_exclusive > usable_end
        ):
            errors.append(
                f"metadata extent {index + 1}: falls outside the usable table range"
            )
        if extent.end_bytes_exclusive > disk.size_bytes:
            errors.append(f"metadata extent {index + 1}: exceeds disk capacity")
        if extent.start_bytes % sector or extent.size_bytes % sector:
            errors.append(f"metadata extent {index + 1}: is not sector-aligned")
        if extent.start_bytes < previous_reserved_end:
            errors.append(f"metadata extent {index + 1}: overlaps another metadata extent")
        previous_reserved_end = max(previous_reserved_end, extent.end_bytes_exclusive)

        for part in layout.partitions:
            try:
                part_start = part.start_bytes
                part_end = part.end_bytes_exclusive
            except (TypeError, AttributeError):
                continue
            if _overlaps(
                extent.start_bytes, extent.end_bytes_exclusive, part_start, part_end
            ):
                errors.append(
                    f"metadata extent {index + 1}: overlaps partition {part.number}"
                )

    if layout.table_type.value == "mbr" and len(layout.partitions) > 128:
        errors.append("MBR partition entry/logical-chain safety limit reached")

    return errors


def calculate_free_extents(layout: PartitionLayout) -> list[FreeExtent]:
    """Return unallocated ranges inside usable bounds, excluding table metadata."""
    errors = validate_layout(layout)
    if errors:
        raise ValueError("invalid partition layout: " + "; ".join(errors))

    usable_start = layout.usable_start_bytes
    usable_end = layout.effective_usable_end_bytes
    occupied = [
        (part.start_bytes, part.end_bytes_exclusive) for part in layout.partitions
    ] + [
        (item.start_bytes, item.end_bytes_exclusive) for item in layout.metadata_extents
    ]

    clipped = []
    for start, end in occupied:
        start = max(start, usable_start)
        end = min(end, usable_end)
        if start < end:
            clipped.append((start, end))
    clipped.sort()

    result: list[FreeExtent] = []
    cursor = usable_start
    for start, end in clipped:
        if start > cursor:
            result.append(FreeExtent(cursor, start - cursor))
        cursor = max(cursor, end)

    if cursor < usable_end:
        result.append(FreeExtent(cursor, usable_end - cursor))
    return result
