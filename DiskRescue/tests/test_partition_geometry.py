import unittest

from diskrescue.partition_geometry import (
    calculate_partition_display_segments,
    calculate_partition_segment_positions,
    calculate_partition_segment_widths,
    calculate_unallocated_segments,
    identify_disk_extent,
    pixel_to_disk_offset,
)


class PartitionDisplayGeometryTests(unittest.TestCase):
    def test_small_system_partition_is_widened_without_shrinking_the_free_gap(self):
        partitions = [
            {"Offset": 0, "Size": 1},
            {"Offset": 1, "Size": 599},
        ]
        layout = calculate_partition_display_segments(
            partitions,
            1000,
            1000,
            minimum_widths=[80, 0],
            minimum_donor_pixels=64,
        )
        segments = layout["segments"]
        efi = next(item for item in segments if item.get("index") == 0)
        gap = next(
            item for item in segments
            if item["kind"] == "gap" and item["start_bytes"] == 600
        )
        self.assertEqual(layout["mode"], "packed")
        self.assertGreaterEqual(efi["width"], 80)
        self.assertEqual((efi["start_bytes"], efi["size_bytes"]), (0, 1))
        self.assertEqual(gap["width"], 400)
        self.assertEqual(sum(item["width"] for item in segments), 1000)

    def test_multiple_small_system_partitions_keep_separate_display_blocks(self):
        partitions = [
            {"Offset": 0, "Size": 1},
            {"Offset": 1, "Size": 1},
            {"Offset": 2, "Size": 998},
        ]
        layout = calculate_partition_display_segments(
            partitions, 1000, 1000, minimum_widths=[72, 72, 0]
        )
        widths = {
            item["index"]: item["width"]
            for item in layout["segments"]
            if item["kind"] == "partition"
        }
        self.assertGreaterEqual(widths[0], 72)
        self.assertGreaterEqual(widths[1], 72)
        self.assertEqual(sum(item["width"] for item in layout["segments"]), 1000)

    def test_overlapping_partition_extents_fall_back_to_linear_geometry(self):
        partitions = [
            {"Offset": 100, "Size": 300},
            {"Offset": 200, "Size": 300},
        ]
        layout = calculate_partition_display_segments(
            partitions, 1000, 1000, minimum_widths=[80, 80]
        )
        self.assertEqual(layout["mode"], "linear")
        self.assertEqual(
            [(item["left"], item["width"]) for item in layout["segments"]],
            [(100, 300), (200, 300)],
        )


