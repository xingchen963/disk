"""Initial partition-management workspace UI.

This page is deliberately presentation-only until the matching partition-table
and filesystem write backends have passed their safety gates.
"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSplitter,
    QToolButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..main_window import PartitionMap, human_bytes
from .status import format_partition_validation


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

        # Action catalogue: UI entries are visible, but remain disabled until
        # their complete table/filesystem/platform backend passes safety review.
        self.operation_buttons = {}
        # Only common layout actions stay visible on the page. Less frequently
        # used data/maintenance actions are flattened into the main menu.
        self.operation_groups = {
            "分区布局": [
                ("保存分区", "提交并写入操作队列中的分区更改；目前尚无写入事务后端。"),
                ("快速分区", "按预设方案初始化分区表并创建多个分区；会重写磁盘布局。"),
                ("建新分区", "在未分配空间创建一个分区。"),
                ("删除分区", "删除分区表项；不等同于安全擦除分区内容。"),
                ("合并分区", "合并相邻分区；需要文件系统收缩、移动或扩容支持。"),
                ("分拆分区", "收缩现有文件系统并把剩余空间建立为新分区。"),
                ("扩容分区", "使用相邻未分配空间扩大分区及其文件系统。"),
            ],
        }
        self.menu_operations = [
            (
                "格式化分区",
                "在选定分区创建新的文件系统；原有文件数据将被破坏。",
                "文件系统格式化后端尚未接入",
            ),
            (
                "复制分区",
                "将分区内容克隆到另一处空闲目标空间或另一块磁盘。",
                "块级克隆/文件级迁移后端尚未接入",
            ),
            (
                "备份分区",
                "备份分区内容为镜像/映像文件；不同于仅备份分区表。",
                "分区镜像、校验及恢复后端尚未接入",
            ),
            (
                "隐藏/取消隐藏分区",
                "修改分区类型或属性以控制系统中的可见性。",
                "各分区表与操作系统的属性适配尚未接入",
            ),
            (
                "修改分区参数",
                "修改分区类型、GUID、名称、标志及其他分区属性。",
                "分区表属性序列化后端尚未接入",
            ),
            (
                "修改卷标/卷序列号",
                "修改文件系统卷标和文件系统卷序列号；不会修改物理硬盘或 USB 设备序列号。",
                "各文件系统元数据修改后端尚未接入",
            ),
            (
                "备份分区表",
                "仅备份 GPT/MBR/APM 等分区表元数据，不备份分区内文件内容。",
                "分区表备份/恢复模块尚未接入",
            ),
            (
                "修复分区表",
                "检测并修复损坏或不一致的分区表；必须先备份并通过修复校验。",
                "分区表修复模块尚未完成安全验收",
            ),
        ]
        unavailable_reasons = {
            "保存分区": "操作队列与安全写入事务尚未接入",
            "快速分区": "分区表序列化和批量创建后端尚未接入",
            "建新分区": "分区表写入后端尚未接入",
            "删除分区": "分区表写入后端尚未接入",
            "合并分区": "文件系统收缩/移动/扩容及数据迁移后端尚未接入",
            "分拆分区": "文件系统收缩及分区表写入后端尚未接入",
            "扩容分区": "文件系统扩容及分区表写入后端尚未接入",
        }
        for group_title, actions in self.operation_groups.items():
            group = QGroupBox(group_title)
            row = QHBoxLayout(group)
            row.setContentsMargins(7, 5, 7, 5)
            row.setSpacing(5)
            for label, description in actions:
                button = QPushButton(label)
                button.setObjectName("partitionOperationButton")
                button.setEnabled(False)
                button.setToolTip(
                    f"{description}\\n当前不可用：{unavailable_reasons[label]}"
                )
                self.operation_buttons[label] = button
                row.addWidget(button)

            # Keep secondary actions inside the same toolbar row, aligned to
            # the right-hand blank area shown in the partition workspace.
            row.addStretch(1)
            self.secondary_operations_menu = QMenu("其他分区操作", self)
            self.menu_operation_actions = {}
            for label, description, unavailable_reason in self.menu_operations:
                action = self.secondary_operations_menu.addAction(label)
                action.setEnabled(False)
                action.setToolTip(
                    f"{description}\\n当前不可用：{unavailable_reason}"
                )
                self.menu_operation_actions[label] = action

            self.secondary_operations_button = QToolButton()
            self.secondary_operations_button.setObjectName("partitionOperationButton")
            self.secondary_operations_button.setText("其他分区操作")
            self.secondary_operations_button.setToolButtonStyle(
                Qt.ToolButtonStyle.ToolButtonTextOnly
            )
            self.secondary_operations_button.setPopupMode(
                QToolButton.ToolButtonPopupMode.InstantPopup
            )
            self.secondary_operations_button.setMenu(self.secondary_operations_menu)
            self.secondary_operations_button.setToolTip(
                "打开较少使用的分区数据、属性与维护操作"
            )
            row.addWidget(self.secondary_operations_button)
            root.addWidget(group)

        self.disk_summary = QLabel("请选择一块磁盘")
        self.disk_summary.setObjectName("diskSummary")
        root.addWidget(self.disk_summary)

        self.device_identity = QLabel("磁盘编号：未关联 · 序列号：未提供")
        self.device_identity.setObjectName("subtleText")
        self.device_identity.setWordWrap(True)
        root.addWidget(self.device_identity)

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

    def _set_device_identity(self, device):
        if device is None:
            self.device_identity.setText(
                "磁盘编号：未关联\nWindows 报告序列号：未提供 · SMART 硬盘序列号：未提供"
            )
            return

        disk_number = getattr(device, "windows_disk_number", None)
        disk_label = f"HD{disk_number}" if disk_number is not None else "未关联"
        windows_serial = str(getattr(device, "windows_serial", "") or "").strip()
        smart_serial = str(getattr(device, "smart_serial", "") or "").strip()
        legacy_serial = str(getattr(device, "serial", "") or "").strip()
        if windows_serial:
            windows_serial_text = f"Windows 报告序列号：{windows_serial}"
        else:
            windows_serial_text = "Windows 报告序列号：未提供"
        if smart_serial:
            smart_serial_text = f"SMART 硬盘序列号：{smart_serial}"
        elif not windows_serial and legacy_serial:
            smart_serial_text = f"设备序列号（来源未区分）：{legacy_serial}"
        else:
            smart_serial_text = "SMART 硬盘序列号：未提供"
        logical_sector = int(getattr(device, "logical_sector_size", 0) or 0)
        physical_sector = int(getattr(device, "physical_sector_size", 0) or 0)
        logical_label = f"{logical_sector:,} 字节" if logical_sector > 0 else "未提供"
        physical_label = f"{physical_sector:,} 字节" if physical_sector > 0 else "未提供"
        bus = (
            getattr(device, "bus_type", "")
            or getattr(device, "protocol", "")
            or "未知"
        )
        self.device_identity.setText(
            f"磁盘编号：{disk_label}\n"
            f"{windows_serial_text}  ·  {smart_serial_text}\n"
            f"逻辑扇区：{logical_label}  ·  物理扇区：{physical_label}  ·  接口：{bus}"
        )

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
            self._layout = {}
            self.disk_summary.setText("请选择一块磁盘")
            self._set_device_identity(None)
            self.partition_table.setRowCount(0)
            self.details.setRowCount(0)
            self.detail_hint.setText("选择上方分区查看详细信息")
            self.partition_map.set_data([], 0)
            self.operation_status.setText("请选择磁盘以读取分区表验证状态")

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
        self._layout = {}
        self._set_device_identity(device)
        self.disk_summary.setText(
            f"{device.model or device.name} · 正在读取分区信息……"
        )
        self.partition_table.setRowCount(0)
        self.details.setRowCount(0)
        self.detail_hint.setText("正在读取分区信息……")
        self.partition_map.set_data([], 0)
        self.operation_status.setText("正在读取原始分区表并校验几何结构……")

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
        self._set_device_identity(device)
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
            if part.get("IsLogical"):
                flags.append("逻辑分区")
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
        else:
            self.detail_hint.setText("当前没有可显示的分区详情")
        validation_status = format_partition_validation(self._layout)
        self.operation_status.setText(
            f"{validation_status}\n"
            "当前仅显示读取结果；所有分区写入操作仍处于禁用状态"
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
            (
                "分区层级",
                "MBR 逻辑分区" if part.get("IsLogical")
                else "MBR 主分区" if "MBR" in str(
                    part.get("PartitionTableStyle") or self._layout.get("partition_table_style") or ""
                ).upper()
                else "不适用",
            ),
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
        self._set_device_identity(None)
        self.partition_map.set_data([], 0)
        self.partition_table.setRowCount(0)
        self.details.setRowCount(0)
        self.detail_hint.setText("选择上方分区查看详细信息")
        self.operation_status.setText("请选择磁盘以读取分区表验证状态")
