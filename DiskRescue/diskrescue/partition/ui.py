"""Partition-management workspace with strictly read-only operation planning.

The page can enqueue and preview validated GPT create plans. It never executes
them; table serialization and transaction backends remain disabled.
"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..main_window import PartitionMap, human_bytes
from .status import format_partition_validation
from .models import (
    DiskIdentity, FreeExtent, Partition, PartitionLayout, PartitionRole,
    PartitionTableType,
)
from .operations import OperationQueue, plan_create
from .validator import validate_layout


def build_planning_layout(device, raw_layout: dict) -> PartitionLayout:
    """Convert a verified Windows layout into the byte-based planning model.

    This adapter is intentionally conservative. Missing geometry stays
    unverified, malformed extents are rejected, and no write-capable backend
    is called here.
    """
    raw_layout = raw_layout or {}
    metadata = raw_layout.get("partition_table_metadata") or {}
    if not isinstance(metadata, dict):
        metadata = {}

    disk_size = int(raw_layout.get("disk_size") or getattr(device, "capacity_bytes", 0) or 0)
    logical_sector = int(raw_layout.get("logical_sector_size") or getattr(device, "logical_sector_size", 0) or 512)
    physical_sector = int(raw_layout.get("physical_sector_size") or getattr(device, "physical_sector_size", 0) or logical_sector)
    if disk_size <= 0:
        raise ValueError("Windows 未提供有效磁盘容量，不能建立操作预览模型。")
    if logical_sector <= 0:
        raise ValueError("逻辑扇区大小无效，不能建立操作预览模型。")
    if physical_sector <= 0 or physical_sector < logical_sector or physical_sector % logical_sector:
        raise ValueError("物理扇区大小与逻辑扇区大小不匹配，不能生成分区操作方案。")
    if disk_size % logical_sector:
        raise ValueError("磁盘容量不是逻辑扇区大小的整数倍，操作预览已禁用。")

    disk_number = getattr(device, "windows_disk_number", None)
    if disk_number is None or int(disk_number) < 0:
        raise ValueError("缺少有效的 Windows 物理磁盘编号；分区操作预览已禁用。")
    device_path = f"\\\\.\\PhysicalDrive{int(disk_number)}"

    table_name = str(
        raw_layout.get("partition_table_style")
        or raw_layout.get("partition_style")
        or getattr(device, "partition_style", "")
        or ""
    ).strip().casefold()
    if table_name.startswith("gpt"):
        table_type = PartitionTableType.GPT
    elif table_name.startswith("mbr"):
        table_type = PartitionTableType.MBR
    elif "apm" in table_name or "apple partition" in table_name:
        table_type = PartitionTableType.APM
    elif "bsd" in table_name or "disklabel" in table_name:
        table_type = PartitionTableType.BSD_DISKLABEL
    elif "vtoc" in table_name or "solaris" in table_name:
        table_type = PartitionTableType.SOLARIS_VTOC
    else:
        table_type = PartitionTableType.UNKNOWN

    serial = (
        getattr(device, "windows_serial", "")
        or getattr(device, "smart_serial", "")
        or getattr(device, "serial", "")
        or raw_layout.get("serial_number")
        or ""
    )
    disk = DiskIdentity(
        device_path=device_path,
        model=str(getattr(device, "model", "") or getattr(device, "name", "") or ""),
        serial=str(serial),
        size_bytes=disk_size,
        logical_sector_size=logical_sector,
        physical_sector_size=physical_sector,
        bus_type=str(raw_layout.get("bus_type") or getattr(device, "bus_type", "") or ""),
        platform="windows",
    )

    usable_start = raw_layout.get("usable_start_bytes")
    if usable_start is None:
        usable_start = metadata.get("usable_start_bytes")
    usable_end = raw_layout.get("usable_end_bytes")
    if usable_end is None:
        usable_end = metadata.get("usable_end_bytes")

    geometry_warnings = []
    if usable_start is None or usable_end is None:
        geometry_warnings.append("分区表解析器未提供明确的可用起止边界；不能将整块磁盘猜作可用范围。")
        usable_start = 0 if usable_start is None else usable_start
        usable_end = disk_size if usable_end is None else usable_end

    metadata_rows = raw_layout.get("metadata_extents")
    if metadata_rows is None:
        metadata_rows = metadata.get("metadata_extents")
    if metadata_rows is None:
        metadata_rows = []
    if table_type is PartitionTableType.GPT and not metadata_rows:
        geometry_warnings.append("GPT 解析器未提供元数据保留范围；不能安全计算未分配空间。")
    metadata_extents = []
    for extent in metadata_rows or []:
        if not isinstance(extent, dict):
            raise ValueError("分区表元数据范围格式无效，操作预览已禁用。")
        start = int(extent.get("start_bytes", -1))
        size = int(extent.get("size_bytes", -1))
        metadata_extents.append(FreeExtent(start, size))

    partitions = []
    for index, row in enumerate(raw_layout.get("partitions") or [], start=1):
        if not isinstance(row, dict):
            continue
        # The planning model represents top-level partition extents. Container
        # rows and parser-only uncertain candidates must never become targets.
        if row.get("IsContainer") or row.get("IsUnverifiedCandidate") or row.get("IsNestedPartition"):
            continue
        number = int(row.get("PartitionNumber") or row.get("PartitionDisplayNumber") or index)
        start = int(row.get("Offset") or 0)
        size = int(row.get("Size") or 0)
        if size <= 0:
            continue

        type_guid = str(row.get("PartitionTypeGuid") or row.get("GptType") or "").strip().upper()
        type_name = str(row.get("PartitionTypeName") or "").casefold()
        if type_guid == "C12A7328-F81F-11D2-BA4B-00A0C93EC93B" or "efi system" in type_name:
            role = PartitionRole.EFI_SYSTEM
        elif type_guid == "E3C9E316-0B5C-4DB8-817D-F92DF00215AE" or "microsoft reserved" in type_name:
            role = PartitionRole.MICROSOFT_RESERVED
        elif type_guid == "DE94BBA4-06D1-4D40-A16A-BFD50179D6AC" or "recovery" in type_name:
            role = PartitionRole.RECOVERY
        elif "swap" in type_name:
            role = PartitionRole.SWAP
        elif "lvm" in type_name:
            role = PartitionRole.LVM
        elif "raid" in type_name:
            role = PartitionRole.RAID
        else:
            role = PartitionRole.DATA

        flags = []
        for key, flag in (
            ("IsBoot", "boot"), ("IsSystem", "system"), ("IsHidden", "hidden"),
            ("IsReadOnly", "read_only"), ("IsOffline", "offline"),
        ):
            if row.get(key):
                flags.append(flag)

        drive = str(row.get("DriveLetter") or "").strip().rstrip(":")
        access_paths = row.get("AccessPaths") or []
        if isinstance(access_paths, str):
            access_paths = [access_paths]
        mount_candidates = ([f"{drive}:\\"] if drive else []) + [
            str(path).strip() for path in access_paths if str(path).strip()
        ]
        mount_points_list = []
        seen_mount_points = set()
        for mount_path in mount_candidates:
            normalized_mount = mount_path.rstrip("\\/").casefold()
            if normalized_mount and normalized_mount not in seen_mount_points:
                seen_mount_points.add(normalized_mount)
                mount_points_list.append(mount_path)
        mount_points = tuple(mount_points_list)
        attributes = {
            "is_boot": bool(row.get("IsBoot")),
            "is_system": bool(row.get("IsSystem")),
            "is_efi": role is PartitionRole.EFI_SYSTEM,
            "is_recovery": role is PartitionRole.RECOVERY,
            "is_microsoft_reserved": role is PartitionRole.MICROSOFT_RESERVED,
            "is_mounted": bool(mount_points),
        }
        partitions.append(Partition(
            number=number,
            start_bytes=start,
            size_bytes=size,
            table_type=table_type,
            role=role,
            type_id=type_guid or str(row.get("MbrType") or ""),
            unique_id=str(row.get("PartitionUniqueGuid") or row.get("UniqueId") or row.get("Guid") or ""),
            name=str(row.get("PartitionName") or row.get("FileSystemLabel") or ""),
            filesystem=str(row.get("DetectedFileSystem") or row.get("FileSystem") or ""),
            filesystem_label=str(row.get("FileSystemLabel") or ""),
            mount_points=mount_points,
            flags=tuple(flags),
            attributes=attributes,
        ))

    return PartitionLayout(
        disk=disk,
        table_type=table_type,
        partitions=partitions,
        warnings=(
            list(raw_layout.get("partition_warnings") or metadata.get("warnings") or [])
            + geometry_warnings
        ),
        source=str(raw_layout.get("partition_table_source") or "windows/raw"),
        usable_start_bytes=int(usable_start),
        usable_end_bytes=int(usable_end),
        metadata_extents=metadata_extents,
        geometry_verified=(
            (raw_layout.get("geometry_verified") is True or metadata.get("geometry_verified") is True)
            and not geometry_warnings
        ),
        max_partition_entries=(
            int(metadata.get("entry_count"))
            if metadata.get("entry_count") is not None
            else None
        ),
    )


class PartitionManagerPage(QWidget):
    """Separate workspace for reviewing a disk's partition layout."""

    return_requested = Signal()
    disk_selected = Signal(int)
    operation_availability_changed = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._devices = []
        self._current_disk_index = None
        self._layout = {}
        self._planning_layout = None
        self._planning_error = ""
        self._operation_queue = OperationQueue()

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

        # Common layout actions remain visible as a single untitled toolbar row.
        # Every action is also listed in the top-level Partition menu.
        self.operation_buttons = {}
        self.layout_operations = [
                ("保存分区", "提交并写入操作队列中的分区更改；目前尚无写入事务后端。"),
                ("快速分区", "按预设方案初始化分区表并创建多个分区；会重写磁盘布局。"),
                ("建新分区", "在未分配空间创建一个分区。"),
                ("删除分区", "删除分区表项；不等同于安全擦除分区内容。"),
                ("合并分区", "合并相邻分区；需要文件系统收缩、移动或扩容支持。"),
                ("分拆分区", "收缩现有文件系统并把剩余空间建立为新分区。"),
                ("扩容分区", "使用相邻未分配空间扩大分区及其文件系统。"),
        ]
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
            "格式化分区": "文件系统格式化后端尚未接入",
        }
        # Formatting is a frequent, destructive operation: keep its entry
        # visible beside the layout controls as well as in the Partition menu.
        self.visible_operations = list(self.layout_operations) + [
            (
                "格式化分区",
                "在选定分区创建新的文件系统；原有文件数据将被破坏。",
            )
        ]
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(5)
        for label, description in self.visible_operations:
            button = QPushButton(label)
            button.setObjectName("partitionOperationButton")
            button.setEnabled(False)
            button.setToolTip(
                f"{description}\\n当前不可用：{unavailable_reasons[label]}"
            )
            self.operation_buttons[label] = button
            if label == "建新分区":
                button.clicked.connect(self._plan_create_partition)
            row.addWidget(button)
        row.addStretch(1)
        root.addLayout(row)

        self.partition_menu_operations = [
            (label, description, unavailable_reasons[label])
            for label, description in self.layout_operations
        ] + list(self.menu_operations)

        self.disk_summary = QLabel("请选择一块磁盘")
        self.disk_summary.setObjectName("diskSummary")
        root.addWidget(self.disk_summary)

        self.device_identity = QLabel("磁盘编号：未关联 · 序列号：未提供")
        self.device_identity.setObjectName("subtleText")
        self.device_identity.setWordWrap(True)
        root.addWidget(self.device_identity)

        self.partition_map = PartitionMap()
        self.partition_map.segment_selected.connect(self._on_partition_map_segment_selected)
        self.partition_map.new_partition_requested.connect(self._on_partition_map_create_partition)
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

        self.inspection_tabs = QTabWidget()
        self.inspection_tabs.addTab(detail_panel, "分区属性")

        queue_panel = QWidget()
        queue_layout = QVBoxLayout(queue_panel)
        queue_layout.setContentsMargins(0, 0, 0, 0)
        queue_layout.setSpacing(5)
        self.operation_queue_summary = QLabel(
            "队列为空。可在分区几何已验证的 GPT 磁盘上生成只读操作方案。"
        )
        self.operation_queue_summary.setObjectName("subtleText")
        self.operation_queue_summary.setWordWrap(True)
        queue_layout.addWidget(self.operation_queue_summary)

        self.operation_queue_table = QTableWidget(0, 4)
        self.operation_queue_table.setHorizontalHeaderLabels(
            ["序号", "操作", "目标范围", "状态"]
        )
        self.operation_queue_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.operation_queue_table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.operation_queue_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        self.operation_queue_table.horizontalHeader().setStretchLastSection(True)
        self.operation_queue_table.setColumnWidth(0, 55)
        self.operation_queue_table.setColumnWidth(1, 130)
        self.operation_queue_table.setColumnWidth(2, 260)
        self.operation_queue_table.currentCellChanged.connect(
            self._show_queued_operation
        )
        queue_layout.addWidget(self.operation_queue_table, 1)

        queue_actions = QHBoxLayout()
        self.remove_queued_operation_button = QPushButton("移除选中方案")
        self.remove_queued_operation_button.clicked.connect(
            self._remove_queued_operation
        )
        self.clear_operation_queue_button = QPushButton("清空队列")
        self.clear_operation_queue_button.clicked.connect(
            self._clear_operation_queue
        )
        queue_actions.addWidget(self.remove_queued_operation_button)
        queue_actions.addWidget(self.clear_operation_queue_button)
        queue_actions.addStretch(1)
        queue_layout.addLayout(queue_actions)

        self.operation_preview = QPlainTextEdit()
        self.operation_preview.setReadOnly(True)
        self.operation_preview.setPlaceholderText("选择队列方案查看操作范围、警告和布局指纹。")
        self.operation_preview.setMinimumHeight(120)
        queue_layout.addWidget(self.operation_preview)
        self.inspection_tabs.addTab(queue_panel, "操作队列 / 预览")

        self.main_splitter.addWidget(partition_panel)
        self.main_splitter.addWidget(self.inspection_tabs)
        self.main_splitter.setStretchFactor(0, 3)
        self.main_splitter.setStretchFactor(1, 2)
        self.main_splitter.setSizes([420, 250])
        root.addWidget(self.main_splitter, 1)

        self._refresh_operation_queue()
        self._update_operation_availability()

        self.operation_status = QLabel("分区操作功能将按开发阶段逐项开放")
        self.operation_status.setObjectName("subtleText")
        root.addWidget(self.operation_status)

    def trigger_operation(self, label: str):
        """Entry point shared by the workspace button and Partition menu."""
        if label == "建新分区":
            self._plan_create_partition()
        else:
            self.operation_status.setText(
                f"{label}：当前阶段仅开放经过验证的只读方案预览，尚未接入此操作的规划器。"
            )

    def _update_operation_availability(self):
        enabled = False
        reason = "当前仅允许对几何已验证的 GPT 磁盘生成新建分区方案。"
        model = self._planning_layout
        if model is not None:
            if model.table_type is not PartitionTableType.GPT:
                reason = "当前规划器第一批仅支持 GPT 新建分区方案。"
            elif not model.geometry_verified:
                reason = "分区表几何尚未验证；为安全起见，禁止生成分区方案。"
            else:
                errors = validate_layout(model)
                if errors:
                    reason = "布局校验未通过：" + "；".join(errors[:3])
                elif model.max_partition_entries is None:
                    reason = "GPT 分区项容量未读取；不能确认是否仍有可用表项。"
                elif len(model.partitions) >= model.max_partition_entries:
                    reason = "GPT 分区项数组已满。"
                else:
                    try:
                        available = any(
                            extent.size_bytes >= int(0.001 * (1024 ** 3))
                            for extent in model.free_extents()
                        )
                    except (TypeError, ValueError) as exc:
                        reason = f"无法计算安全可用空间：{exc}"
                    else:
                        enabled = available
                        reason = (
                            "仅生成 GPT 新建分区预览方案；加入队列不会写入磁盘。"
                            if enabled else "没有可用的连续未分配空间。"
                        )

        button = self.operation_buttons.get("建新分区")
        if button is not None:
            button.setEnabled(enabled)
            button.setToolTip(reason)
        self.operation_availability_changed.emit({"建新分区": enabled})

    def _plan_create_partition(self, selected_start_bytes=None):
        model = self._planning_layout
        if model is None:
            self.operation_status.setText(
                self._planning_error or "当前磁盘没有可用的分区规划模型。"
            )
            return
        self._update_operation_availability()
        button = self.operation_buttons.get("建新分区")
        if button is not None and not button.isEnabled():
            self.operation_status.setText(button.toolTip())
            return

        gib = 1024 ** 3
        sector = model.disk.logical_sector_size
        minimum_gib = max(0.001, sector / gib)
        try:
            free_extents = model.free_extents()
        except (TypeError, ValueError) as exc:
            self.operation_status.setText(f"无法计算未分配空间：{exc}")
            return

        targets = []
        for number, extent in enumerate(free_extents, start=1):
            max_gib = int((extent.size_bytes / gib) * 1000) / 1000
            if max_gib < minimum_gib:
                continue
            start_lba = extent.start_bytes // sector
            end_lba = extent.end_bytes_exclusive // sector
            label = (
                f"未分配空间 {number} · LBA {start_lba:,}–{end_lba:,}（结束位置不包含）"
                f" · {human_bytes(extent.size_bytes)}"
            )
            targets.append((extent, max_gib, label))

        if selected_start_bytes is not None:
            selected_start_bytes = int(selected_start_bytes)
            targets = [
                target for target in targets
                if target[0].start_bytes == selected_start_bytes
            ]
            if not targets:
                self.operation_status.setText(
                    "右键所选空间已不在当前可用未分配范围中，请重新读取磁盘布局。"
                )
                return

        if not targets:
            self.operation_status.setText(
                "没有足够大的连续未分配空间。请先检查磁盘布局；不能在现有分区内部直接新建分区。"
            )
            return

        dialog = QDialog(self)
        dialog.setWindowTitle("新建分区方案")
        dialog.setModal(True)
        dialog.setMinimumWidth(520)
        dialog_layout = QVBoxLayout(dialog)
        form = QFormLayout()

        extent_combo = QComboBox()
        for extent, max_gib, label in targets:
            extent_combo.addItem(label, extent.start_bytes)
        form.addRow("目标未分配空间：", extent_combo)

        capacity_spin = QDoubleSpinBox()
        capacity_spin.setDecimals(3)
        capacity_spin.setSingleStep(1.0)
        capacity_spin.setSuffix(" GiB")
        capacity_spin.setMinimum(minimum_gib)
        first_max = targets[0][1]
        capacity_spin.setMaximum(first_max)
        capacity_spin.setValue(min(100.0, first_max))
        form.addRow("新分区容量：", capacity_spin)

        target_info = QLabel()
        target_info.setWordWrap(True)
        target_info.setObjectName("subtleText")
        form.addRow("目标范围：", target_info)
        dialog_layout.addLayout(form)

        guidance = QLabel(
            "灰色区域是未分配空间，不是未知文件系统分区。请选择要使用的连续空间；"
            "方案只会加入预览队列，不会写入磁盘。"
        )
        guidance.setWordWrap(True)
        guidance.setObjectName("subtleText")
        dialog_layout.addWidget(guidance)

        def update_selected_extent(index):
            if index < 0 or index >= len(targets):
                return
            extent, max_gib, _label = targets[index]
            current = capacity_spin.value()
            capacity_spin.setMaximum(max_gib)
            if current > max_gib:
                capacity_spin.setValue(max_gib)
            start_lba = extent.start_bytes // sector
            end_lba = extent.end_bytes_exclusive // sector
            target_info.setText(
                f"起始偏移：{extent.start_bytes:,} 字节（LBA {start_lba:,}）\n"
                f"可用容量：{human_bytes(extent.size_bytes)}（{extent.size_bytes:,} 字节）\n"
                f"结束 LBA：{end_lba:,}（不包含）"
            )

        extent_combo.currentIndexChanged.connect(update_selected_extent)
        update_selected_extent(0)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("生成方案")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        dialog_layout.addWidget(buttons)

        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        selected_index = extent_combo.currentIndex()
        if selected_index < 0 or selected_index >= len(targets):
            self.operation_status.setText("没有选择有效的未分配空间。")
            return
        selected_extent, _max_gib, _label = targets[selected_index]

        size_bytes = int(capacity_spin.value() * gib)
        size_bytes -= size_bytes % sector
        if size_bytes < sector:
            self.operation_status.setText("分区容量小于一个逻辑扇区，无法生成方案。")
            return
        if size_bytes > selected_extent.size_bytes:
            self.operation_status.setText("所选分区容量超过目标未分配空间，已阻止生成方案。")
            return

        result = plan_create(
            model,
            size_bytes,
            start_bytes=selected_extent.start_bytes,
            role=PartitionRole.DATA,
            name="新建分区",
        )
        if not result.valid:
            message = "无法生成新建分区方案：" + "；".join(result.errors)
            self.operation_status.setText(message)
            self.operation_preview.setPlainText(message)
            return

        try:
            self._operation_queue.add(result)
        except ValueError as exc:
            message = f"方案未加入队列：{exc}"
            self.operation_status.setText(message)
            self.operation_preview.setPlainText(message)
            return

        self._refresh_operation_queue(select_row=len(self._operation_queue) - 1)
        self.operation_status.setText(
            "新建分区方案已加入队列。已固定到所选未分配空间；当前仅预览，不会写入磁盘。"
        )

    def _refresh_operation_queue(self, select_row=None):
        table = getattr(self, "operation_queue_table", None)
        summary = getattr(self, "operation_queue_summary", None)
        if table is None or summary is None:
            return

        table.blockSignals(True)
        table.setRowCount(len(self._operation_queue))
        model = self._planning_layout
        sector = model.disk.logical_sector_size if model else 512
        for index, operation in enumerate(self._operation_queue.operations):
            start = operation.target_start_bytes
            size = operation.target_size_bytes
            if start is None or size is None:
                target = "未限定单一范围"
            else:
                first_lba = start // sector
                end_lba = (start + size) // sector
                target = (
                    f"LBA {first_lba:,}–{end_lba:,}（结束位置不包含在范围内）"
                    f" · {human_bytes(size)}"
                )
            values = [
                str(index + 1),
                operation.operation.value,
                target,
                "仅方案 · 未执行",
            ]
            for column, value in enumerate(values):
                cell = QTableWidgetItem(value)
                cell.setData(Qt.ItemDataRole.UserRole, index)
                table.setItem(index, column, cell)
            table.setRowHeight(index, 28)
        table.blockSignals(False)

        count = len(self._operation_queue)
        summary.setText(
            f"{count} 个待确认方案。此队列仅保存操作预览，不执行磁盘写入。"
            if count else
            "队列为空。可在分区几何已验证的 GPT 磁盘上生成只读操作方案。"
        )
        if count:
            row = len(self._operation_queue) - 1 if select_row is None else select_row
            row = max(0, min(int(row), count - 1))
            table.selectRow(row)
            self._show_queued_operation(row, 0, -1, -1)
        else:
            self.operation_preview.clear()
            self.remove_queued_operation_button.setEnabled(False)
            self.clear_operation_queue_button.setEnabled(False)
        if count:
            self.remove_queued_operation_button.setEnabled(True)
            self.clear_operation_queue_button.setEnabled(True)

    def _show_queued_operation(self, row, column, previous_row, previous_column):
        if row < 0 or row >= len(self._operation_queue):
            return
        operation = self._operation_queue.operations[row]
        model = self._planning_layout
        sector = model.disk.logical_sector_size if model else 512
        lines = [
            "操作预览（不会写入磁盘）",
            f"操作类型：{operation.operation.value}",
            f"说明：{operation.description}",
            f"目标磁盘：{operation.disk_path}",
            f"来源分区：{', '.join(str(n) for n in operation.source_partition_numbers) or '无'}",
        ]
        if operation.target_start_bytes is not None:
            lines.append(f"目标起始偏移：{operation.target_start_bytes:,} 字节")
            lines.append(f"目标起始 LBA：{operation.target_start_bytes // sector:,}")
        if operation.target_size_bytes is not None:
            lines.append(f"目标容量：{human_bytes(operation.target_size_bytes)} ({operation.target_size_bytes:,} 字节)")
        if operation.warnings:
            lines.append("")
            lines.append("注意事项：")
            lines.extend(f"• {warning}" for warning in operation.warnings)
        fingerprint = operation.metadata.get("expected_layout_fingerprint")
        if fingerprint:
            lines.extend(["", f"布局指纹：{fingerprint}"])
        lines.extend([
            "",
            "执行状态：未执行",
            "当前版本没有分区表写入事务；该方案仅用于检查目标范围和风险提示。",
        ])
        self.operation_preview.setPlainText("\n".join(lines))

    def _remove_queued_operation(self):
        row = self.operation_queue_table.currentRow()
        if row < 0 or row >= len(self._operation_queue):
            return
        self._operation_queue.remove(row)
        self._refresh_operation_queue(select_row=min(row, len(self._operation_queue) - 1) if self._operation_queue else None)
        self.operation_status.setText("已从操作队列移除所选方案；没有执行磁盘写入。")

    def _clear_operation_queue(self):
        self._operation_queue.clear()
        self._refresh_operation_queue()
        self.operation_status.setText("操作队列已清空；没有执行磁盘写入。")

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
            self._clear_operation_queue()
            self._current_disk_index = None
            self._planning_layout = None
            self._planning_error = ""
            self._update_operation_availability()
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
        # Any re-read invalidates queued previews because the on-disk layout
        # may have changed since those plans were created.
        self._clear_operation_queue()
        self._current_disk_index = disk_index
        self._planning_layout = None
        self._planning_error = "正在读取并验证当前磁盘的分区布局。"
        self._update_operation_availability()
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
        previous_fingerprint = (
            self._planning_layout.layout_fingerprint
            if self._planning_layout is not None
            else None
        )
        if self._current_disk_index != disk_index:
            self._clear_operation_queue()
            previous_fingerprint = None
        self._current_disk_index = disk_index
        self._layout = layout or {}
        self._planning_layout = None
        self._planning_error = ""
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
        map_pairs = [
            (index, part)
            for index, part in enumerate(parts)
            if not part.get("IsContainer") and not part.get("IsUnverifiedCandidate")
        ]
        map_parts = [part for _index, part in map_pairs]
        map_partition_indices = [index for index, _part in map_pairs]
        self.partition_map.set_data(
            map_parts,
            total,
            free_extents=[],
            geometry_verified=False,
            partition_indices=map_partition_indices,
        )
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
            if part.get("IsContainer"):
                flags.append("分区容器")
            if part.get("IsNestedPartition"):
                flags.append("嵌套分区")
            if part.get("IsUnverifiedCandidate"):
                flags.append("几何未验证")
            values = [
                str(part.get("PartitionDisplayNumber") or part.get("PartitionNumber", row + 1)),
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
                cell.setData(Qt.ItemDataRole.UserRole, {"kind": "partition", "index": row})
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
        try:
            new_planning_layout = build_planning_layout(device, self._layout)
            if (
                previous_fingerprint
                and previous_fingerprint != new_planning_layout.layout_fingerprint
            ):
                self._clear_operation_queue()
            self._planning_layout = new_planning_layout
        except (TypeError, ValueError, KeyError) as exc:
            self._planning_error = f"无法建立操作规划模型：{exc}"
            self._clear_operation_queue()
        map_free_extents = (
            self._planning_layout.free_extents()
            if self._planning_layout is not None and self._planning_layout.geometry_verified
            else []
        )
        self.partition_map.set_data(
            map_parts,
            total,
            free_extents=map_free_extents,
            geometry_verified=bool(
                self._planning_layout is not None
                and self._planning_layout.geometry_verified
            ),
            partition_indices=map_partition_indices,
        )
        self._update_operation_availability()
        self._append_free_extent_rows()
        if self.partition_table.rowCount() > 0:
            first_data = self.partition_table.item(0, 0).data(Qt.ItemDataRole.UserRole)
            if isinstance(first_data, dict) and first_data.get("kind") == "partition":
                first_index = int(first_data.get("index", 0))
                first_part = parts[first_index] if 0 <= first_index < len(parts) else {}
                self.partition_map.set_selected_segment({
                    "kind": "partition",
                    "index": first_index,
                    "start_bytes": int(first_part.get("Offset") or 0),
                    "size_bytes": int(first_part.get("Size") or 0),
                })
        create_button = self.operation_buttons.get("建新分区")
        if create_button is not None and create_button.isEnabled():
            operation_message = "当前仅开放经验证 GPT 磁盘的新建分区方案预览；不会写入磁盘。"
        else:
            disabled_reason = (
                create_button.toolTip()
                if create_button is not None and create_button.toolTip()
                else self._planning_error or "当前磁盘不满足安全规划条件。"
            )
            operation_message = f"新建分区方案仍处于禁用状态：{disabled_reason}"
        self.operation_status.setText(f"{validation_status}\n{operation_message}")

    def _append_free_extent_rows(self):
        """Append verified unallocated extents as first-class selectable rows."""
        model = self._planning_layout
        if model is None or not model.geometry_verified:
            return
        try:
            extents = model.free_extents()
        except (TypeError, ValueError):
            return

        sector = model.disk.logical_sector_size
        table = self.partition_table
        minimum_visible_extent = int(0.001 * (1024 ** 3))
        visible_extent_number = 0
        for extent_index, extent in enumerate(extents):
            if extent.size_bytes < minimum_visible_extent:
                continue
            visible_extent_number += 1
            row = table.rowCount()
            table.insertRow(row)
            start_lba = extent.start_bytes // sector
            end_lba = extent.end_bytes_exclusive // sector
            values = [
                "—",
                "—",
                f"未分配空间 {visible_extent_number}",
                model.table_type.value.upper(),
                "未分配",
                f"{start_lba:,}",
                human_bytes(extent.size_bytes),
                "可用于新建分区",
            ]
            for column, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                item.setData(
                    Qt.ItemDataRole.UserRole,
                    {
                        "kind": "free_extent",
                        "index": extent_index,
                        "start_bytes": extent.start_bytes,
                        "size_bytes": extent.size_bytes,
                    },
                )
                table.setItem(row, column, item)
            table.setRowHeight(row, 28)

        if table.currentRow() < 0 and table.rowCount() > 0:
            table.selectRow(0)

    def _show_free_extent_details(self, extent, index):
        model = self._planning_layout
        if model is None:
            return
        sector = model.disk.logical_sector_size
        start_lba = extent.start_bytes // sector
        end_lba = extent.end_bytes_exclusive // sector
        is_creatable = extent.size_bytes >= int(0.001 * (1024 ** 3))
        rows = [
            ("空间类型", "未分配空间" if is_creatable else "微小对齐间隙"),
            ("编号", f"未分配空间 {index + 1}" if is_creatable else f"微小对齐间隙 {index + 1}"),
            ("分区表", model.table_type.value.upper()),
            ("起始偏移", f"{extent.start_bytes:,} 字节"),
            ("结束偏移（不包含）", f"{extent.end_bytes_exclusive:,} 字节"),
            ("起始 LBA", f"{start_lba:,}"),
            ("结束 LBA（不包含）", f"{end_lba:,}"),
            ("可用容量", f"{human_bytes(extent.size_bytes)} ({extent.size_bytes:,} 字节)"),
            ("状态", "未被分区或分区表元数据占用"),
            ("可执行操作", "可作为新建分区方案的目标空间" if is_creatable else "空间小于最小规划容量，不提供新建分区操作"),
        ]
        self.details.setRowCount(len(rows))
        for row, (key, value) in enumerate(rows):
            self.details.setItem(row, 0, QTableWidgetItem(str(key)))
            self.details.setItem(row, 1, QTableWidgetItem(str(value)))
        self.detail_hint.setText(
            f"未分配空间 {index + 1} · {human_bytes(extent.size_bytes)}"
        )
        self.partition_map.set_selected_segment({
            "kind": "free_extent",
            "index": index,
            "start_bytes": extent.start_bytes,
            "size_bytes": extent.size_bytes,
        })

    def _on_partition_map_segment_selected(self, target):
        if not isinstance(target, dict):
            return
        kind = target.get("kind")
        for row in range(self.partition_table.rowCount()):
            item = self.partition_table.item(row, 0)
            data = item.data(Qt.ItemDataRole.UserRole) if item else None
            if not isinstance(data, dict):
                continue
            if kind == "partition" and data.get("kind") == "partition":
                if int(data.get("index", -1)) == int(target.get("index", -2)):
                    self.partition_table.setCurrentCell(row, 0)
                    self.partition_table.selectRow(row)
                    return
            elif kind == "free_extent" and data.get("kind") == "free_extent":
                if (
                    int(data.get("start_bytes", -1)) == int(target.get("start_bytes", -2))
                    and int(data.get("size_bytes", -1)) == int(target.get("size_bytes", -2))
                ):
                    self.partition_table.setCurrentCell(row, 0)
                    self.partition_table.selectRow(row)
                    return

    def _on_partition_map_create_partition(self, target):
        if not isinstance(target, dict) or target.get("kind") != "free_extent":
            return
        if int(target.get("size_bytes") or 0) < int(0.001 * (1024 ** 3)):
            self.operation_status.setText("所选空间过小，仅作为对齐间隙显示，不能新建分区。")
            return
        self._plan_create_partition(selected_start_bytes=int(target["start_bytes"]))

    def _show_partition_details(self, row, column, previous_row, previous_column):
        if row < 0 or row >= self.partition_table.rowCount():
            return
        selected_item = self.partition_table.item(row, 0)
        row_data = selected_item.data(Qt.ItemDataRole.UserRole) if selected_item else None
        if isinstance(row_data, dict) and row_data.get("kind") == "free_extent":
            model = self._planning_layout
            if model is None:
                return
            index = int(row_data.get("index", -1))
            try:
                extent = model.free_extents()[index]
            except (IndexError, TypeError, ValueError):
                return
            self._show_free_extent_details(extent, index)
            return

        parts = self._layout.get("partitions", []) or []
        part_index = (
            int(row_data.get("index", row))
            if isinstance(row_data, dict) and row_data.get("kind") == "partition"
            else row
        )
        if part_index < 0 or part_index >= len(parts):
            return
        part = parts[part_index]
        row = part_index
        self.partition_map.set_selected_segment({
            "kind": "partition",
            "index": part_index,
            "start_bytes": int(part.get("Offset") or 0),
            "size_bytes": int(part.get("Size") or 0),
        })
        logical_sector = max(int(self._layout.get("logical_sector_size") or 512), 1)
        offset = int(part.get("Offset") or 0)
        size = int(part.get("Size") or 0)
        rows = [
            ("分区编号", part.get("PartitionDisplayNumber") or part.get("PartitionNumber", row + 1)),
            ("盘符", part.get("DriveLetter") or "无"),
            ("分区名称", part.get("PartitionName") or part.get("FileSystemLabel") or "无"),
            ("分区表", part.get("PartitionTableStyle") or self._layout.get("partition_table_style") or "未知"),
            ("分区类型", part.get("PartitionTypeName") or "未知"),
            ("分区类型 GUID", part.get("PartitionTypeGuid") or part.get("GptType") or "不可用"),
            ("MBR 类型代码", part.get("MbrType") or "不适用"),
            (
                "分区层级",
                f"内嵌于 MBR 分区 {part.get('ParentPartitionNumber')}"
                if part.get("IsNestedPartition")
                else "包含子分区的容器" if part.get("IsContainer")
                else "MBR 逻辑分区" if part.get("IsLogical")
                else "GPT 分区" if str(
                    part.get("PartitionTableStyle") or self._layout.get("partition_table_style") or ""
                ).strip().upper().startswith("GPT")
                else "MBR 主分区" if str(
                    part.get("PartitionTableStyle") or self._layout.get("partition_table_style") or ""
                ).strip().upper().startswith("MBR")
                else "顶层分区",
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
        display_number = part.get("PartitionDisplayNumber") or part.get("PartitionNumber", row + 1)
        self.detail_hint.setText(
            f"分区 {display_number} · {human_bytes(size)}"
        )

    def clear_disk(self):
        self._clear_operation_queue()
        self._current_disk_index = None
        self._planning_layout = None
        self._planning_error = ""
        self._update_operation_availability()
        self._layout = {}
        self.disk_summary.setText("请选择一块磁盘")
        self._set_device_identity(None)
        self.partition_map.set_data([], 0)
        self.partition_table.setRowCount(0)
        self.details.setRowCount(0)
        self.detail_hint.setText("选择上方分区查看详细信息")
        self.operation_status.setText("请选择磁盘以读取分区表验证状态")
