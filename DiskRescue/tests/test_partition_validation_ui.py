import os
import unittest
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint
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

    def test_bsd_disklabel_checksum_and_geometry_metadata_are_displayed(self):
        result = format_partition_validation({
            "geometry_verified": True,
            "partition_table_metadata": {
                "geometry_verified": True,
                "checksum_valid": True,
                "version": 1,
                "partition_count": 8,
                "label_offset_bytes": 512,
                "label_sector_size": 512,
                "disk_name": "test-disk",
            },
        })
        self.assertIn("BSD Disklabel XOR 校验：通过", result)
        self.assertIn("BSD Disklabel 版本：1", result)
        self.assertIn("BSD Disklabel 分区项：8", result)
        self.assertIn("BSD Disklabel 标签偏移：512 字节", result)
        self.assertIn("BSD Disklabel 标签扇区：512 字节", result)
        self.assertIn("BSD Disklabel 类型名：test-disk", result)

    def test_solaris_vtoc_checksum_and_geometry_metadata_are_displayed(self):
        result = format_partition_validation({
            "geometry_verified": True,
            "partition_table_metadata": {
                "geometry_verified": True,
                "variant": "VTOC16",
                "checksum_valid": True,
                "version": 1,
                "partition_count": 16,
                "label_offset_bytes": 512,
                "sector_size_bytes": 512,
                "volume_name": "ROOTDISK",
                "partition_addressing": "absolute sector offsets",
            },
        })
        self.assertIn("Solaris VTOC16 XOR 校验：通过", result)
        self.assertIn("Solaris VTOC16 版本：1", result)
        self.assertIn("Solaris VTOC16 分区项：16", result)
        self.assertIn("Solaris VTOC16 标签偏移：512 字节", result)
        self.assertIn("Solaris VTOC16 扇区大小：512 字节", result)
        self.assertIn("Solaris VTOC16 卷名：ROOTDISK", result)
        self.assertIn("absolute sector offsets", result)

    def test_nested_bsd_and_solaris_partition_tables_are_reported(self):
        result = format_partition_validation({
            "geometry_verified": True,
            "partition_table_metadata": {
                "geometry_verified": True,
                "nested_partition_count": 3,
                "nested_partition_tables": [
                    {
                        "parent_partition_number": 1,
                        "style": "BSD Disklabel",
                        "geometry_verified": True,
                        "partition_count": 2,
                        "metadata": {"checksum_valid": True},
                        "warnings": [],
                    },
                    {
                        "parent_partition_number": 2,
                        "style": "Solaris VTOC16",
                        "geometry_verified": False,
                        "partition_count": 1,
                        "metadata": {"checksum_valid": False},
                        "warnings": ["Solaris VTOC16 XOR checksum is invalid"],
                    },
                ],
                "warnings": [],
            },
        })
        self.assertIn("内嵌分区表：2 个", result)
        self.assertIn("内嵌子分区：3 个", result)
        self.assertIn("MBR 分区 1 内嵌表：BSD Disklabel（已验证", result)
        self.assertIn("MBR 分区 2 内嵌表：Solaris VTOC16（未验证", result)
        self.assertIn("内嵌 XOR 校验：通过", result)
        self.assertIn("Solaris VTOC16 XOR checksum is invalid", result)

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


    def test_verified_unallocated_extents_are_listed_and_selectable(self):
        page = PartitionManagerPage()
        try:
            device = SimpleNamespace(
                windows_disk_number=2,
                model="Test GPT disk",
                name="PhysicalDrive2",
                capacity_bytes=20 * 1024 * 1024,
                logical_sector_size=512,
                physical_sector_size=4096,
                partition_style="GPT",
                windows_serial="TEST-SERIAL",
                bus_type="USB",
            )
            layout = {
                "disk_size": device.capacity_bytes,
                "logical_sector_size": 512,
                "physical_sector_size": 4096,
                "partition_table_style": "GPT",
                "partition_table_source": "raw",
                "geometry_verified": True,
                "usable_start_bytes": 1024 * 1024,
                "usable_end_bytes": 19 * 1024 * 1024,
                "metadata_extents": [
                    {"start_bytes": 0, "size_bytes": 1024 * 1024},
                    {"start_bytes": 19 * 1024 * 1024, "size_bytes": 1024 * 1024},
                ],
                "partition_table_metadata": {
                    "geometry_verified": True,
                    "entry_count": 128,
                    "warnings": [],
                },
                "partitions": [{
                    "PartitionNumber": 1,
                    "Offset": 1024 * 1024,
                    "Size": 4 * 1024 * 1024,
                    "PartitionTypeGuid": "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7",
                    "PartitionTypeName": "Microsoft Basic Data",
                    "PartitionName": "Data",
                    "DetectedFileSystem": "NTFS",
                }],
            }
            page.set_disk_data(0, device, layout)

            self.assertEqual(page.partition_table.rowCount(), 2)
            self.assertEqual(page.partition_table.item(1, 2).text(), "未分配空间 1")
            self.assertEqual(page.partition_table.item(1, 4).text(), "未分配")
            page.partition_table.selectRow(1)
            self.assertEqual(page.details.item(0, 1).text(), "未分配空间")
            self.assertIn("起始 LBA", page.details.item(5, 0).text())
            self.assertIn("可用容量", page.details.item(7, 0).text())
            self.assertIn("未分配空间 1", page.detail_hint.text())

            page.partition_map.resize(1000, 60)
            target = page.partition_map._segment_at_position(QPoint(500, 30))
            self.assertEqual(target["kind"], "free_extent")
            self.assertEqual(target["start_bytes"], 5 * 1024 * 1024)

            page._on_partition_map_segment_selected(target)
            self.assertEqual(page.partition_table.currentRow(), 1)
            self.assertEqual(page.details.item(0, 1).text(), "未分配空间")

            requested_starts = []
            page._plan_create_partition = lambda selected_start_bytes=None: requested_starts.append(
                selected_start_bytes
            )
            page._on_partition_map_create_partition(target)
            self.assertEqual(requested_starts, [5 * 1024 * 1024])
        finally:
            page.close()

    def test_loading_and_empty_layout_clear_previous_partition_hint(self):
        page = PartitionManagerPage()
        try:
            device = SimpleNamespace(
                model="Test USB disk",
                name="PhysicalDrive2",
                capacity_bytes=32 * 1024 * 1024 * 1024,
                partition_style="GPT",
                windows_disk_number=2,
            )
            good_layout = {
                "disk_size": device.capacity_bytes,
                "partition_table_style": "GPT",
                "geometry_verified": True,
                "logical_sector_size": 512,
                "partitions": [
                    {
                        "PartitionNumber": 1,
                        "Offset": 2048 * 512,
                        "Size": 1024 * 1024,
                        "PartitionName": "EFI",
                    }
                ],
            }
            page.set_disk_data(0, device, good_layout)
            self.assertIn("分区 1", page.detail_hint.text())

            page.set_loading(1, device)
            self.assertEqual(page.detail_hint.text(), "正在读取分区信息……")
            self.assertEqual(page.partition_table.rowCount(), 0)
            self.assertEqual(page.details.rowCount(), 0)
            self.assertEqual(page._layout, {})

            failed_layout = {
                "disk_size": 0,
                "partition_table_style": "RAW",
                "geometry_verified": False,
                "partition_warnings": ["raw disk read failed"],
                "partitions": [],
            }
            page.set_disk_data(1, device, failed_layout)
            self.assertEqual(
                page.detail_hint.text(),
                "当前没有可显示的分区详情",
            )
            self.assertEqual(page.partition_table.rowCount(), 0)
            self.assertEqual(page.details.rowCount(), 0)
            self.assertIn("raw disk read failed", page.operation_status.text())

            page.set_inventory([device], selected_index=99)
            self.assertEqual(
                page.detail_hint.text(),
                "选择上方分区查看详细信息",
            )
            self.assertEqual(page._layout, {})
        finally:
            page.close()

    def test_partition_workspace_displays_disk_serial_and_sector_sizes(self):
        page = PartitionManagerPage()
        try:
            device = SimpleNamespace(
                model="ST3000DM 001-1ER166",
                name="PhysicalDrive2",
                serial="Z503RJ3B",
                windows_serial="BB3931010220",
                smart_serial="Z503RJ3B",
                capacity_bytes=3_000_592_982_016,
                windows_disk_number=2,
                partition_style="GPT",
                bus_type="USB",
                logical_sector_size=512,
                physical_sector_size=4096,
            )
            page.set_loading(0, device)
            loading_identity = page.device_identity.text()
            self.assertIn("HD2", loading_identity)
            self.assertIn("Windows 报告序列号：BB3931010220", loading_identity)
            self.assertIn("SMART 硬盘序列号：Z503RJ3B", loading_identity)
            self.assertIn("512 字节", loading_identity)
            self.assertIn("4,096 字节", loading_identity)
            self.assertIn("USB", loading_identity)

            page.set_disk_data(0, device, {
                "disk_size": device.capacity_bytes,
                "partition_table_style": "GPT",
                "logical_sector_size": 512,
                "geometry_verified": True,
                "partitions": [],
            })
            final_identity = page.device_identity.text()
            self.assertIn("Windows 报告序列号：BB3931010220", final_identity)
            self.assertIn("SMART 硬盘序列号：Z503RJ3B", final_identity)
            self.assertIn("4,096 字节", final_identity)

            menu_labels = [label for label, _description, _reason in page.menu_operations]
            self.assertIn("修改卷标/卷序列号", menu_labels)
            page.clear_disk()
            self.assertIn("Windows 报告序列号：未提供", page.device_identity.text())
        finally:
            page.close()


if __name__ == "__main__":
    unittest.main()
