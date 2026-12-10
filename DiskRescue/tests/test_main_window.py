import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPalette
from PySide6.QtWidgets import QApplication, QLabel, QTreeWidgetItem

from diskrescue.workbench import MainWindow, USER_ROLE
from diskrescue.main_window import PartitionMap, partition_capacity_text

_APP = QApplication.instance() or QApplication([])


class MainWindowConstructionTests(unittest.TestCase):
    def make_window(self):
        window = MainWindow()
        window.devices = [
            SimpleNamespace(
                model="Disk A", name="PhysicalDrive0", capacity_bytes=1000,
                windows_disk_number=0, protocol="NVMe", bus_type="NVMe",
                smart_supported=False, smart_error="", cached_payload=None
            ),
            SimpleNamespace(
                model="Disk B", name="PhysicalDrive1", capacity_bytes=2000,
                windows_disk_number=1, protocol="NVMe", bus_type="NVMe",
                smart_supported=False, smart_error="", cached_payload=None
            ),
        ]
        window.device_list.blockSignals(True)
        window.device_list.clear()
        window.device_items.clear()
        for index, device in enumerate(window.devices):
            item = QTreeWidgetItem([device.model])
            item.setData(0, USER_ROLE, ("disk", index))
            window.device_list.addTopLevelItem(item)
            window.device_items[index] = item
        window.device_list.blockSignals(False)
        return window

    def test_partition_toolbar_button_opens_dedicated_workspace(self):
        window = MainWindow()
        try:
            action_labels = [action.text() for action in window.toolbar.actions()]
            self.assertIn("扫描磁盘", action_labels)
            self.assertIn("分区", action_labels)
            self.assertFalse(hasattr(window, "banner"))
            self.assertIs(window.workspace_stack.currentWidget(), window.workbench_page)

            window.partition_action.trigger()
            self.assertIs(
                window.workspace_stack.currentWidget(),
                window.partition_manager_page,
            )
            window.partition_manager_page.back_button.click()
            self.assertIs(window.workspace_stack.currentWidget(), window.workbench_page)
        finally:
            window.close()

    def test_partition_manager_lists_requested_operations_as_disabled_until_backends_exist(self):
        window = MainWindow()
        try:
            page = window.partition_manager_page
            buttons = page.operation_buttons
            layout_expected = [
                "保存分区", "快速分区", "建新分区", "删除分区",
                "合并分区", "分拆分区", "扩容分区",
            ]
            self.assertEqual(
                [label for label, _description in page.layout_operations],
                layout_expected,
            )
            visible_expected = set(layout_expected) | {"格式化分区"}
            self.assertEqual(set(buttons), visible_expected)
            self.assertTrue(all(not button.isEnabled() for button in buttons.values()))
            self.assertIn("原有文件数据将被破坏", buttons["格式化分区"].toolTip())
            self.assertIn("格式化后端尚未接入", buttons["格式化分区"].toolTip())

            visible_labels = [label.text() for label in page.findChildren(QLabel)]
            self.assertNotIn("分区布局", visible_labels)
            self.assertFalse(hasattr(page, "secondary_operations_button"))

            other_expected = [
                "格式化分区", "复制分区", "备份分区",
                "隐藏/取消隐藏分区", "修改分区参数",
                "修改卷标/卷序列号", "备份分区表", "修复分区表",
            ]
            menu_expected = layout_expected + other_expected
            self.assertEqual(
                [action.text() for action in window.partition_menu.actions()],
                menu_expected,
            )
            self.assertEqual(window.partition_menu.title(), "分区(&P)")
            self.assertEqual(set(window.partition_menu_actions), set(menu_expected))
            self.assertTrue(
                all(not action.isEnabled()
                    for action in window.partition_menu_actions.values())
            )
            self.assertIn("格式化分区", window.partition_menu_actions)
            self.assertFalse(window.partition_menu_actions["格式化分区"].isEnabled())
            self.assertIn(
                "不会修改物理硬盘或 USB 设备序列号",
                window.partition_menu_actions["修改卷标/卷序列号"].toolTip(),
            )
            menu_titles = [action.text() for action in window.menuBar().actions()]
            self.assertIn("分区(&P)", menu_titles)
            self.assertLess(menu_titles.index("分区(&P)"), menu_titles.index("帮助(&H)"))
        finally:
            window.close()

    def test_partition_workbench_constructs(self):
        window = MainWindow()
        try:
            self.assertEqual(window.detail_tabs.count(), 4)
            self.assertEqual(
                [window.detail_tabs.tabText(i) for i in range(window.detail_tabs.count())],
                ["分区参数", "浏览文件", "扇区预览（只读）", "健康信息"],
            )
            self.assertEqual(window.partition_table.columnCount(), 7)
            self.assertEqual(window.details.columnCount(), 2)
            self.assertEqual(window.device_list.columnCount(), 1)
            self.assertEqual(window.smart_attributes_table.columnCount(), 5)
            self.assertEqual(window.smart_detail_tabs.count(), 2)
        finally:
            window.close()

    def test_health_workspace_displays_windows_and_smart_serials_separately(self):
        window = MainWindow()
        try:
            device = SimpleNamespace(
                model="ST3000DM 001-1ER166",
                name=r"\\.\PhysicalDrive2",
                serial="Z503RJ3B",
                windows_serial="BB3931010220",
                smart_serial="Z503RJ3B",
                capacity_bytes=3_000_592_982_016,
                windows_disk_number=2,
                partition_style="GPT",
                operational_status="Online",
                protocol="ATA",
                bus_type="USB",
            )
            payload = {
                "model_name": "ST3000DM 001-1ER166",
                "serial_number": "Z503RJ3B",
                "firmware_version": "CC26",
                "smart_status": {"passed": True},
                "ata_smart_attributes": {"table": []},
            }

            window._populate_smart(payload, "", device)

            self.assertEqual(
                window.smart_windows_serial.text(),
                "Windows 报告序列号：BB3931010220",
            )
            self.assertEqual(
                window.smart_serial.text(),
                "SMART 硬盘序列号：Z503RJ3B",
            )

            window._show_disk_properties(
                device,
                payload,
                {"disk_number": 2, "disk_size": device.capacity_bytes,
                 "logical_sector_size": 512, "physical_sector_size": 4096},
            )
            property_rows = {
                window.details.item(row, 0).text(): window.details.item(row, 1).text()
                for row in range(window.details.rowCount())
            }
            self.assertEqual(property_rows["Windows 报告序列号"], "BB3931010220")
            self.assertEqual(property_rows["SMART 硬盘序列号"], "Z503RJ3B")

            window._clear_workbench()
            self.assertEqual(
                window.smart_windows_serial.text(),
                "Windows 报告序列号：设备未提供",
            )
            self.assertEqual(
                window.smart_serial.text(),
                "SMART 硬盘序列号：设备未提供",
            )
        finally:
            window.close()

    def test_partition_and_property_panels_are_vertically_resizable(self):
        window = MainWindow()
        try:
            splitter = window.partition_vertical_splitter
            self.assertEqual(splitter.orientation(), Qt.Orientation.Vertical)
            self.assertEqual(splitter.count(), 2)
            self.assertGreaterEqual(splitter.handleWidth(), 8)
        finally:
            window.close()

    def test_compact_partition_map_is_populated_without_explanation_labels(self):
        window = MainWindow()
        try:
            device = SimpleNamespace(capacity_bytes=1_000_000)
            layout = {
                "disk_size": 1_000_000,
                "partitions": [
                    {"Size": 600_000, "SizeUsed": 200_000, "SizeRemaining": 400_000},
                    {"Size": 300_000, "SizeUsed": None, "SizeRemaining": None},
                ],
            }
            window._populate_disk_map(layout, device)
            self.assertEqual(window.partition_map.total, 1_000_000)
            self.assertEqual(len(window.partition_map.parts), 2)
            self.assertEqual(window.partition_map.minimumHeight(), 60)
            self.assertEqual(window.partition_map.maximumHeight(), 60)
            self.assertFalse(hasattr(window, "partition_capacity_summary"))
            self.assertFalse(hasattr(window, "partition_legend"))
        finally:
            window.close()

    def test_drive_letter_is_centered_inside_largest_color_block(self):
        bounds = PartitionMap.label_segment_bounds

        # Occupied area is slightly larger: center the label in orange.
        self.assertEqual(bounds(100, 700, 360), (100, 360))

        # Free area is larger: center the label in ivory.
        self.assertEqual(bounds(100, 700, 280), (380, 420))

        # Unknown usage has one continuous light-gray block.
        self.assertEqual(bounds(100, 70, None), (100, 70))

    def test_drive_letter_and_capacity_share_bold_font(self):
        base_font = QFont()
        base_font.setFamily("Arial")
        label_font = PartitionMap.partition_label_font(base_font)

        self.assertEqual(label_font.family(), base_font.family())
        self.assertEqual(label_font.pointSize(), 12)
        self.assertTrue(label_font.bold())

    def test_partition_map_reports_unallocated_segments_by_absolute_offsets(self):
        self.assertEqual(
            PartitionMap.unallocated_segments(
                [
                    {"Offset": 100, "Size": 200},
                    {"Offset": 600, "Size": 200},
                ],
                1000,
            ),
            [(0, 100, 100), (300, 600, 300), (800, 1000, 200)],
        )

    def test_partition_map_unallocated_segments_merge_overlaps_safely(self):
        self.assertEqual(
            PartitionMap.unallocated_segments(
                [
                    {"Offset": 100, "Size": 400},
                    {"Offset": 300, "Size": 400},
                ],
                1000,
            ),
            [(0, 100, 100), (700, 1000, 300)],
        )


    def test_partition_map_hit_testing_selects_partitions_and_verified_free_extents(self):
        partition_map = PartitionMap()
        try:
            partition_map.resize(1000, 60)
            partition_map.set_data(
                [
                    {"Offset": 100, "Size": 200},
                    {"Offset": 600, "Size": 200},
                ],
                1000,
                free_extents=[(300, 300, 300)],
                geometry_verified=True,
                partition_indices=[7, 8],
            )

            partition_target = partition_map._segment_at_position(QPoint(200, 30))
            self.assertEqual(partition_target["kind"], "partition")
            self.assertEqual(partition_target["index"], 7)

            free_target = partition_map._segment_at_position(QPoint(500, 30))
            self.assertEqual(free_target["kind"], "free_extent")
            self.assertEqual(free_target["start_bytes"], 300)
            self.assertEqual(free_target["size_bytes"], 300)
        finally:
            partition_map.close()

    def test_unverified_gray_gap_is_not_selectable_as_free_space(self):
        partition_map = PartitionMap()
        try:
            partition_map.resize(1000, 60)
            partition_map.set_data(
                [{"Offset": 100, "Size": 200}],
                1000,
                free_extents=[(300, 900, 600)],
                geometry_verified=False,
            )
            target = partition_map._segment_at_position(QPoint(600, 30))
            self.assertEqual(target["kind"], "unknown")
        finally:
            partition_map.close()

    def test_map_context_menu_requests_creation_for_the_clicked_extent_only(self):
        partition_map = PartitionMap()
        requested = []
        try:
            target = {
                "kind": "free_extent",
                "index": 1,
                "start_bytes": 4096,
                "size_bytes": 8 * 1024 * 1024,
                "offset_bytes": 8192,
            }
            partition_map.new_partition_requested.connect(requested.append)
            with patch.object(
                partition_map,
                "_exec_context_menu",
                side_effect=lambda menu, *args: menu.actions()[0].trigger(),
            ):
                partition_map._show_segment_context_menu(target, QPoint(10, 10))
            self.assertEqual(len(requested), 1)
            self.assertEqual(requested[0]["start_bytes"], 4096)
            self.assertEqual(requested[0]["size_bytes"], 8 * 1024 * 1024)
        finally:
            partition_map.close()


    def test_partition_context_menu_lists_but_disables_unimplemented_writes(self):
        partition_map = PartitionMap()
        captured = []
        target = {
            "kind": "partition",
            "index": 0,
            "start_bytes": 1024 * 1024,
            "size_bytes": 4 * 1024 * 1024,
        }
        try:
            with patch.object(
                partition_map,
                "_exec_context_menu",
                side_effect=lambda menu, *args: captured.extend(
                    (action.text(), action.isEnabled(), action.toolTip())
                    for action in menu.actions()
                ),
            ):
                partition_map._show_segment_context_menu(target, QPoint(10, 10))

            states = {label: (enabled, tip) for label, enabled, tip in captured if label}
            self.assertTrue(states["查看分区属性"][0])
            for label in ("删除分区", "格式化分区", "扩容 / 调整分区大小", "复制分区"):
                self.assertFalse(states[label][0])
                self.assertIn("暂不可用", states[label][1])
        finally:
            partition_map.close()

    def test_partition_map_only_divides_between_partitions(self):
        partition_map = PartitionMap()
        try:
            partition_map.resize(1000, 60)
            partition_map.set_data(
                [
                    {
                        "Offset": 0,
                        "Size": 600,
                        "SizeUsed": 200,
                        "SizeRemaining": 400,
                        "DriveLetter": "D",
                    },
                    {
                        "Offset": 600,
                        "Size": 300,
                        "SizeUsed": 100,
                        "SizeRemaining": 200,
                        "DriveLetter": "E",
                    },
                ],
                1000,
            )

            image = QImage(1000, 60, QImage.Format.Format_ARGB32)
            image.fill(QColor("#000000"))
            partition_map.render(image)

            # The used/free split is at x=201 and should remain seamless.
            self.assertEqual(
                image.pixelColor(201, 5),
                QColor(PartitionMap.FREE_COLOR),
            )
            # The boundary between partition 1 and partition 2 is black.
            self.assertEqual(
                image.pixelColor(600, 5),
                QColor(PartitionMap.PARTITION_SEPARATOR_COLOR),
            )
        finally:
            partition_map.close()


    def test_enlarged_efi_and_msr_blocks_keep_exact_partition_hit_targets(self):
        partition_map = PartitionMap()
        try:
            partition_map.resize(1000, 60)
            parts = [
                {
                    "Offset": 0,
                    "Size": 200,
                    "GptType": PartitionMap.EFI_GUID,
                    "PartitionTypeName": "EFI system partition",
                },
                {
                    "Offset": 200,
                    "Size": 200,
                    "GptType": PartitionMap.MSR_GUID,
                    "PartitionTypeName": "Microsoft reserved partition",
                },
                {
                    "Offset": 400,
                    "Size": 899600,
                    "DriveLetter": "F",
                    "SizeUsed": 100000,
                    "SizeRemaining": 799600,
                },
            ]
            partition_map.set_data(
                parts, 1_000_000, partition_indices=[4, 5, 6]
            )
            layout = partition_map._display_layout(partition_map._bar_rect().width())
            widths = {
                segment["index"]: segment["width"]
                for segment in layout["segments"]
                if segment["kind"] == "partition"
            }
            self.assertGreaterEqual(widths[0], PartitionMap.SPECIAL_PARTITION_MIN_WIDTH)
            self.assertGreaterEqual(widths[1], PartitionMap.SPECIAL_PARTITION_MIN_WIDTH)

            efi = next(
                segment for segment in layout["segments"]
                if segment.get("index") == 0
            )
            efi_x = partition_map._bar_rect().left() + efi["left"] + efi["width"] // 2
            efi_target = partition_map._segment_at_position(QPoint(efi_x, 30))
            self.assertEqual(efi_target["kind"], "partition")
            self.assertEqual(efi_target["index"], 4)
            self.assertEqual(efi_target["start_bytes"], 0)
            self.assertEqual(efi_target["size_bytes"], 200)

            msr = next(
                segment for segment in layout["segments"]
                if segment.get("index") == 1
            )
            msr_x = partition_map._bar_rect().left() + msr["left"] + msr["width"] // 2
            msr_target = partition_map._segment_at_position(QPoint(msr_x, 30))
            self.assertEqual(msr_target["kind"], "partition")
            self.assertEqual(msr_target["index"], 5)
            self.assertEqual(msr_target["start_bytes"], 200)
            self.assertEqual(msr_target["size_bytes"], 200)
        finally:
            partition_map.close()

    def test_efi_and_msr_partition_labels_use_type_identity(self):
        self.assertEqual(
            PartitionMap.special_partition_label({"GptType": PartitionMap.EFI_GUID}),
            "EFI",
        )
        self.assertEqual(
            PartitionMap.special_partition_label({"GptType": PartitionMap.MSR_GUID}),
            "MSR",
        )
        self.assertEqual(
            PartitionMap.special_partition_label({"Type": "Reserved"}),
            "MSR",
        )


    def test_partition_map_uses_colors_by_space_state(self):
        self.assertEqual(
            PartitionMap.usage_color_pair(200, 400),
            (PartitionMap.USED_COLOR, PartitionMap.FREE_COLOR),
        )
        self.assertEqual(
            PartitionMap.usage_color_pair(None, None),
            (PartitionMap.UNKNOWN_COLOR, PartitionMap.UNKNOWN_COLOR),
        )
        self.assertEqual(PartitionMap.USED_COLOR, "#F28C28")
        self.assertEqual(PartitionMap.FREE_COLOR, "#F3E9D5")
        self.assertEqual(PartitionMap.UNALLOCATED_COLOR, "#626B76")

    def test_partition_capacity_text_uses_partition_size(self):
        self.assertEqual(
            partition_capacity_text({"Size": 249_730_000_000}),
            "249.73 GB",
        )
        self.assertEqual(
            partition_capacity_text({"Size": 314_570_000}),
            "314.57 MB",
        )
        self.assertEqual(partition_capacity_text({"Size": None}), "未知")

    def test_single_click_same_disk_uses_cache_without_reading(self):
        window = self.make_window()
        cached = {
            "payload": {"model_name": "Disk B"},
            "layout": {"disk_number": 1, "disk_size": 2000, "partitions": []},
            "smart_error": "",
            "hfsplus_reports": [],
        }
        try:
            window.current_device_index = 1
            window._device_cache[1] = cached
            with patch.object(window, "_display_device_result") as display:
                with patch.object(window, "_start_device_read") as start:
                    window.selection_changed(1)
            display.assert_called_once_with(1, cached)
            start.assert_not_called()
        finally:
            window.close()

    def test_single_click_other_cached_disk_does_not_read_again(self):
        window = self.make_window()
        cached = {
            "payload": {},
            "layout": {"disk_number": 0, "disk_size": 1000, "partitions": []},
            "smart_error": "",
            "hfsplus_reports": [],
        }
        try:
            window.current_device_index = 1
            window._device_cache[0] = cached
            with patch.object(window, "_display_device_result") as display:
                with patch.object(window, "_start_device_read") as start:
                    window.selection_changed(0)
            self.assertEqual(window.current_device_index, 0)
            display.assert_called_once_with(0, cached)
            start.assert_not_called()
        finally:
            window.close()

    def test_double_click_requests_explicit_refresh(self):
        window = self.make_window()
        try:
            with patch.object(window, "_start_device_read") as start:
                window.selection_changed(1, force_refresh=True)
            start.assert_called_once_with(1, force_refresh=True)
        finally:
            window.close()

    def test_switching_disks_keeps_tree_enabled_and_starts_new_disk_read(self):
        window = self.make_window()
        try:
            with patch.object(window, "_start_device_read") as start:
                window.selection_changed(0)
                window.selection_changed(1)
            self.assertTrue(window.device_list.isEnabled())
            self.assertEqual(start.call_count, 2)
            self.assertEqual(start.call_args_list[0].args, (0,))
            self.assertEqual(start.call_args_list[1].args, (1,))
        finally:
            window.close()

    def test_stale_worker_result_is_cached_but_not_displayed(self):
        window = self.make_window()
        worker = Mock()
        worker.isRunning.return_value = False
        layout = {"disk_number": 0, "disk_size": 1000, "partitions": []}
        try:
            window.current_device_index = 1
            window._read_workers[0] = worker
            with patch.object(window, "_display_device_result") as display:
                window._on_device_data_ready(0, worker, {}, layout, "", [])
            self.assertIn(0, window._device_cache)
            display.assert_not_called()
        finally:
            window.close()

    def test_dark_theme_palette_and_major_widgets(self):
        window = MainWindow()
        try:
            self.assertEqual(window.palette().color(QPalette.ColorRole.Window).name(), "#161b22")
            style = window.styleSheet()
            for selector in ("QTreeWidget", "QTableWidget", "QTabBar::tab", "QMenuBar", "QScrollBar", "#smartMetricCard"):
                self.assertIn(selector, style)
            self.assertIn("#171e28", style)
            self.assertIn("#245b8e", style)
        finally:
            window.close()


    def test_file_browser_has_navigation_controls_and_preview(self):
        window = MainWindow()
        try:
            self.assertEqual(window.file_table.columnCount(), 7)
            self.assertTrue(hasattr(window, "file_open_button"))
            self.assertTrue(hasattr(window, "file_preview_button"))
            self.assertTrue(hasattr(window, "file_back_button"))
            self.assertTrue(hasattr(window, "file_up_button"))
            self.assertTrue(hasattr(window, "file_refresh_button"))
            self.assertTrue(hasattr(window, "file_path_edit"))
            self.assertTrue(hasattr(window, "file_search_progress"))
            self.assertTrue(hasattr(window, "file_search_cancel_button"))
            self.assertTrue(hasattr(window, "file_search_button"))
            self.assertTrue(hasattr(window, "file_index_button"))
            self.assertEqual(window.file_index_button.text(), "建立 / 重建 NTFS 索引")
            self.assertFalse(window.file_index_button.isEnabled())
            self.assertEqual(
                window.device_list.contextMenuPolicy(),
                Qt.ContextMenuPolicy.CustomContextMenu,
            )
            self.assertTrue(window.file_preview.isReadOnly())
            self.assertEqual(window.file_vertical_splitter.count(), 2)
        finally:
            window.close()

    def test_indexed_ntfs_search_starts_only_on_enter_or_search_button(self):
        window = MainWindow()
        try:
            window._browser_kind = "windows"
            window._browser_root = "C:\\\\"
            window.file_search_edit.setEnabled(True)
            window.file_search_button.setEnabled(True)

            with patch.object(window, "_start_directory_search") as start_search:
                # Typing or completing the query must not launch a search.
                window.file_search_edit.setText("project")
                start_search.assert_not_called()

                # Enter is an explicit search request.
                window.file_search_edit.returnPressed.emit()
                start_search.assert_called_once_with("project", force_rebuild=False)

                # The Search button is the other explicit trigger.
                start_search.reset_mock()
                window.file_search_button.clicked.emit()
                start_search.assert_called_once_with("project", force_rebuild=False)
        finally:
            window.close()

    def test_hfs_catalog_browser_navigates_into_subfolders(self):
        window = MainWindow()
        report = {
            "filesystem": "HFS+",
            "catalog": {
                "volume_name": "Kingston",
                "entries_returned": 3,
                "entries": [
                    {"kind": "目录", "name": "Docs", "id": 16, "parent_id": 2,
                     "path": "/Docs", "size": None, "child_count": 1},
                    {"kind": "文件", "name": "README.txt", "id": 17, "parent_id": 2,
                     "path": "/README.txt", "size": 64, "child_count": None},
                    {"kind": "文件", "name": "note.txt", "id": 18, "parent_id": 16,
                     "path": "/Docs/note.txt", "size": 1234, "child_count": None},
                ],
            },
        }
        partition = {"DriveLetter": "", "AccessPaths": [], "Offset": 2048}
        try:
            window._configure_file_browser(partition, report)
            self.assertEqual(window._browser_kind, "hfs")
            self.assertEqual(window._browser_path, "/")
            self.assertEqual(window.file_table.rowCount(), 2)
            first = window.file_table.item(0, 1)
            self.assertEqual(first.text(), "Docs")

            window._browser_item_activated(0, 1)
            self.assertEqual(window._browser_path, "/Docs")
            self.assertEqual(window.file_table.rowCount(), 1)
            self.assertEqual(window.file_table.item(0, 1).text(), "note.txt")

            window._browser_item_activated(0, 1)
            self.assertIn("尚未解析 Data Fork extent", window.file_preview.toPlainText())
        finally:
            window.close()


    def test_file_browser_renders_native_icons_and_typed_identifiers(self):
        window = MainWindow()
        entries = [
            {"kind": "文件夹", "name": "Docs", "id": 16, "id_type": "CNID",
             "is_dir": True, "is_file": False, "is_link": False, "path": "/Docs"},
            {"kind": "文件", "name": "note.txt", "id": 17, "id_type": "CNID",
             "is_dir": False, "is_file": True, "is_link": False, "path": "/note.txt"},
            {"kind": "链接 / 重解析点（不跟随）", "name": "portal", "id": 18,
             "id_type": "文件 ID", "is_dir": False, "is_file": False, "is_link": True,
             "path": "C:\\portal"},
        ]
        try:
            self.assertEqual(window.file_table.horizontalHeaderItem(4).text(), "创建时间")
            header = window.file_table.horizontalHeaderItem(6)
            self.assertEqual(header.text(), "文件 ID / CNID")
            self.assertIn("Catalog Node ID", header.toolTip())
            window._render_file_entries(entries)
            self.assertEqual(window.file_table.rowCount(), 3)
            for row in range(3):
                name_item = window.file_table.item(row, 1)
                self.assertFalse(name_item.icon().isNull())
            self.assertEqual(window.file_table.item(0, 6).text(), "CNID：16")
            self.assertEqual(window.file_table.item(1, 6).text(), "CNID：17")
            self.assertEqual(window.file_table.item(2, 6).text(), "文件 ID：18")
        finally:
            window.close()


    def test_default_program_open_uses_windows_file_association(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        window = MainWindow()
        with tempfile.TemporaryDirectory() as root:
            file_path = Path(root) / "document.txt"
            file_path.write_text("example", encoding="utf-8")
            entry = {
                "name": file_path.name, "path": str(file_path), "is_file": True,
                "is_dir": False, "is_link": False,
            }
            try:
                window._browser_kind = "windows"
                window._browser_root = root
                with patch("diskrescue.workbench.QDesktopServices.openUrl", return_value=True) as opener:
                    window._open_file_with_system_association(entry)
                opener.assert_called_once()
                self.assertEqual(
                    Path(opener.call_args.args[0].toLocalFile()).resolve(),
                    file_path.resolve(),
                )
            finally:
                window.close()

    def test_executable_open_requires_user_confirmation(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from PySide6.QtWidgets import QMessageBox

        window = MainWindow()
        with tempfile.TemporaryDirectory() as root:
            file_path = Path(root) / "tool.exe"
            file_path.write_bytes(b"test only")
            entry = {
                "name": file_path.name, "path": str(file_path), "is_file": True,
                "is_dir": False, "is_link": False,
            }
            try:
                window._browser_kind = "windows"
                window._browser_root = root
                with patch("diskrescue.workbench.QMessageBox.warning",
                           return_value=QMessageBox.StandardButton.No) as prompt:
                    with patch("diskrescue.workbench.QDesktopServices.openUrl") as opener:
                        window._open_file_with_system_association(entry)
                prompt.assert_called_once()
                opener.assert_not_called()
            finally:
                window.close()



if __name__ == "__main__":
    unittest.main()
