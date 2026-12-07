"""Initial partition-management workspace UI.

This page is deliberately presentation-only until the matching partition-table
and filesystem write backends have passed their safety gates.
"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..main_window import PartitionMap, human_bytes


class PartitionManagerPage(QWidget):
    """Separate workspace for reviewing a disk's partition layout."""

    return_requested = Signal()
    disk_selected = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._devices = []
        self._current_disk_index = None
        self._layout = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 7, 8, 7)
        root.setSpacing(7)

        header = QHBoxLayout()
        title = QLabel("分区管理")
        title.setObjectName("panelTitle")
        header.addWidget(title)

        self.disk_combo = QComboBox()
        self.disk_combo.setMinimumWidth(300)
        self.disk_combo.currentIndexChanged.connect(self._on_disk_changed)
        header.addWidget(self.disk_combo)

        header.addStretch(1)
        self.back_button = QPushButton("返回磁盘检测")
        self.back_button.clicked.connect(self.return_requested.emit)
        header.addWidget(self.back_button)
        root.addLayout(header)

        self.operation_buttons = {}
        operation_row = QHBoxLayout()
        operation_row.setSpacing(5)
        unavailable = {
            "新建分区": "分区表写入后端尚未完成",
            "删除分区": "分区表写入后端尚未完成",
            "合并分区": "文件系统移动与扩容后端尚未完成",
            "复制分区": "分区克隆后端尚未完成",
            "调整大小": "文件系统缩放后端尚未完成",
            "格式化": "文件系统格式化后端尚未完成",
            "备份分区表": "分区表备份模块尚未接入",
            "修复分区表": "修复模块尚未完成安全验收",
        }
        for label, tooltip in unavailable.items():
            button = QPushButton(label)
            button.setEnabled(False)
            button.setToolTip(tooltip)
            self.operation_buttons[label] = button
            operation_row.addWidget(button)
        operation_row.addStretch(1)
        root.addLayout(operation_row)

        self.disk_summary = QLabel("请选择一块磁盘")
        self.disk_summary.setObjectName("diskSummary")
        root.addWidget(self.disk_summary)

        self.partition_map = PartitionMap()
        root.addWidget(self.partition_map)

        self.main_splitter = QSplitter(Qt.Orientation.Vertical)
        self.main_splitter.setChildrenCollapsible(False)
        self.main_splitter.setHandleWidth(8)

        partition_panel = QWidget()
        partition_layout = QVBoxLayout(partition_panel)
        partition_layout.setContentsMargins(0, 0, 0, 0)
        partition_layout.setSpacing(4)
        partition_title = QLabel("分区列表")
        partition_title.setObjectName("panelTitle")
        partition_layout.addWidget(partition_title)

        self.partition_table = QTableWidget(0, 8)
        self.partition_table.setHorizontalHeaderLabels([
            "编号", "盘符", "分区名称", "分区表", "文件系统",
            "起始位置", "总容量", "状态",
        ])
        self.partition_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.partition_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.partition_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.partition_table.setAlternatingRowColors(True)
        self.partition_table.horizontalHeader().setStretchLastSection(True)
        for column, width in enumerate((55, 65, 190, 100, 120, 120, 130)):
            self.partition_table.setColumnWidth(column, width)
        self.partition_table.currentCellChanged.connect(self._show_partition_details)
        partition_layout.addWidget(self.partition_table, 1)

        detail_panel = QWidget()
        detail_layout = QVBoxLayout(detail_panel)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        detail_layout.setSpacing(4)
        detail_header = QHBoxLayout()
        detail_title = QLabel("分区属性")
        detail_title.setObjectName("panelTitle")
        detail_header.addWidget(detail_title)
        detail_header.addStretch(1)
        self.detail_hint = QLabel("选择上方分区查看详细信息")
        self.detail_hint.setObjectName("subtleText")
        detail_header.addWidget(self.detail_hint)
        detail_layout.addLayout(detail_header)

        self.details = QTableWidget(0, 2)
        self.details.setHorizontalHeaderLabels(["属性", "读取结果"])
        self.details.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.details.setAlternatingRowColors(True)
        self.details.horizontalHeader().setStretchLastSection(True)
        self.details.setColumnWidth(0, 220)
        detail_layout.addWidget(self.details, 1)

        self.main_splitter.addWidget(partition_panel)
        self.main_splitter.addWidget(detail_panel)
        self.main_splitter.setStretchFactor(0, 3)
        self.main_splitter.setStretchFactor(1, 2)
        self.main_splitter.setSizes([420, 250])
        root.addWidget(self.main_splitter, 1)

        self.operation_status = QLabel("分区操作功能将按开发阶段逐项开放")
        self.operation_status.setObjectName("subtleText")
        root.addWidget(self.operation_status)

    def set_inventory(self, devices, selected_index=None):
        """Refresh the disk selector without causing an unnecessary disk read."""
        self._devices = list(devices or [])
        preferred = selected_index
        if preferred is None:
            preferred = self._current_disk_index

        self.disk_combo.blockSignals(True)
        self.disk_combo.clear()
        selected_combo_index = -1
        for index, device in enumerate(self._devices):
            label = (
                f"HD{device.windows_disk_number}: "
                f"{device.model or device.name} · {human_bytes(device.capacity_bytes)}"
                if getattr(device, "windows_disk_number", None) is not None
                else f"{device.model or device.name} · {human_bytes(device.capacity_bytes)}"
            )
            self.disk_combo.addItem(label, index)
            if index == preferred:
                selected_combo_index = index
        if selected_combo_index >= 0:
            self.disk_combo.setCurrentIndex(selected_combo_index)
        self.disk_combo.blockSignals(False)

        if not self._devices:
            self._current_disk_index = None
            self.clear_disk()
        elif selected_combo_index < 0:
            self._current_disk_index = None
            self.disk_summary.setText("请选择一块磁盘")
            self.partition_table.setRowCount(0)
            self.details.setRowCount(0)
            self.partition_map.set_data([], 0)

    def _on_disk_changed(self, combo_index):
        if combo_index < 0:
            return
        disk_index = self.disk_combo.itemData(combo_index)
        if disk_index is None:
            return
        disk_index = int(disk_index)
        if disk_index != self._current_disk_index:
            self.disk_selected.emit(disk_index)

    def set_loading(self, disk_index, device):
        self._current_disk_index = disk_index
        self.disk_summary.setText(
            f"{device.model or device.name} · 正在读取分区信息……"
        )
        self.partition_table.setRowCount(0)
        self.details.setRowCount(0)
        self.partition_map.set_data([], 0)

    def set_disk_data(self, disk_index, device, layout):
        self._current_disk_index = disk_index
        self._layout = layout or {}
        if device is None:
            self.clear_disk()
            return

        parts = self._layout.get("partitions", []) or []
        total = int(self._layout.get("disk_size") or device.capacity_bytes or 0)
        style = (
            self._layout.get("partition_table_style")
            or getattr(device, "partition_style", "")
            or "未知"
        )
        self.disk_summary.setText(
            f"{device.model or device.name} · {human_bytes(total)} · "
            f"{style} · {len(parts)} 个分区"
        )
        self.partition_map.set_data(parts, total)
        self.partition_table.setRowCount(len(parts))

        for row, part in enumerate(parts):
            drive = str(part.get("DriveLetter") or "").strip().upper()
            name = (
                part.get("FileSystemLabel")
                or part.get("PartitionName")
                or part.get("PartitionTypeName")
                or "未命名分区"
            )
            filesystem = (
                part.get("DetectedFileSystem")
                or part.get("FileSystem")
                or "未识别 / 未挂载"
            )
            offset = int(part.get("Offset") or 0)
            logical_sector = max(int(self._layout.get("logical_sector_size") or 512), 1)
            flags = []
            if part.get("IsHidden"):
                flags.append("隐藏")
            if part.get("IsReadOnly"):
                flags.append("只读")
            if part.get("IsOffline"):
                flags.append("离线")
            values = [
                str(part.get("PartitionNumber", row + 1)),
                f"{drive}:" if drive else "—",
                str(name),
                str(part.get("PartitionTableStyle") or style),
                str(filesystem),
                f"{offset // logical_sector:,}",
                human_bytes(part.get("Size")),
                "；".join(flags) or "正常",
            ]
            for column, value in enumerate(values):
                cell = QTableWidgetItem(value)
                cell.setData(Qt.ItemDataRole.UserRole, row)
                self.partition_table.setItem(row, column, cell)
            self.partition_table.setRowHeight(row, 28)

        self.partition_table.clearSelection()
        self.details.setRowCount(0)
        if parts:
            self.partition_table.selectRow(0)
            self._show_partition_details(0, 0, -1, -1)
        self.operation_status.setText(
            "当前显示磁盘分区布局；写入操作将在对应功能通过安全验收后开放"
        )

    def _show_partition_details(self, row, column, previous_row, previous_column):
        parts = self._layout.get("partitions", []) or []
        if row < 0 or row >= len(parts):
            return
        part = parts[row]
        logical_sector = max(int(self._layout.get("logical_sector_size") or 512), 1)
        offset = int(part.get("Offset") or 0)
        size = int(part.get("Size") or 0)
        rows = [
            ("分区编号", part.get("PartitionNumber", row + 1)),
            ("盘符", part.get("DriveLetter") or "无"),
            ("分区名称", part.get("PartitionName") or part.get("FileSystemLabel") or "无"),
            ("分区表", part.get("PartitionTableStyle") or self._layout.get("partition_table_style") or "未知"),
            ("分区类型", part.get("PartitionTypeName") or "未知"),
            ("分区类型 GUID", part.get("PartitionTypeGuid") or part.get("GptType") or "不可用"),
            ("MBR 类型代码", part.get("MbrType") or "不适用"),
            ("文件系统", part.get("DetectedFileSystem") or part.get("FileSystem") or "未知 / 未挂载"),
            ("起始偏移", f"{offset:,} 字节"),
            ("起始 LBA", f"{offset // logical_sector:,}"),
            ("分区容量", f"{human_bytes(size)} ({size:,} 字节)"),
            ("已用空间", human_bytes(part.get("SizeUsed"))),
            ("可用空间", human_bytes(part.get("SizeRemaining"))),
            ("隐藏", "是" if part.get("IsHidden") else "否"),
            ("只读", "是" if part.get("IsReadOnly") else "否"),
            ("离线", "是" if part.get("IsOffline") else "否"),
        ]
        self.details.setRowCount(len(rows))
        for index, (key, value) in enumerate(rows):
            self.details.setItem(index, 0, QTableWidgetItem(str(key)))
            self.details.setItem(index, 1, QTableWidgetItem(str(value)))
        self.detail_hint.setText(
            f"分区 {part.get('PartitionNumber', row + 1)} · {human_bytes(size)}"
        )

    def clear_disk(self):
        self._current_disk_index = None
        self._layout = {}
        self.disk_summary.setText("请选择一块磁盘")
        self.partition_map.set_data([], 0)
        self.partition_table.setRowCount(0)
        self.details.setRowCount(0)
        self.detail_hint.setText("选择上方分区查看详细信息")
