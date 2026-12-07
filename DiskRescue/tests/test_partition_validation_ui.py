import os
import unittest
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from diskrescue.partition.status import format_partition_validation
from diskrescue.partition.ui import PartitionManagerPage


_APP = QApplication.instance() or QApplication([])


class PartitionValidationStatusTests(unittest.TestCase):
    def test_verified_layout_is_reported(self):
        result = format_partition_validation({"geometry_verified": True})
        self.assertIn("几何校验：已验证", result)

    def test_unverified_layout_exposes_parser_warnings(self):
        result = format_partition_validation({
            "geometry_verified": False,
            "partition_warnings": [
                "Primary GPT header CRC32 mismatch",
                "Backup GPT is missing",
            ],
        })
        self.assertIn("未验证", result)
        self.assertIn("Primary GPT header CRC32 mismatch", result)
        self.assertIn("Backup GPT is missing", result)

    def test_nested_metadata_is_used_when_top_level_state_is_absent(self):
        result = format_partition_validation({
            "partition_table_metadata": {
                "geometry_verified": False,
                "warnings": ["EBR chain loop detected at LBA 2048"],
            },
        })
        self.assertIn("未验证", result)
        self.assertIn("EBR chain loop detected", result)

    def test_warning_list_is_bounded_and_reports_remaining_count(self):
        result = format_partition_validation({
            "geometry_verified": False,
            "partition_warnings": [f"warning {number}" for number in range(8)],
        })
        self.assertIn("warning 0", result)
        self.assertIn("warning 4", result)
        self.assertNotIn("warning 5", result)
        self.assertIn("另有 3 项警告", result)

    def test_partition_workspace_displays_geometry_state_and_keeps_writes_disabled(self):
        page = PartitionManagerPage()
        try:
            device = SimpleNamespace(
                model="Test External SSD",
                name="PhysicalDrive4",
                capacity_bytes=8 * 1024 * 1024 * 1024,
                partition_style="MBR",
            )
            layout = {
                "disk_size": device.capacity_bytes,
                "partition_table_style": "MBR（结构异常）",
                "geometry_verified": False,
                "partition_warnings": ["EBR at LBA 2048 has an invalid signature"],
                "logical_sector_size": 512,
                "partitions": [
                    {
                        "PartitionNumber": 5,
                        "Offset": 2049 * 512,
                        "Size": 1024 * 1024,
                        "PartitionName": "Test logical volume",
                        "PartitionTypeName": "Linux 文件系统",
                        "MbrType": "0x83",
                        "IsLogical": True,
                    }
                ],
            }
            page.set_disk_data(0, device, layout)
            self.assertIn("未验证", page.operation_status.text())
            self.assertIn("EBR at LBA 2048", page.operation_status.text())
            self.assertIn("逻辑分区", page.partition_table.item(0, 7).text())
            self.assertIn("MBR 逻辑分区", page.details.item(7, 1).text())
            self.assertIn("仍处于禁用状态", page.operation_status.text())
            self.assertTrue(all(not button.isEnabled()
                                for button in page.operation_buttons.values()))
            self.assertEqual(page.partition_table.rowCount(), 1)

            metadata_status = format_partition_validation({
                "geometry_verified": False,
                "partition_table_metadata": {
                    "ebr_count": 2,
                    "logical_partition_count": 2,
                    "extended_partitions": [
                        {"start_lba": 1000, "end_lba_exclusive": 4000}
                    ],
                },
            })
            self.assertIn("EBR 记录：2", metadata_status)
            self.assertIn("逻辑分区：2", metadata_status)
            self.assertIn("LBA 1000–4000", metadata_status)
        finally:
            page.close()


if __name__ == "__main__":
    unittest.main()