class PartitionSegmentWidthTests(unittest.TestCase):
    def test_tiny_partition_gets_minimum_visible_width(self):
        parts = [
            {"Size": 200},
            {"Size": 999_800},
        ]
        widths = calculate_partition_segment_widths(parts, 1_000_000, 1000)
        self.assertEqual(widths, [30, 970])
        self.assertEqual(sum(widths), 1000)

    def test_multiple_tiny_partitions_remain_separable(self):
        parts = [
            {"Size": 100},
            {"Size": 200},
            {"Size": 300},
            {"Size": 999_400},
        ]
        widths = calculate_partition_segment_widths(parts, 1_000_000, 1200)
        self.assertEqual(widths, [30, 30, 30, 1110])
        self.assertEqual(sum(widths), 1200)

    def test_unallocated_space_is_not_consumed_by_minimum_width(self):
        parts = [
            {"Size": 300_000},
            {"Size": 500_000},
        ]
        widths = calculate_partition_segment_widths(parts, 1_000_000, 1000)
        self.assertEqual(widths, [300, 500])
        self.assertEqual(sum(widths), 800)
        self.assertEqual(1000 - sum(widths), 200)

    def test_zero_sized_partitions_receive_no_pixels(self):
        parts = [
            {"Size": 0},
            {"Size": 100},
            {"Size": 0},
            {"Size": 900},
        ]
        widths = calculate_partition_segment_widths(parts, 1000, 100)
        self.assertEqual(widths, [0, 30, 0, 70])

    def test_more_tiny_partitions_than_pixels_favors_largest_without_overflow(self):
        parts = [{"Size": size} for size in range(1, 11)]
        widths = calculate_partition_segment_widths(parts, 55, 3, min_visible_pixels=30)
        self.assertEqual(sum(widths), 3)
        self.assertEqual(sorted(widths, reverse=True), [1, 1, 1, 0, 0, 0, 0, 0, 0, 0])

    def test_partition_positions_preserve_real_unallocated_gaps(self):
        parts = [
            {"Offset": 100, "Size": 200},
            {"Offset": 600, "Size": 200},
        ]
        positions = calculate_partition_segment_positions(parts, 1000, 1000)
        self.assertEqual(positions, [(100, 200), (600, 200)])

    def test_partition_positions_clip_extents_to_disk_bounds(self):
        parts = [
            {"Offset": -100, "Size": 200},
            {"Offset": 900, "Size": 300},
        ]
        positions = calculate_partition_segment_positions(parts, 1000, 100)
        self.assertEqual(positions, [(0, 10), (90, 10)])

    def test_subpixel_partition_remains_zero_width_without_shifting_later_extents(self):
        parts = [
            {"Offset": 0, "Size": 1},
            {"Offset": 500, "Size": 100},
        ]
        positions = calculate_partition_segment_positions(parts, 1000, 100)
        self.assertEqual(positions, [(0, 0), (50, 10)])


    def test_unallocated_extents_exclude_reserved_gpt_metadata(self):
        parts = [
            {"Offset": 1_048_576, "Size": 4_194_304},
            {"Offset": 10_485_760, "Size": 2_097_152},
        ]
        reserved = [
            {"start_bytes": 0, "size_bytes": 1_048_576},
            {"start_bytes": 19_922_944, "size_bytes": 1_048_576},
        ]
        self.assertEqual(
            calculate_unallocated_segments(parts, 20_971_520, reserved),
            [
                (5_242_880, 10_485_760, 5_242_880),
                (12_582_912, 19_922_944, 7_340_032),
            ],
        )

    def test_unallocated_extents_merge_overlapping_reserved_and_partition_ranges(self):
        parts = [
            {"Offset": 100, "Size": 200},
            {"Offset": 250, "Size": 200},
        ]
        reserved = [(0, 100), (400, 100)]
        self.assertEqual(
            calculate_unallocated_segments(parts, 1000, reserved),
            [(500, 1000, 500)],
        )

    def test_pixel_to_disk_offset_uses_half_open_bar_bounds(self):
        self.assertEqual(pixel_to_disk_offset(10, 10, 100, 1000), 0)
        self.assertEqual(pixel_to_disk_offset(109, 10, 100, 1000), 990)
        self.assertIsNone(pixel_to_disk_offset(110, 10, 100, 1000))
        self.assertIsNone(pixel_to_disk_offset(9, 10, 100, 1000))

    def test_hit_testing_identifies_partition_and_explicit_free_extent(self):
        parts = [
            {"Offset": 100, "Size": 200},
            {"Offset": 600, "Size": 200},
        ]
        free = [(300, 600, 300)]
        self.assertEqual(
            identify_disk_extent(parts, free, 150),
            {
                "kind": "partition", "index": 0,
                "start_bytes": 100, "size_bytes": 200, "offset_bytes": 150,
            },
        )
        self.assertEqual(
            identify_disk_extent(parts, free, 450),
            {
                "kind": "free_extent", "index": 0,
                "start_bytes": 300, "size_bytes": 300, "offset_bytes": 450,
            },
        )

    def test_hit_testing_returns_unknown_for_unverified_or_reserved_gaps(self):
        parts = [{"Offset": 100, "Size": 200}]
        self.assertEqual(
            identify_disk_extent(parts, [], 500),
            {"kind": "unknown", "offset_bytes": 500},
        )

    def test_hit_testing_rejects_overlapping_partition_candidates(self):
        parts = [
            {"Offset": 100, "Size": 300},
            {"Offset": 200, "Size": 300},
        ]
        self.assertEqual(
            identify_disk_extent(parts, [], 250),
            {"kind": "ambiguous", "offset_bytes": 250},
        )

    def test_empty_or_invalid_input_is_safe(self):
        self.assertEqual(calculate_partition_segment_widths([], 1000, 100), [])
        self.assertEqual(calculate_partition_segment_widths([{"Size": 100}], 0, 100), [0])
        self.assertEqual(calculate_partition_segment_widths([{"Size": 100}], 100, 0), [0])
        self.assertEqual(
            calculate_partition_segment_widths([{"Size": "bad"}], 100, 100),
            [0],
        )


if __name__ == "__main__":
    unittest.main()
