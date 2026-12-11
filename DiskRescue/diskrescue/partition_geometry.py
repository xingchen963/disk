"""Pixel geometry helpers for the disk partition map."""

from __future__ import annotations

from typing import Any


def _size_bytes(partition: dict[str, Any]) -> int:
    try:
        return max(0, int(partition.get("Size") or 0))
    except (TypeError, ValueError):
        return 0


def _apportion_pixels(total_pixels: int, weights: list[int]) -> list[int]:
    """Allocate integer pixels proportionally using the largest-remainder method."""
    if not weights:
        return []
    weight_sum = sum(max(0, weight) for weight in weights)
    if total_pixels <= 0 or weight_sum <= 0:
        return [0] * len(weights)

    exact = [total_pixels * max(0, weight) / weight_sum for weight in weights]
    result = [int(value) for value in exact]
    remainder = total_pixels - sum(result)
    order = sorted(
        range(len(weights)),
        key=lambda index: (exact[index] - result[index], weights[index], -index),
        reverse=True,
    )
    for index in order[:remainder]:
        result[index] += 1
    return result


def calculate_partition_segment_widths(
    partitions: list[dict[str, Any]],
    disk_total_bytes: int,
    bar_width_pixels: int,
    min_visible_pixels: int = 30,
) -> list[int]:
    """Return segment widths that preserve total allocation and reveal tiny partitions.

    The sum of segment widths equals the pixel width representing all allocated
    partition bytes. The remaining bar width is left untouched for unallocated
    space. Partitions smaller than the minimum visible width borrow pixels from
    larger partitions; this is intentionally a visual aid, not a capacity scale.
    Exact byte sizes remain shown in the partition table.
    """
    count = len(partitions)
    widths = [0] * count
    total = max(0, int(disk_total_bytes or 0))
    bar_width = max(0, int(bar_width_pixels or 0))
    minimum = max(1, int(min_visible_pixels or 1))

    if count == 0 or total == 0 or bar_width == 0:
        return widths

    sizes = [_size_bytes(partition) for partition in partitions]
    positive_indices = [index for index, size in enumerate(sizes) if size > 0]
    if not positive_indices:
        return widths

    allocated_bytes = min(sum(sizes), total)
    allocated_pixels = min(
        bar_width,
        int(bar_width * allocated_bytes / total + 0.5),
    )
    if allocated_pixels <= 0:
        return widths

    positive_sizes = [sizes[index] for index in positive_indices]
    base_widths = _apportion_pixels(allocated_pixels, positive_sizes)
    for index, width in zip(positive_indices, base_widths):
        widths[index] = width

    # If there are more non-empty partitions than available pixels, the screen
    # cannot show every one separately. Give a pixel to the largest partitions.
    if allocated_pixels < len(positive_indices):
        widths = [0] * count
        largest = sorted(positive_indices, key=lambda index: (sizes[index], -index), reverse=True)
        for index in largest[:allocated_pixels]:
            widths[index] = 1
        return widths

    # Keep every non-empty partition discernible, without changing the total
    # allocated width or the dark-gray unallocated remainder.
    effective_minimum = min(minimum, max(1, allocated_pixels // len(positive_indices)))
    small = [index for index in positive_indices if widths[index] < effective_minimum]
    deficit = sum(effective_minimum - widths[index] for index in small)
    if deficit <= 0:
        return widths

    donors = [index for index in positive_indices if widths[index] > effective_minimum]
    capacities = [widths[index] - effective_minimum for index in donors]
    capacity_sum = sum(capacities)
    if capacity_sum < deficit:
        # This should be prevented by effective_minimum, but remain conservative.
        return widths

    cuts = _apportion_pixels(deficit, capacities)
    for index, cut in zip(donors, cuts):
        widths[index] -= cut
    for index in small:
        widths[index] = effective_minimum

    return widths

def calculate_partition_segment_positions(
    partitions: list[dict[str, Any]],
    disk_total_bytes: int,
    bar_width_pixels: int,
) -> list[tuple[int, int]]:
    """Map each partition's absolute byte extent to pixel offset and width.

    Unlike proportional packing, this preserves real gaps between partitions.
    A zero-width result means the partition is smaller than one display pixel;
    it remains available in the partition list and details panel.
    """
    total = max(0, int(disk_total_bytes or 0))
    width = max(0, int(bar_width_pixels or 0))
    if total <= 0 or width <= 0:
        return [(0, 0) for _ in partitions]

    result = []
    for part in partitions:
        try:
            raw_start = int(part.get("Offset") or 0)
            size = max(0, int(part.get("Size") or 0))
        except (AttributeError, TypeError, ValueError):
            result.append((0, 0))
            continue
        # Clip the original half-open extent before converting to pixels.
        # Clipping the start first would incorrectly extend a partition whose
        # raw start is negative (for example [-100, 100) becoming [0, 200)).
        raw_end = raw_start + size
        start = max(0, min(raw_start, total))
        end = max(0, min(raw_end, total))
        left = int(width * start / total + 0.5)
        right = int(width * end / total + 0.5)
        result.append((left, max(0, right - left)))
    return result


def calculate_partition_display_segments(
    partitions: list[dict[str, Any]],
    disk_total_bytes: int,
    bar_width_pixels: int,
    minimum_widths: list[int] | None = None,
    minimum_donor_pixels: int = 64,
) -> dict[str, Any]:
    """Build a display-only disk map while retaining each extent's true bytes.

    The returned segments cover the full bar. Tiny partitions may receive a
    larger visual width by borrowing pixels from ordinary partitions first,
    then from large gaps. Their start/size fields are never modified. When
    partition extents overlap, the helper falls back to absolute linear
    positions instead of inventing a misleading packed layout.
    """
    total = max(0, int(disk_total_bytes or 0))
    width = max(0, int(bar_width_pixels or 0))
    if total <= 0 or width <= 0:
        return {"mode": "packed", "segments": []}

    normalized: list[tuple[int, int, int]] = []
    for index, partition in enumerate(partitions or []):
        try:
            raw_start = int(partition.get("Offset") or 0)
            raw_size = max(0, int(partition.get("Size") or 0))
        except (AttributeError, TypeError, ValueError):
            continue
        raw_end = raw_start + raw_size
        start = max(0, min(raw_start, total))
        end = max(0, min(raw_end, total))
        if end > start:
            normalized.append((start, end, index))

    normalized.sort(key=lambda item: (item[0], item[1], item[2]))

    # An overlapping map (for example, an unflattened container layout) must
    # remain linear. The click handler can then keep using absolute byte math.
    cursor = 0
    for start, end, _index in normalized:
        if start < cursor:
            positions = calculate_partition_segment_positions(
                partitions, total, width
            )
            segments = []
            for index, part in enumerate(partitions or []):
                try:
                    raw_start = int(part.get("Offset") or 0)
                    raw_size = max(0, int(part.get("Size") or 0))
                except (AttributeError, TypeError, ValueError):
                    continue
                position = positions[index]
                if raw_size <= 0 or position[1] <= 0:
                    continue
                segments.append({
                    "kind": "partition",
                    "index": index,
                    "left": position[0],
                    "width": position[1],
                    "start_bytes": raw_start,
                    "size_bytes": raw_size,
                })
            return {"mode": "linear", "segments": segments}
        cursor = end

    intervals: list[dict[str, Any]] = []
    cursor = 0
    for start, end, index in normalized:
        if start > cursor:
            intervals.append({
                "kind": "gap",
                "start_bytes": cursor,
                "size_bytes": start - cursor,
            })
        intervals.append({
            "kind": "partition",
            "index": index,
            "start_bytes": start,
            "size_bytes": end - start,
        })
        cursor = end
    if cursor < total:
        intervals.append({
            "kind": "gap",
            "start_bytes": cursor,
            "size_bytes": total - cursor,
        })
    if not intervals:
        intervals.append({
            "kind": "gap",
            "start_bytes": 0,
            "size_bytes": total,
        })

    pixel_widths = _apportion_pixels(
        width,
        [segment["size_bytes"] for segment in intervals],
    )
    requested_minimums = minimum_widths or []
    minimum_by_interval: dict[int, int] = {}
    deficits: dict[int, int] = {}
    for interval_index, segment in enumerate(intervals):
        if segment["kind"] != "partition":
            continue
        partition_index = int(segment["index"])
        requested = (
            requested_minimums[partition_index]
            if partition_index < len(requested_minimums)
            else 0
        )
        try:
            requested = max(0, int(requested or 0))
        except (TypeError, ValueError):
            requested = 0
        requested = min(requested, width)
        minimum_by_interval[interval_index] = requested
        if pixel_widths[interval_index] < requested:
            deficits[interval_index] = requested - pixel_widths[interval_index]

    pixels_to_transfer = sum(deficits.values())
    if pixels_to_transfer:
        donor_floor = max(0, int(minimum_donor_pixels or 0))
        partition_donors = []
        gap_donors = []
        capacities: dict[int, int] = {}
        for interval_index, segment in enumerate(intervals):
            if segment["kind"] == "partition":
                floor = max(
                    donor_floor,
                    minimum_by_interval.get(interval_index, 0),
                )
                capacity = max(0, pixel_widths[interval_index] - floor)
                if capacity:
                    partition_donors.append(interval_index)
                    capacities[interval_index] = capacity
            else:
                capacity = max(0, pixel_widths[interval_index] - donor_floor)
                if capacity:
                    gap_donors.append(interval_index)
                    capacities[interval_index] = capacity

        partition_capacity = sum(capacities.get(i, 0) for i in partition_donors)
        gap_capacity = sum(capacities.get(i, 0) for i in gap_donors)
        from_partitions = min(pixels_to_transfer, partition_capacity)
        from_gaps = min(pixels_to_transfer - from_partitions, gap_capacity)
        actual_transfer = from_partitions + from_gaps

        if actual_transfer:
            target_indexes = list(deficits)
            additions = _apportion_pixels(
                actual_transfer,
                [deficits[index] for index in target_indexes],
            )
            for index, amount in zip(target_indexes, additions):
                pixel_widths[index] += amount

            for donor_indexes, amount in (
                (partition_donors, from_partitions),
                (gap_donors, from_gaps),
            ):
                if amount <= 0 or not donor_indexes:
                    continue
                cuts = _apportion_pixels(
                    amount,
                    [capacities[index] for index in donor_indexes],
                )
                for index, cut in zip(donor_indexes, cuts):
                    pixel_widths[index] -= cut

    left = 0
    for segment, segment_width in zip(intervals, pixel_widths):
        segment["left"] = left
        segment["width"] = segment_width
        left += segment_width

    return {"mode": "packed", "segments": intervals}

def calculate_unallocated_segments(
    partitions: list[dict[str, Any]],
    disk_total_bytes: int,
    reserved_extents: list[Any] | None = None,
) -> list[tuple[int, int, int]]:
    """Return gaps after subtracting partitions and reserved metadata extents.

    Extents use half-open byte ranges [start, end). Reserved extents can be
    dictionaries with start_bytes/size_bytes, FreeExtent-like objects, or
    (start_bytes, size_bytes) pairs. Overlapping occupied/reserved ranges are
    merged before gaps are calculated.
    """
    total = max(0, int(disk_total_bytes or 0))
    if total <= 0:
        return []

    occupied: list[tuple[int, int]] = []

    def add_extent(start_value: Any, size_value: Any) -> None:
        try:
            start = int(start_value)
            size = int(size_value)
        except (TypeError, ValueError):
            return
        if size <= 0:
            return
        raw_end = start + size
        start = max(0, min(start, total))
        end = max(0, min(raw_end, total))
        if end > start:
            occupied.append((start, end))

    for partition in partitions or []:
        if not isinstance(partition, dict):
            continue
        add_extent(partition.get("Offset"), partition.get("Size"))

    for extent in reserved_extents or []:
        if isinstance(extent, dict):
            start = extent.get("start_bytes", extent.get("Offset"))
            size = extent.get("size_bytes", extent.get("Size"))
        elif isinstance(extent, (tuple, list)) and len(extent) >= 2:
            start, size = extent[0], extent[1]
        else:
            start = getattr(extent, "start_bytes", None)
            size = getattr(extent, "size_bytes", None)
        add_extent(start, size)

    occupied.sort()
    merged: list[tuple[int, int]] = []
    for start, end in occupied:
        if not merged or start > merged[-1][1]:
            merged.append((start, end))
        else:
            previous_start, previous_end = merged[-1]
            merged[-1] = (previous_start, max(previous_end, end))

    gaps: list[tuple[int, int, int]] = []
    cursor = 0
    for start, end in merged:
        if start > cursor:
            gaps.append((cursor, start, start - cursor))
        cursor = max(cursor, end)
    if cursor < total:
        gaps.append((cursor, total, total - cursor))
    return gaps


def pixel_to_disk_offset(
    x: int,
    bar_left: int,
    bar_width: int,
    disk_total_bytes: int,
) -> int | None:
    """Map a horizontal pixel coordinate to a byte offset in the disk."""
    width = max(0, int(bar_width or 0))
    total = max(0, int(disk_total_bytes or 0))
    if width <= 0 or total <= 0:
        return None
    relative = int(x) - int(bar_left)
    if relative < 0 or relative >= width:
        return None
    return min(total - 1, (relative * total) // width)


def identify_disk_extent(
    partitions: list[dict[str, Any]],
    free_extents: list[Any],
    offset_bytes: int,
    partition_indices: list[int] | None = None,
) -> dict[str, Any]:
    """Identify the unique partition or verified free extent containing a byte."""
    try:
        offset = int(offset_bytes)
    except (TypeError, ValueError):
        return {"kind": "unknown"}

    partition_matches = []
    source_indices = partition_indices or list(range(len(partitions or [])))
    for display_index, partition in enumerate(partitions or []):
        if not isinstance(partition, dict):
            continue
        try:
            start = int(partition.get("Offset") or 0)
            size = int(partition.get("Size") or 0)
        except (TypeError, ValueError):
            continue
        if size > 0 and start <= offset < start + size:
            source_index = (
                int(source_indices[display_index])
                if display_index < len(source_indices)
                else display_index
            )
            partition_matches.append({
                "kind": "partition",
                "index": source_index,
                "start_bytes": start,
                "size_bytes": size,
                "offset_bytes": offset,
            })

    if len(partition_matches) == 1:
        return partition_matches[0]
    if len(partition_matches) > 1:
        return {"kind": "ambiguous", "offset_bytes": offset}

    free_matches = []
    for index, extent in enumerate(free_extents or []):
        if isinstance(extent, dict):
            start_value = extent.get("start_bytes", extent.get("Offset"))
            size_value = extent.get("size_bytes", extent.get("Size"))
        elif isinstance(extent, (tuple, list)) and len(extent) >= 3:
            start_value, size_value = extent[0], extent[2]
        elif isinstance(extent, (tuple, list)) and len(extent) >= 2:
            start_value, size_value = extent[0], extent[1]
        else:
            start_value = getattr(extent, "start_bytes", None)
            size_value = getattr(extent, "size_bytes", None)
        try:
            start = int(start_value)
            size = int(size_value)
        except (TypeError, ValueError):
            continue
        if size > 0 and start <= offset < start + size:
            free_matches.append({
                "kind": "free_extent",
                "index": index,
                "start_bytes": start,
                "size_bytes": size,
                "offset_bytes": offset,
            })

    if len(free_matches) == 1:
        return free_matches[0]
    if len(free_matches) > 1:
        return {"kind": "ambiguous", "offset_bytes": offset}
    return {"kind": "unknown", "offset_bytes": offset}

