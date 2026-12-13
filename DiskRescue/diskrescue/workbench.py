"""DiskRescue partition-centric workbench UI.

The layout follows a traditional disk utility workflow:
physical disk/partition tree on the left; disk map and tabbed inspection
workspace on the right. All disk operations remain read-only.
"""

import json
import os
import posixpath
from collections import OrderedDict
from typing import Any

from PySide6.QtCore import Qt, QTimer, QThread, Signal, QUrl, QMimeData, QFile, QEvent
from PySide6.QtGui import QAction, QColor, QPalette, QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QAbstractItemView,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QStyle,
    QStackedWidget,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QToolBar,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .main_window import DeviceReadWorker, DiscoveryWorker, PartitionMap, human_bytes, percent
from .device_notifications import WindowsDeviceChangeEventFilter
from .disk_layout import safe_eject_windows_disk, list_windows_disks
from .smartctl import (
    Device,
    can_safely_eject_device,
    discover_device_from_windows_disk,
    device_identity_key,
    windows_disk_identity,
)
from .smart_report import build_smart_report
from .partition.ui import PartitionManagerPage
from .file_browser import (
    DEFAULT_SEARCH_RESULT_LIMIT,
    DEFAULT_SEARCH_SCAN_LIMIT,
    DEFAULT_SEARCH_TIME_LIMIT_SECONDS,
    catalog_directory_entries,
    copy_paths_to_directory,
    list_windows_directory,
    read_text_preview,
    search_windows_volume,
    validate_file_delete_target,
    validate_file_open_target,
    windows_root_for_partition,
)
from .ntfs_index import (
    NTFSIndex,
    build_ntfs_index,
    index_path_for_volume,
    is_ntfs_volume,
    synchronize_ntfs_index,
)


USER_ROLE = Qt.ItemDataRole.UserRole


class FileResultsTable(QTableWidget):
    """File table that displays an empty-state message in the center of its data area."""

    def __init__(self, rows=0, columns=0, parent=None):
        super().__init__(rows, columns, parent)
        self._empty_state_label = QLabel("", self.viewport())
        self._empty_state_label.setObjectName("fileTableEmptyState")
        self._empty_state_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_state_label.setWordWrap(True)
        self._empty_state_label.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True
        )
        self._empty_state_label.setStyleSheet(
            "QLabel { color: #c2cfdd; font-size: 17px; font-weight: 600; "
            "background: transparent; padding: 24px; }"
        )
        self.viewport().installEventFilter(self)
        self._empty_state_label.hide()

    def set_empty_state(self, message: str = "", error: bool = False):
        text = str(message or "")
        self._empty_state_label.setText(text)
        color = "#f0a6a6" if error else "#c2cfdd"
        self._empty_state_label.setStyleSheet(
            "QLabel { "
            f"color: {color}; "
            "font-size: 17px; font-weight: 600; "
            "background: transparent; padding: 24px; }"
        )
        self._empty_state_label.setGeometry(self.viewport().rect())
        self._empty_state_label.setVisible(bool(text))
        if text:
            self._empty_state_label.raise_()

    def eventFilter(self, watched, event):
        if watched is self.viewport() and event.type() == QEvent.Type.Resize:
            self._empty_state_label.setGeometry(self.viewport().rect())
        return super().eventFilter(watched, event)


class DirectoryReadWorker(QThread):
    completed = Signal(int, object)

    def __init__(self, token: int, path: str, root_path: str, parent=None):
        super().__init__(parent)
        self.token = token
        self.path = path
        self.root_path = root_path

    def run(self):
        result = None
        # Once a full NTFS index exists, directory navigation reads from the
        # local database rather than enumerating the volume directory again.
        try:
            if is_ntfs_volume(self.root_path):
                db_path = index_path_for_volume(self.root_path)
                if os.path.isfile(db_path):
                    sync = synchronize_ntfs_index(self.root_path, db_path)
                    if sync.get("ok") or sync.get("needs_rebuild"):
                        with NTFSIndex(db_path, self.root_path) as index:
                            result = index.list_directory(self.path)
                        if result and not result.get("error"):
                            warnings = []
                            if sync.get("changed"):
                                warnings.append(
                                    f"已从 USN Journal 增量同步：更新 {sync.get('updated', 0)} 项、"
                                    f"删除 {sync.get('deleted', 0)} 项。"
                                )
                            if sync.get("warning"):
                                warnings.append(str(sync["warning"]))
                            if sync.get("needs_rebuild"):
                                warnings.append(
                                    str(sync.get("error") or "USN Journal 不连续；当前索引可能过期，请重建。")
                                )
                            if not sync.get("supported") and not sync.get("warning"):
                                warnings.append("未启用 USN Journal，当前为索引快照。")
                            result["warnings"] = warnings
                            result["indexed"] = True
                            if sync.get("needs_rebuild"):
                                # Do not claim the stale index is current. Use
                                # the mounted Windows directory view instead.
                                result = None
        except Exception:
            result = None
        if result is None or result.get("error"):
            fallback_warning = ""
            if "sync" in locals() and sync:
                fallback_warning = str(
                    sync.get("error") or
                    "USN Journal 同步失败；当前目录改用 Windows 实时目录读取。"
                )
            result = list_windows_directory(self.path, self.root_path)
            if fallback_warning and result and not result.get("error"):
                result.setdefault("warnings", []).append(fallback_warning)
        self.completed.emit(self.token, result)


class DirectorySearchWorker(QThread):
    completed = Signal(int, object)
    progress = Signal(int)

    def __init__(
        self, token: int, root_path: str, query: str,
        parent=None, force_rebuild: bool = False,
    ):
        super().__init__(parent)
        self.token = token
        self.root_path = root_path
        self.query = query
        self.force_rebuild = force_rebuild

    def run(self):
        try:
            if is_ntfs_volume(self.root_path):
                db_path = index_path_for_volume(self.root_path)
                index_built = self.force_rebuild or not os.path.isfile(db_path)
                sync_result = None
                build_result = None
                if not index_built:
                    sync_result = synchronize_ntfs_index(
                        self.root_path,
                        db_path,
                        cancel_check=self.isInterruptionRequested,
                        progress_callback=self.progress.emit,
                    )
                    if sync_result.get("needs_rebuild"):
                        index_built = True
                    elif not sync_result.get("ok"):
                        result = {
                            "entries": [], "scanned": 0, "truncated": False,
                            "cancelled": bool(sync_result.get("cancelled")),
                            "warnings": [],
                            "error": sync_result.get("error") or "USN Journal 同步失败；未返回可能过期的索引结果。",
                        }
                        self.completed.emit(self.token, result)
                        return
                if index_built:
                    build_result = build_ntfs_index(
                        self.root_path,
                        db_path,
                        cancel_check=self.isInterruptionRequested,
                        progress_callback=self.progress.emit,
                    )
                    if not build_result.get("ok"):
                        result = {
                            "entries": [],
                            "scanned": int(build_result.get("records", 0)),
                            "truncated": False,
                            "cancelled": bool(build_result.get("cancelled")),
                            "warnings": [],
                            "error": build_result.get("error") or "NTFS 索引建立失败。",
                        }
                        self.completed.emit(self.token, result)
                        return

                if not self.query.strip():
                    result = {
                        "entries": [],
                        "scanned": int(build_result.get("records", 0)) if index_built else 0,
                        "truncated": False,
                        "cancelled": False,
                        "warnings": [],
                        "error": "",
                        "warnings": [build_result["warning"]] if build_result.get("warning") else [],
                        "indexed": True,
                        "index_built": index_built,
                        "rebuild_only": True,
                    }
                else:
                    with NTFSIndex(db_path, self.root_path) as index:
                        result = index.search(self.query, max_results=DEFAULT_SEARCH_RESULT_LIMIT)
                    result["index_built"] = index_built
                    result["warnings"] = list(result.get("warnings") or [])
                    if sync_result and sync_result.get("changed"):
                        result["warnings"].append(
                            f"已从 USN Journal 增量同步：更新 {sync_result.get('updated', 0)} 项、"
                            f"删除 {sync_result.get('deleted', 0)} 项。"
                        )
                    if sync_result and sync_result.get("warning"):
                        result["warnings"].append(str(sync_result["warning"]))
                    if sync_result and sync_result.get("error") and not sync_result.get("needs_rebuild"):
                        result["warnings"].append(str(sync_result["error"]))
                    if build_result and build_result.get("warning"):
                        result["warnings"].append(str(build_result["warning"]))
                    if sync_result and sync_result.get("needs_rebuild"):
                        result["warnings"].append(
                            "原索引无法连续增量同步，已自动执行全量 MFT 重建："
                            + str(sync_result.get("error") or "USN Journal 不连续。")
                        )
                    if (
                        sync_result and sync_result.get("supported") is False
                        and not sync_result.get("warning")
                    ):
                        result["warnings"].append(
                            "该卷没有可用的 USN Journal；索引不能自动跟踪文件变化。"
                        )
            elif self.force_rebuild:
                result = {
                    "entries": [], "scanned": 0, "truncated": False,
                    "cancelled": False, "warnings": [],
                    "error": "当前卷不是 NTFS，不能建立 MFT 索引。",
                }
            else:
                result = search_windows_volume(
                    self.root_path,
                    self.query,
                    cancel_check=self.isInterruptionRequested,
                    progress_callback=self.progress.emit,
                )
        except Exception as exc:
            result = {
                "entries": [],
                "scanned": 0,
                "truncated": False,
                "cancelled": self.isInterruptionRequested(),
                "warnings": [],
                "error": f"搜索或索引失败：{exc}",
            }
        self.completed.emit(self.token, result)


class SafeEjectWorker(QThread):
    completed = Signal(int, bool, str)

    def __init__(self, disk_number: int, parent=None):
        super().__init__(parent)
        self.disk_number = int(disk_number)

    def run(self):
        success, message = safe_eject_windows_disk(self.disk_number)
        self.completed.emit(self.disk_number, success, message)


class DeviceInventoryWorker(QThread):
    """Compare a light Windows inventory and probe SMART only for new disks."""

    inventory_ready = Signal(object, object)
    failed = Signal(str)

    def __init__(self, known_keys: set[str], parent=None):
        super().__init__(parent)
        self.known_keys = set(known_keys)

    def run(self):
        try:
            rows = list_windows_disks()
            added_devices = []
            seen = set()
            for row in rows:
                key = windows_disk_identity(row)
                if key in self.known_keys or key in seen:
                    continue
                seen.add(key)
                try:
                    # This targets one newly-arrived PhysicalDrive. It does not
                    # call smartctl --scan-open or read SMART from existing disks.
                    added_devices.append(discover_device_from_windows_disk(row))
                except Exception:
                    # Keep the disk visible even when SMART enrichment fails.
                    number_value = row.get("Number")
                    number = int(number_value if number_value is not None else -1)
                    if number < 0:
                        continue
                    added_devices.append(Device(
                        name=str(row.get("DeviceID") or f"\\\\.\\PhysicalDrive{number}"),
                        model=str(row.get("FriendlyName") or f"Physical Disk {number}"),
                        serial=str(row.get("SerialNumber") or ""),
                        windows_serial=str(row.get("SerialNumber") or ""),
                        capacity_bytes=int(row.get("Size") or 0),
                        windows_disk_number=number,
                        partition_style=str(row.get("PartitionStyle") or "Unknown"),
                        bus_type=str(row.get("BusType") or ""),
                        protocol=str(row.get("BusType") or ""),
                        operational_status=str(row.get("OperationalStatus") or ""),
                        is_offline=bool(row.get("IsOffline")),
                        is_read_only=bool(row.get("IsReadOnly")),
                        is_boot=(True if row.get("IsBoot") is None else bool(row.get("IsBoot"))),
                        is_system=(True if row.get("IsSystem") is None else bool(row.get("IsSystem"))),
                        unique_id=str(row.get("UniqueId") or row.get("Guid") or ""),
                        pnp_device_id=str(row.get("PNPDeviceID") or row.get("Path") or row.get("Location") or ""),
                        inventory_key=key,
                        logical_sector_size=int(row.get("LogicalSectorSize") or 0),
                        physical_sector_size=int(row.get("PhysicalSectorSize") or 0),
                        smart_error="SMART 识别失败；仍可读取分区信息。",
                    ))
            self.inventory_ready.emit(rows, added_devices)
        except Exception as exc:
            self.failed.emit(str(exc))


class MainWindow(QMainWindow):
    """Partition-oriented, read-only DiskRescue workbench."""

    def __init__(self):
        super().__init__()
        self.setWindowTitle("DiskRescue — 硬盘检测与数据救援 | 工作台 R14")
        self.resize(1440, 920)
        self.setMinimumSize(1100, 720)

        self.devices: list[Device] = []
        self.device_items: dict[int, QTreeWidgetItem] = {}
        self.current_device_index: int | None = None
        self.current_partition_index: int | None = None
        self.current_payload: dict[str, Any] | None = None
        self.current_layout: dict[str, Any] | None = None
        self.hfsplus_reports: list[dict[str, Any]] = []
        # Per-disk workers and result cache: switching disks never repeats a
        # completed SMART/partition/filesystem read.
        self._device_cache: dict[int, dict[str, Any]] = {}
        self._read_workers: dict[int, DeviceReadWorker] = {}
        self._read_errors: dict[int, str] = {}
        self._discovery_thread = None
        self._device_inventory_thread = None
        self._building_tree = False
        self._available_hfs_reports: list[dict[str, Any]] = []
        self._browser_kind = "none"
        self._browser_root = ""
        self._browser_ntfs_db_path = ""
        self._browser_path = ""
        self._browser_history: list[str] = []
        self._browser_report: dict[str, Any] | None = None
        self._browser_generation = 0
        self._browser_workers: dict[int, DirectoryReadWorker] = {}
        self._search_workers: dict[int, DirectorySearchWorker] = {}
        self._directory_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._browser_search_active = False
        self._eject_worker: SafeEjectWorker | None = None
        self._pending_disk_rescan = False
        self._device_change_pending = False
        self._closing = False
        self._device_change_timer = QTimer(self)
        self._device_change_timer.setSingleShot(True)
        self._device_change_timer.timeout.connect(self._run_pending_device_change_scan)
        self._device_event_filter = None
        self._device_event_filter_installed = False

        self._build_menus_and_toolbar()
        self._build_workbench()
        self._apply_workbench_style()
        self._install_device_change_notifications()
        self.statusBar().showMessage("扇区与分区元数据只读 · 已挂载卷文件操作需单独确认 · 已开启设备自动检测")
        QTimer.singleShot(0, self.scan)

    def _install_device_change_notifications(self):
        """Listen for Windows PnP arrival/removal broadcasts."""
        if os.name != "nt":
            return
        app = QApplication.instance()
        if app is None:
            return
        self._device_event_filter = WindowsDeviceChangeEventFilter(
            self._on_windows_device_change
        )
        app.installNativeEventFilter(self._device_event_filter)
        self._device_event_filter_installed = True

    def _on_windows_device_change(self, event_code: int):
        # Native notifications can arrive in bursts (device node + interface +
        # volume). Restart one single-shot timer so they become one inventory scan.
        if self._closing:
            return
        self._device_change_pending = True
        self._device_change_timer.start(1100)

    def _run_pending_device_change_scan(self):
        if self._closing or not self._device_change_pending:
            return
        discovery_busy = self._discovery_thread is not None
        inventory_busy = self._device_inventory_thread is not None
        eject_busy = self._eject_worker is not None
        read_busy = bool(self._read_workers)
        if discovery_busy or inventory_busy or eject_busy or read_busy:
            # Reconcile only after active operations finish; never overlap
            # device enumeration with a disk read or safe-eject request.
            return

        self._device_change_pending = False
        self.statusBar().showMessage(
            "检测到 Windows 设备变化，正在增量更新磁盘清单……",
            6000,
        )
        self.refresh_device_inventory()

    def refresh_device_inventory(self):
        """Reconcile arrivals/removals without clearing existing device data."""
        if self._closing:
            return
        if self._device_inventory_thread is not None:
            return
        if self._discovery_thread is not None:
            self._device_change_pending = True
            return
        if self._read_workers:
            self._device_change_pending = True
            return
        if self._eject_worker is not None:
            self._device_change_pending = True
            return

        known_keys = {device_identity_key(device) for device in self.devices}
        worker = DeviceInventoryWorker(known_keys, self)
        self._device_inventory_thread = worker
        self.device_list.setEnabled(False)
        worker.inventory_ready.connect(self._on_device_inventory_ready)
        worker.failed.connect(self._on_device_inventory_failed)
        worker.finished.connect(
            lambda worker_ref=worker: self._on_device_inventory_finished(worker_ref)
        )
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_device_inventory_ready(self, inventory_rows, added_devices):
        old_devices = list(self.devices)
        old_items = dict(self.device_items)
        old_cache = dict(self._device_cache)
        old_errors = dict(self._read_errors)
        selected_key = (
            device_identity_key(old_devices[self.current_device_index])
            if self.current_device_index is not None
            and 0 <= self.current_device_index < len(old_devices)
            else None
        )
        selected_partition_index = None
        current_tree_item = self.device_list.currentItem()
        if current_tree_item is not None:
            current_tree_data = current_tree_item.data(0, USER_ROLE)
            if (
                current_tree_data
                and current_tree_data[0] == "partition"
                and self.current_device_index == current_tree_data[1]
            ):
                selected_partition_index = int(current_tree_data[2])

        old_by_key = {
            device_identity_key(device): (index, device)
            for index, device in enumerate(old_devices)
        }
        additions_by_key = {
            device_identity_key(device): device
            for device in (added_devices or [])
        }

        new_devices = []
        new_items = {}
        new_cache = {}
        new_errors = {}
        new_index_by_key = {}

        rows = sorted(
            inventory_rows or [],
            key=lambda row: int(row.get("Number") if row.get("Number") is not None else 999999),
        )
        for row in rows:
            key = windows_disk_identity(row)
            if key in new_index_by_key:
                continue
            if key in old_by_key:
                old_index, device = old_by_key[key]
                # Update only Windows' volatile inventory metadata. Preserve
                # the existing SMART identity, payload, partition result and UI cache.
                number_value = row.get("Number")
                if number_value is not None:
                    device.windows_disk_number = int(number_value)
                device.partition_style = str(row.get("PartitionStyle") or device.partition_style or "Unknown")
                device.bus_type = str(row.get("BusType") or device.bus_type or "")
                device.operational_status = str(row.get("OperationalStatus") or device.operational_status or "")
                device.is_offline = bool(row.get("IsOffline"))
                device.is_read_only = bool(row.get("IsReadOnly"))
                device.logical_sector_size = int(row.get("LogicalSectorSize") or 0)
                device.physical_sector_size = int(row.get("PhysicalSectorSize") or 0)
                device.windows_serial = str(row.get("SerialNumber") or "")
                if row.get("IsBoot") is not None:
                    device.is_boot = bool(row.get("IsBoot"))
                if row.get("IsSystem") is not None:
                    device.is_system = bool(row.get("IsSystem"))
                device.unique_id = str(row.get("UniqueId") or row.get("Guid") or device.unique_id or "")
                device.pnp_device_id = str(row.get("PNPDeviceID") or row.get("Path") or row.get("Location") or device.pnp_device_id or "")
                device.inventory_key = key
                if not device.model:
                    device.model = str(row.get("FriendlyName") or row.get("Model") or "")
                if not device.serial:
                    device.serial = str(row.get("SerialNumber") or "")
                if not device.capacity_bytes:
                    device.capacity_bytes = int(row.get("Size") or 0)
                # Keep direct PhysicalDrive paths aligned if Windows renumbers a disk.
                if "physicaldrive" in str(device.name).lower() and device.windows_disk_number is not None:
                    device.name = str(row.get("DeviceID") or f"\\\\.\\PhysicalDrive{device.windows_disk_number}")
                root = old_items.get(old_index)
                cached = old_cache.get(old_index)
                if cached is not None:
                    new_cache[len(new_devices)] = cached
                if old_index in old_errors:
                    new_errors[len(new_devices)] = old_errors[old_index]
            else:
                device = additions_by_key.get(key)
                if device is None:
                    continue
                root = None

            index = len(new_devices)
            disk_number = device.windows_disk_number
            disk_label = f"HD{disk_number}" if disk_number is not None else "设备"
            name = device.model or device.name or "未知型号"
            if root is None:
                root = QTreeWidgetItem()
            root.setText(0, f"{disk_label}: {name}  ({human_bytes(device.capacity_bytes)})")
            root.setData(0, USER_ROLE, ("disk", index))
            root.setToolTip(
                0,
                f"{device.name}\n型号：{name}\n容量：{human_bytes(device.capacity_bytes)}"
                f"\n总线：{device.bus_type or device.protocol or '未知'}"
                f"\n分区表：{device.partition_style or '未知'}"
                f"\nSMART：{'可用' if device.smart_supported else '不可用'}"
                "\n单击：切换 / 查看缓存；双击：重新读取该磁盘",
            )
            for child_index in range(root.childCount()):
                child = root.child(child_index)
                child_data = child.data(0, USER_ROLE)
                if child_data and child_data[0] == "partition":
                    child.setData(0, USER_ROLE, ("partition", index, int(child_data[2])))
            new_devices.append(device)
            new_items[index] = root
            new_index_by_key[key] = index

        added_count = sum(1 for device in new_devices if device_identity_key(device) not in old_by_key)
        removed_count = max(len(old_devices) - (len(new_devices) - added_count), 0)
        selected_index = new_index_by_key.get(selected_key) if selected_key else None
        selection_preserved = selected_index is not None

        self.device_list.blockSignals(True)
        self._building_tree = True
        while self.device_list.topLevelItemCount():
            self.device_list.takeTopLevelItem(0)
        for index in range(len(new_devices)):
            self.device_list.addTopLevelItem(new_items[index])
        self._building_tree = False
        self.device_list.blockSignals(False)

        self.devices = new_devices
        self.device_items = new_items
        self.partition_manager_page.set_inventory(
            self.devices, selected_index
        )
        self._device_cache = new_cache
        self._read_errors = new_errors

        if selection_preserved:
            self.current_device_index = selected_index
            self.device_list.blockSignals(True)
            selected_root = new_items[selected_index]
            if (
                selected_partition_index is not None
                and selected_partition_index < selected_root.childCount()
            ):
                self.device_list.setCurrentItem(selected_root.child(selected_partition_index))
            else:
                self.device_list.setCurrentItem(selected_root)
            self.device_list.blockSignals(False)
            # Intentionally do not call selection_changed: the selected disk has
            # not changed, so no SMART, partition or file-system read is needed.
        elif new_devices:
            self.current_device_index = None
            self.current_partition_index = None
            self.current_payload = None
            self.current_layout = None
            self.hfsplus_reports = []
            self._clear_workbench()
            self.device_list.blockSignals(True)
            self.device_list.setCurrentItem(new_items[0])
            self.device_list.blockSignals(False)
            self.selection_changed(0)
        else:
            self.current_device_index = None
            self.current_partition_index = None
            self.current_payload = None
            self.current_layout = None
            self.hfsplus_reports = []
            self._clear_workbench()
            self.partition_manager_page.set_inventory([], None)
            self.disk_summary.setText("当前没有检测到已连接的物理磁盘。")
            self.statusBar().showMessage("磁盘设备已全部移除")

        if added_count or removed_count:
            self.statusBar().showMessage(
                f"设备清单已增量更新：新增 {added_count} 个，移除 {removed_count} 个；"
                "其他磁盘的缓存与显示结果已保留。",
                8000,
            )
        elif new_devices:
            self.statusBar().showMessage("设备清单无变化；未重新读取现有磁盘。", 5000)

    def _on_device_inventory_failed(self, message):
        self.statusBar().showMessage(f"设备清单增量更新失败：{message}", 10000)

    def _on_device_inventory_finished(self, worker):
        if self._device_inventory_thread is worker:
            self._device_inventory_thread = None
        if not self._closing:
            self.device_list.setEnabled(True)
        if self._device_change_pending and not self._closing:
            QTimer.singleShot(150, self._run_pending_device_change_scan)

    def _build_menus_and_toolbar(self):
        file_menu = self.menuBar().addMenu("文件(&F)")
        file_menu.addAction("退出", self.close)

        disk_menu = self.menuBar().addMenu("磁盘(&D)")
        disk_menu.addAction("扫描磁盘", self.scan)

        view_menu = self.menuBar().addMenu("查看(&V)")
        view_menu.addAction("分区参数", lambda: self.detail_tabs.setCurrentIndex(0))
        view_menu.addAction("浏览文件", lambda: self.detail_tabs.setCurrentIndex(1))
        view_menu.addAction("只读扇区预览", lambda: self.detail_tabs.setCurrentIndex(2))
        view_menu.addAction("健康信息", lambda: self.detail_tabs.setCurrentIndex(3))

        self.partition_menu = self.menuBar().addMenu("分区(&P)")
        self.partition_menu_actions = {}

        help_menu = self.menuBar().addMenu("帮助(&H)")
        help_menu.addAction("安全模式说明", self._show_safety_help)

        self.toolbar = QToolBar("常用操作", self)
        self.toolbar.setMovable(False)
        self.addToolBar(self.toolbar)
        self.scan_action = QAction("扫描磁盘", self)
        self.scan_action.triggered.connect(self.scan)
        self.toolbar.addAction(self.scan_action)

        self.partition_action = QAction("分区", self)
        self.partition_action.setToolTip("打开独立分区管理工作区")
        self.partition_action.triggered.connect(self.show_partition_manager)
        self.toolbar.addAction(self.partition_action)

    def _build_workbench(self):
        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(6, 5, 6, 5)
        root.setSpacing(5)

        self.main_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.main_splitter.setChildrenCollapsible(False)

        left_panel = QWidget()
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(3)
        left_title = QLabel("物理磁盘 / 分区")
        left_title.setObjectName("panelTitle")
        left_layout.addWidget(left_title)

        self.device_list = QTreeWidget()
        self.device_list.setColumnCount(1)
        self.device_list.setHeaderLabels(["磁盘与分区"])
        self.device_list.setMinimumWidth(255)
        self.device_list.setUniformRowHeights(True)
        self.device_list.setIndentation(18)
        self.device_list.currentItemChanged.connect(self._tree_selection_changed)
        self.device_list.itemDoubleClicked.connect(self._tree_item_double_clicked)
        self.device_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.device_list.customContextMenuRequested.connect(self._show_disk_context_menu)
        left_layout.addWidget(self.device_list)
        left_panel.setMinimumWidth(255)
        left_panel.setMaximumWidth(360)
        self.main_splitter.addWidget(left_panel)

        right_panel = QWidget()
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(5, 0, 0, 0)
        right_layout.setSpacing(4)

        self.disk_summary = QLabel("正在自动识别磁盘……")
        self.disk_summary.setObjectName("diskSummary")
        self.disk_summary.setWordWrap(True)
        right_layout.addWidget(self.disk_summary)

        self.partition_map = PartitionMap()
        self.partition_map.setFixedHeight(60)
        self.partition_map.segment_selected.connect(self._on_disk_map_segment_selected)
        self.partition_map.new_partition_requested.connect(self._on_disk_map_create_partition)
        right_layout.addWidget(self.partition_map)

        self.detail_tabs = QTabWidget()
        self.detail_tabs.setDocumentMode(True)
        self._build_partition_tab()
        self._build_file_tab()
        self._build_sector_tab()
        self._build_smart_tab()
        right_layout.addWidget(self.detail_tabs, 1)

        self.main_splitter.addWidget(right_panel)
        self.main_splitter.setStretchFactor(0, 0)
        self.main_splitter.setStretchFactor(1, 1)
        self.main_splitter.setSizes([285, 1100])
        root.addWidget(self.main_splitter, 1)

        self.workbench_page = central
        self.partition_manager_page = PartitionManagerPage(self)
        self.partition_manager_page.return_requested.connect(
            self.show_detection_workbench
        )
        self.partition_manager_page.disk_selected.connect(
            self._on_partition_manager_disk_selected
        )
        self.partition_manager_page.operation_availability_changed.connect(
            self._sync_partition_menu_actions
        )

        for label, description, unavailable_reason in (
            self.partition_manager_page.partition_menu_operations
        ):
            action = self.partition_menu.addAction(label)
            action.setEnabled(False)
            action.setToolTip(
                f"{description}\\n当前不可用：{unavailable_reason}"
            )
            action.triggered.connect(
                lambda checked=False, operation_label=label:
                    self.partition_manager_page.trigger_operation(operation_label)
            )
            self.partition_menu_actions[label] = action

        self.workspace_stack = QStackedWidget(self)
        self.workspace_stack.addWidget(self.workbench_page)
        self.workspace_stack.addWidget(self.partition_manager_page)
        self.workspace_stack.setCurrentWidget(self.workbench_page)
        self.setCentralWidget(self.workspace_stack)

    def show_partition_manager(self):
        self.partition_manager_page.set_inventory(
            self.devices, self.current_device_index
        )
        if self.current_device_index is not None:
            cached = self._device_cache.get(self.current_device_index)
            if cached is not None:
                self.partition_manager_page.set_disk_data(
                    self.current_device_index,
                    self.devices[self.current_device_index],
                    cached.get("layout") or {},
                )
            elif self.current_device_index < len(self.devices):
                self.partition_manager_page.set_loading(
                    self.current_device_index,
                    self.devices[self.current_device_index],
                )
        self.workspace_stack.setCurrentWidget(self.partition_manager_page)
        self.statusBar().showMessage("已进入分区管理工作区")

    def show_detection_workbench(self):
        self.workspace_stack.setCurrentWidget(self.workbench_page)
        self.statusBar().showMessage("已返回磁盘检测工作台")

    def _on_partition_manager_disk_selected(self, index):
        self.selection_changed(int(index))

    def _sync_partition_menu_actions(self, availability):
        states = availability if isinstance(availability, dict) else {}
        for label, action in self.partition_menu_actions.items():
            enabled = bool(states.get(label, False))
            action.setEnabled(enabled)
            if label == "建新分区" and enabled:
                action.setToolTip(
                    "仅生成经几何校验的 GPT 新建分区预览方案；加入操作队列不会写入磁盘。"
                )

    def _build_partition_tab(self):
        page = QWidget()
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(5, 7, 5, 5)
        page_layout.setSpacing(0)

        # The blank area previously belonged to the partition table's viewport.
        # Put the table and property panel in a real vertical splitter so users
        # can choose how much height each workspace receives.
        self.partition_vertical_splitter = QSplitter(Qt.Orientation.Vertical, page)
        self.partition_vertical_splitter.setObjectName("partitionVerticalSplitter")
        self.partition_vertical_splitter.setChildrenCollapsible(False)
        self.partition_vertical_splitter.setHandleWidth(10)
        self.partition_vertical_splitter.setOpaqueResize(True)

        partition_panel = QWidget()
        partition_layout = QVBoxLayout(partition_panel)
        partition_layout.setContentsMargins(0, 0, 0, 4)
        partition_layout.setSpacing(3)

        partition_title = QLabel("分区列表")
        partition_title.setObjectName("panelTitle")
        partition_layout.addWidget(partition_title)

        self.partition_table = QTableWidget(0, 7)
        self.partition_table.setHorizontalHeaderLabels([
            "卷标 / 分区类型",
            "文件系统",
            "起始 LBA",
            "容量",
            "已用",
            "可用",
            "属性",
        ])
        self.partition_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.partition_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.partition_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.partition_table.setAlternatingRowColors(True)
        self.partition_table.horizontalHeader().setStretchLastSection(True)
        for col, width in enumerate((235, 145, 120, 130, 130, 130)):
            self.partition_table.setColumnWidth(col, width)
        self.partition_table.currentCellChanged.connect(self._partition_table_row_changed)
        partition_layout.addWidget(self.partition_table, 1)
        partition_panel.setMinimumHeight(125)

        property_panel = QWidget()
        property_layout = QVBoxLayout(property_panel)
        property_layout.setContentsMargins(0, 4, 0, 0)
        property_layout.setSpacing(3)

        property_header = QHBoxLayout()
        self.property_title = QLabel("分区参数")
        self.property_title.setObjectName("panelTitle")
        property_header.addWidget(self.property_title)
        property_header.addStretch(1)
        self.property_hint = QLabel("选择上方分区查看属性")
        self.property_hint.setObjectName("subtleText")
        property_header.addWidget(self.property_hint)
        property_layout.addLayout(property_header)

        self.details = QTableWidget(0, 2)
        self.details.setHorizontalHeaderLabels(["属性", "读取结果"])
        self.details.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.details.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.details.setAlternatingRowColors(True)
        self.details.horizontalHeader().setStretchLastSection(True)
        self.details.setColumnWidth(0, 210)
        property_layout.addWidget(self.details, 1)
        property_panel.setMinimumHeight(150)

        self.partition_vertical_splitter.addWidget(partition_panel)
        self.partition_vertical_splitter.addWidget(property_panel)
        self.partition_vertical_splitter.setStretchFactor(0, 3)
        self.partition_vertical_splitter.setStretchFactor(1, 2)
        self.partition_vertical_splitter.setSizes([290, 280])
        page_layout.addWidget(self.partition_vertical_splitter, 1)

        self.detail_tabs.addTab(page, "分区参数")

    def _build_file_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(5, 7, 5, 5)
        layout.setSpacing(5)

        self.file_summary = QLabel(
            "先在左侧选择一个分区。已挂载卷可逐层浏览目录；HFS+ / HFSX 显示只读目录元数据。"
        )
        self.file_summary.setWordWrap(True)
        self.file_summary.setObjectName("subtleText")
        layout.addWidget(self.file_summary)

        navigation = QHBoxLayout()
        navigation.setSpacing(5)
        self.file_back_button = QPushButton("返回")
        self.file_back_button.clicked.connect(self._browser_back)
        self.file_up_button = QPushButton("上级")
        self.file_up_button.clicked.connect(self._browser_up)
        self.file_refresh_button = QPushButton("刷新")
        self.file_refresh_button.clicked.connect(self._browser_refresh)
        self.file_open_button = QPushButton("用系统程序打开")
        self.file_open_button.clicked.connect(self._open_selected_file)
        self.file_preview_button = QPushButton("文本预览")
        self.file_preview_button.clicked.connect(self._preview_selected_file)
        self.file_path_edit = QLineEdit()
        self.file_path_edit.setPlaceholderText("目录路径")
        self.file_path_edit.returnPressed.connect(self._browser_go_to_path)
        self.file_go_button = QPushButton("转到")
        self.file_go_button.clicked.connect(self._browser_go_to_path)
        navigation.addWidget(self.file_back_button)
        navigation.addWidget(self.file_up_button)
        navigation.addWidget(self.file_refresh_button)
        navigation.addWidget(self.file_open_button)
        navigation.addWidget(self.file_preview_button)
        navigation.addWidget(self.file_path_edit, 1)
        navigation.addWidget(self.file_go_button)
        layout.addLayout(navigation)

        search_row = QHBoxLayout()
        self.file_search_edit = QLineEdit()
        self.file_search_edit.setPlaceholderText("输入文件名或文件夹名，按 Enter 或点击“搜索”开始")
        self.file_search_edit.returnPressed.connect(self._search_windows_volume)
        self.file_search_button = QPushButton("搜索")
        self.file_search_button.clicked.connect(self._search_windows_volume)
        self.file_index_button = QPushButton("建立 / 重建 NTFS 索引")
        self.file_index_button.setToolTip(
            "建立或重建只读 MFT 快照索引，索引保存在 Windows 系统盘。"
            "即使卷未启用 USN Journal，也允许建立快照；此时不支持增量同步。"
        )
        self.file_index_button.clicked.connect(self._rebuild_ntfs_index)
        self.file_index_button.setEnabled(False)
        self.file_search_clear_button = QPushButton("清除搜索")
        self.file_search_clear_button.clicked.connect(self._clear_file_search)
        search_row.addWidget(self.file_search_edit, 1)
        search_row.addWidget(self.file_search_button)
        search_row.addWidget(self.file_index_button)
        search_row.addWidget(self.file_search_clear_button)
        layout.addLayout(search_row)

        search_progress_row = QHBoxLayout()
        self.file_search_progress = QProgressBar()
        self.file_search_progress.setObjectName("fileSearchProgress")
        self.file_search_progress.setTextVisible(False)
        self.file_search_progress.setRange(0, 1)
        self.file_search_progress.setValue(0)
        self.file_search_progress.setVisible(False)
        self.file_search_progress_label = QLabel("搜索尚未开始")
        self.file_search_progress_label.setObjectName("subtleText")
        self.file_search_progress_label.setMinimumWidth(190)
        self.file_search_cancel_button = QPushButton("取消搜索")
        self.file_search_cancel_button.clicked.connect(self._cancel_file_search)
        self.file_search_cancel_button.setEnabled(False)
        self.file_search_cancel_button.setVisible(False)
        search_progress_row.addWidget(self.file_search_progress, 1)
        search_progress_row.addWidget(self.file_search_progress_label)
        search_progress_row.addWidget(self.file_search_cancel_button)
        layout.addLayout(search_progress_row)

        self.file_id_hint = QLabel(
            "图标区分文件类型。文件 ID / CNID 是文件系统内部编号，用于关联对象与元数据；不是路径，也不是全局唯一编号。"
        )
        self.file_id_hint.setObjectName("subtleText")
        self.file_id_hint.setWordWrap(True)
        layout.addWidget(self.file_id_hint)

        self.file_table = FileResultsTable(0, 7)
        self.file_table.setHorizontalHeaderLabels([
            "类型", "名称", "大小 / 子项", "修改时间", "创建时间", "属性", "文件 ID / CNID"
        ])
        created_header = self.file_table.horizontalHeaderItem(4)
        created_header.setToolTip(
            "Windows 使用文件系统提供的创建时间；HFS+ / HFSX 使用 Catalog createDate。"
            "接口没有提供时显示未知。"
        )
        id_header = self.file_table.horizontalHeaderItem(6)
        id_header.setToolTip(
            "Windows 已挂载卷：文件 ID（由文件系统/Windows 文件索引提供）。"
            "HFS+ / HFSX：CNID（Catalog Node ID）。"
            "用于区分文件系统对象、关联目录及元数据；不是路径，也不是跨磁盘全局唯一值。"
        )
        self.file_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.file_table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.file_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.file_table.setSortingEnabled(False)
        self.file_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.file_table.customContextMenuRequested.connect(self._show_file_context_menu)
        self.copy_files_action = QAction("复制", self)
        self.copy_files_action.setShortcut("Ctrl+C")
        self.copy_files_action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.copy_files_action.triggered.connect(self._copy_selected_files)
        self.paste_files_action = QAction("粘贴", self)
        self.paste_files_action.setShortcut("Ctrl+V")
        self.paste_files_action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.paste_files_action.triggered.connect(self._paste_files)
        self.delete_files_action = QAction("移至回收站", self)
        self.delete_files_action.setShortcut("Delete")
        self.delete_files_action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.delete_files_action.triggered.connect(self._delete_selected_files)
        self.copy_path_action = QAction("复制路径", self)
        self.copy_path_action.triggered.connect(self._copy_selected_paths)
        for action in (self.copy_files_action, self.paste_files_action,
                       self.delete_files_action, self.copy_path_action):
            self.file_table.addAction(action)
        self.file_table.setAlternatingRowColors(True)
        self.file_table.horizontalHeader().setStretchLastSection(True)
        for col, width in enumerate((90, 250, 135, 155, 155, 160)):
            self.file_table.setColumnWidth(col, width)
        self.file_table.cellDoubleClicked.connect(self._browser_item_activated)
        self.file_table.currentCellChanged.connect(self._browser_item_selected)

        self.file_vertical_splitter = QSplitter(Qt.Orientation.Vertical, page)
        self.file_vertical_splitter.setObjectName("fileBrowserSplitter")
        self.file_vertical_splitter.setChildrenCollapsible(False)
        self.file_vertical_splitter.setHandleWidth(8)
        self.file_vertical_splitter.addWidget(self.file_table)

        preview_panel = QWidget()
        preview_layout = QVBoxLayout(preview_panel)
        preview_layout.setContentsMargins(0, 4, 0, 0)
        preview_label = QLabel("文件信息 / 文本预览")
        preview_label.setObjectName("panelTitle")
        preview_layout.addWidget(preview_label)
        self.file_preview = QPlainTextEdit()
        self.file_preview.setReadOnly(True)
        self.file_preview.setPlaceholderText(
            "单击文件查看属性；双击文件夹进入目录；双击普通文件调用 Windows 默认关联程序。"
            "可在文件列表中使用右键菜单或 Ctrl+C / Ctrl+V / Delete。"
        )
        preview_layout.addWidget(self.file_preview, 1)
        self.file_vertical_splitter.addWidget(preview_panel)
        self.file_vertical_splitter.setStretchFactor(0, 3)
        self.file_vertical_splitter.setStretchFactor(1, 2)
        self.file_vertical_splitter.setSizes([390, 180])
        layout.addWidget(self.file_vertical_splitter, 1)

        self.file_back_button.setEnabled(False)
        self.file_up_button.setEnabled(False)
        self.file_refresh_button.setEnabled(False)
        self.file_go_button.setEnabled(False)
        self.file_path_edit.setEnabled(False)
        self.file_open_button.setEnabled(False)
        self.file_preview_button.setEnabled(False)
        self.file_search_edit.setEnabled(False)
        self.file_search_clear_button.setEnabled(False)
        self.detail_tabs.addTab(page, "浏览文件")

    def _build_sector_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(8, 8, 8, 8)
        note = QLabel(
            "只读扇区预览工作区\n\n"
            "当前版本已读取分区表和文件系统元数据，但尚未开放通用 LBA 十六进制浏览。\n"
            "后续会提供按扇区 / 偏移读取、十六进制与 ASCII 对照显示。\n"
            "本工作区不会提供扇区写入、覆盖或编辑功能。"
        )
        note.setWordWrap(True)
        note.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        note.setObjectName("subtleText")
        layout.addWidget(note)
        self.sector_view = QPlainTextEdit()
        self.sector_view.setReadOnly(True)
        self.sector_view.setPlaceholderText("只读扇区预览尚未开放。")
        self.sector_view.setPlainText("安全策略：禁止直接向源磁盘写入扇区。")
        layout.addWidget(self.sector_view, 1)
        self.detail_tabs.addTab(page, "扇区预览（只读）")

    def _build_smart_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(9, 8, 9, 8)
        layout.setSpacing(7)

        self.smart_model = QLabel("尚未读取 SMART 设备")
        self.smart_model.setObjectName("smartModel")
        self.smart_model.setWordWrap(True)
        layout.addWidget(self.smart_model)

        identity = QHBoxLayout()
        self.smart_windows_serial = QLabel("Windows 报告序列号：设备未提供")
        self.smart_serial = QLabel("SMART 硬盘序列号：设备未提供")
        self.smart_firmware = QLabel("固件：设备未提供")
        self.smart_windows_serial.setObjectName("smartIdentity")
        self.smart_serial.setObjectName("smartIdentity")
        self.smart_firmware.setObjectName("smartIdentity")
        identity.addWidget(self.smart_windows_serial)
        identity.addSpacing(20)
        identity.addWidget(self.smart_serial)
        identity.addSpacing(20)
        identity.addWidget(self.smart_firmware)
        identity.addStretch(1)
        layout.addLayout(identity)

        top = QHBoxLayout()
        top.setSpacing(9)

        health_panel = QFrame()
        health_panel.setObjectName("smartHealthPanel")
        health_panel.setMinimumWidth(175)
        health_layout = QVBoxLayout(health_panel)
        health_layout.setContentsMargins(12, 10, 12, 10)
        health_label = QLabel("健康状态")
        health_label.setObjectName("smartSmallLabel")
        self.smart_health_value = QLabel("设备未提供")
        self.smart_health_value.setObjectName("smartHealthValue")
        self.smart_health_detail = QLabel("尚未读取")
        self.smart_health_detail.setWordWrap(True)
        self.smart_health_detail.setObjectName("smartSmallLabel")
        temp_label = QLabel("温度")
        temp_label.setObjectName("smartSmallLabel")
        self.smart_temperature_value = QLabel("设备未提供")
        self.smart_temperature_value.setObjectName("smartTemperatureValue")
        health_layout.addWidget(health_label)
        health_layout.addWidget(self.smart_health_value)
        health_layout.addWidget(self.smart_health_detail)
        health_layout.addSpacing(10)
        health_layout.addWidget(temp_label)
        health_layout.addWidget(self.smart_temperature_value)
        health_layout.addStretch(1)
        top.addWidget(health_panel, 1)

        metric_panel = QFrame()
        metric_panel.setObjectName("smartMetricPanel")
        metric_grid = QGridLayout(metric_panel)
        metric_grid.setContentsMargins(8, 6, 8, 6)
        metric_grid.setHorizontalSpacing(12)
        metric_grid.setVerticalSpacing(8)
        self.smart_metric_values = {}
        metric_names = [
            "预计剩余寿命", "可用备用空间", "主机读取量总计", "主机写入量总计",
            "通电时间", "通电次数", "传输模式", "标准", "支持的功能",
        ]
        for index, name in enumerate(metric_names):
            card = QFrame()
            card.setObjectName("smartMetricCard")
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(8, 5, 8, 5)
            caption = QLabel(name)
            caption.setObjectName("smartSmallLabel")
            value = QLabel("设备未提供")
            value.setObjectName("smartMetricValue")
            value.setWordWrap(True)
            card_layout.addWidget(caption)
            card_layout.addWidget(value)
            self.smart_metric_values[name] = value
            metric_grid.addWidget(card, index // 3, index % 3)
        top.addWidget(metric_panel, 4)
        layout.addLayout(top, 2)

        self.smart_attribute_summary = QLabel("SMART 属性读取结果")
        self.smart_attribute_summary.setObjectName("panelTitle")
        layout.addWidget(self.smart_attribute_summary)

        self.smart_detail_tabs = QTabWidget()
        self.smart_detail_tabs.setDocumentMode(True)

        attribute_page = QWidget()
        attribute_layout = QVBoxLayout(attribute_page)
        attribute_layout.setContentsMargins(2, 2, 2, 2)
        self.smart_attributes_table = QTableWidget(0, 5)
        self.smart_attributes_table.setHorizontalHeaderLabels([
            "状态", "ID", "属性名称", "原始数据（十六进制）", "原始数据（十进制）"
        ])
        self.smart_attributes_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.smart_attributes_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.smart_attributes_table.setAlternatingRowColors(True)
        self.smart_attributes_table.horizontalHeader().setStretchLastSection(True)
        for col, width in enumerate((85, 55, 260, 230, 190)):
            self.smart_attributes_table.setColumnWidth(col, width)
        attribute_layout.addWidget(self.smart_attributes_table)
        self.smart_detail_tabs.addTab(attribute_page, "S.M.A.R.T. 属性")

        raw_page = QWidget()
        raw_layout = QVBoxLayout(raw_page)
        raw_layout.setContentsMargins(2, 2, 2, 2)
        self.raw = QPlainTextEdit()
        self.raw.setReadOnly(True)
        self.raw.setPlaceholderText("原始 SMART JSON")
        raw_layout.addWidget(self.raw)
        self.smart_detail_tabs.addTab(raw_page, "原始数据（JSON）")
        layout.addWidget(self.smart_detail_tabs, 5)

        self.smart_summary = QLabel("SMART 数据尚未读取。")
        self.smart_summary.setWordWrap(True)
        self.smart_summary.setObjectName("subtleText")
        layout.addWidget(self.smart_summary)

        self.detail_tabs.addTab(page, "健康信息")

    def _apply_workbench_style(self):
        palette = QPalette()
        palette.setColor(QPalette.ColorRole.Window, QColor("#161b22"))
        palette.setColor(QPalette.ColorRole.WindowText, QColor("#e6edf3"))
        palette.setColor(QPalette.ColorRole.Base, QColor("#0f141b"))
        palette.setColor(QPalette.ColorRole.AlternateBase, QColor("#1d2632"))
        palette.setColor(QPalette.ColorRole.ToolTipBase, QColor("#222c38"))
        palette.setColor(QPalette.ColorRole.ToolTipText, QColor("#f0f4f8"))
        palette.setColor(QPalette.ColorRole.Text, QColor("#e6edf3"))
        palette.setColor(QPalette.ColorRole.Button, QColor("#263241"))
        palette.setColor(QPalette.ColorRole.ButtonText, QColor("#e6edf3"))
        palette.setColor(QPalette.ColorRole.Highlight, QColor("#245b8e"))
        palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
        self.setPalette(palette)

        self.setStyleSheet("""
            QWidget, QMainWindow { background: #161b22; color: #e6edf3; }
            QMenuBar, QToolBar { background: #202833; color: #e6edf3; border-bottom: 1px solid #394656; padding: 4px; }
            QMenuBar::item { padding: 6px 10px; }
            QMenuBar::item:selected, QMenu::item:selected { background: #245b8e; color: #ffffff; }
            QMenu { background: #202833; color: #e6edf3; border: 1px solid #465365; }
            QMenu::item { padding: 6px 22px; }
            QToolButton, QPushButton { background: #2a3543; color: #e6edf3; border: 1px solid #465365; border-radius: 4px; padding: 5px 10px; }
            QToolButton:hover, QPushButton:hover { background: #35465a; border-color: #79b8ff; }
            QToolButton:pressed, QPushButton:pressed { background: #1d4d78; }
            QToolButton:disabled, QPushButton:disabled { color: #748294; background: #202833; }
            #safetyBanner { background: #172d43; color: #c8e1ff; border: 1px solid #31577b; padding: 7px 10px; }
            #diskSummary { background: #202a36; color: #e6edf3; border: 1px solid #3b4858; padding: 8px 10px; font-weight: 600; }
            #panelTitle { color: #d8e5f3; font-weight: 600; padding: 4px 1px; }
            #smartModel { color: #79b8ff; font-size: 29px; font-weight: 500; padding: 1px 4px; }
            #smartIdentity { color: #cbd5e1; font-size: 16px; padding: 0 8px 3px 8px; }
            #smartHealthPanel, #smartMetricPanel { background: #202a36; border: 1px solid #3b4858; border-radius: 7px; }
            #smartMetricCard { background: #263241; border: 1px solid #405064; border-radius: 5px; }
            #smartSmallLabel, #subtleText { color: #9eafc2; }
            #smartHealthValue { color: #56d364; font-size: 27px; font-weight: 700; }
            #smartTemperatureValue { color: #7ee787; font-size: 25px; font-weight: 600; }
            #smartMetricValue { color: #e6edf3; font-size: 16px; font-weight: 600; }
            QTreeWidget { background: #1b232e; color: #e6edf3; border: 1px solid #394656; alternate-background-color: #202a36; outline: 0; }
            QTreeWidget::item { padding: 4px 3px; }
            QTreeWidget::item:hover { background: #2a3b4f; }
            QTreeWidget::item:selected { background: #245b8e; color: #ffffff; }
            QTableWidget, QTableView { background: #171e28; color: #e6edf3; alternate-background-color: #1d2632; gridline-color: #354252; border: 1px solid #3b4858; selection-background-color: #245b8e; selection-color: #ffffff; outline: 0; }
            QTableWidget::item, QTableView::item { padding: 3px; }
            QTableWidget::item:selected, QTableView::item:selected { background: #245b8e; color: #ffffff; }
            QHeaderView::section { background: #263241; color: #dce6f1; padding: 6px; border: 0; border-right: 1px solid #3a4859; border-bottom: 1px solid #455468; }
            QTabWidget::pane { background: #171e28; border: 1px solid #394656; }
            QTabBar::tab { background: #222c38; color: #b9c7d6; padding: 8px 16px; border: 1px solid #3b4858; }
            QTabBar::tab:hover { background: #2b3949; color: #ffffff; }
            QTabBar::tab:selected { background: #171e28; color: #79b8ff; font-weight: 600; }
            QPlainTextEdit, QTextEdit, QLineEdit { background: #0f141b; color: #dce6f1; border: 1px solid #3b4858; selection-background-color: #245b8e; }
            QComboBox, QSpinBox, QDoubleSpinBox, QDateEdit { background: #202a36; color: #e6edf3; border: 1px solid #465365; padding: 5px 7px; }
            QCheckBox, QRadioButton { color: #dce6f1; }
            QProgressBar { background: #222d3a; color: #e6edf3; border: 1px solid #465365; border-radius: 4px; text-align: center; }
            QProgressBar::chunk { background: #3478c8; }
            QSplitter#partitionVerticalSplitter::handle:vertical { background: #394656; border-top: 1px solid #566579; border-bottom: 1px solid #566579; margin: 1px 0; }
            QSplitter#partitionVerticalSplitter::handle:vertical:hover { background: #3478c8; }
            QScrollBar:vertical { background: #171e28; width: 12px; margin: 0; }
            QScrollBar:horizontal { background: #171e28; height: 12px; margin: 0; }
            QScrollBar::handle:vertical, QScrollBar::handle:horizontal { background: #48586b; border-radius: 5px; min-height: 24px; min-width: 24px; }
            QScrollBar::handle:vertical:hover, QScrollBar::handle:horizontal:hover { background: #627d9d; }
            QScrollBar::add-line, QScrollBar::sub-line { background: #202a36; border: 0; width: 0; height: 0; }
            QToolTip { background: #202a36; color: #f0f4f8; border: 1px solid #607086; padding: 4px; }
            QStatusBar { background: #202833; color: #aebdce; border-top: 1px solid #354151; }
        """)

    def _show_safety_help(self):
        self.statusBar().showMessage(
            "原始扇区、分区表和文件系统元数据始终只读；已挂载 Windows 卷的文件复制/粘贴会写入文件，"
            "移至回收站前会要求确认。不会格式化、修复或改写分区结构。",
            8000,
        )

    def scan(self):
        # This is the explicit full scan action. It is intentionally separate
        # from hot-plug reconciliation and may rebuild the complete inventory.
        if self._device_inventory_thread is not None:
            self.statusBar().showMessage("正在更新设备清单，请稍后再执行完整扫描。")
            return
        if self._discovery_thread is not None and self._discovery_thread.isRunning():
            return
        running = list(self._read_workers)
        if running:
            self.statusBar().showMessage(
                "仍有磁盘正在读取；请等待当前读取结束后再重新扫描磁盘清单。"
            )
            return

        self.scan_action.setEnabled(False)
        self.devices = []
        self.device_items.clear()
        self._device_cache.clear()
        self._read_errors.clear()
        self.current_device_index = None
        self.current_partition_index = None
        self.current_payload = None
        self.current_layout = None
        self.hfsplus_reports = []
        self.device_list.blockSignals(True)
        self.device_list.clear()
        self.device_list.blockSignals(False)
        self._clear_workbench()
        self.disk_summary.setText("正在扫描 Windows 物理磁盘……")
        self.statusBar().showMessage("正在识别磁盘，请稍候……")

        self._discovery_thread = DiscoveryWorker(self)
        self._discovery_thread.devices_ready.connect(self._on_devices_found)
        self._discovery_thread.failed.connect(self._on_discovery_failed)
        self._discovery_thread.finished.connect(self._on_discovery_thread_finished)
        self._discovery_thread.finished.connect(self._discovery_thread.deleteLater)
        self._discovery_thread.start()


    def _on_devices_found(self, devices):
        self.devices = devices or []
        self.scan_action.setEnabled(True)
        self.device_list.blockSignals(True)
        self.device_list.clear()
        self.device_items.clear()

        for index, device in enumerate(self.devices):
            disk_no = device.windows_disk_number
            disk_label = f"HD{disk_no}" if disk_no is not None else "设备"
            name = device.model or device.name or "未知型号"
            root = QTreeWidgetItem([
                f"{disk_label}: {name}  ({human_bytes(device.capacity_bytes)})"
            ])
            root.setData(0, USER_ROLE, ("disk", index))
            root.setToolTip(
                0,
                f"{device.name}\n型号：{name}\n容量：{human_bytes(device.capacity_bytes)}"
                f"\n总线：{device.bus_type or device.protocol or '未知'}"
                f"\n分区表：{device.partition_style or '未知'}"
                f"\nSMART：{'可用' if device.smart_supported else '不可用'}"
                "\n单击：切换 / 查看缓存；双击：重新读取该磁盘",
            )
            self.device_list.addTopLevelItem(root)
            self.device_items[index] = root

        if not self.devices:
            self.device_list.blockSignals(False)
            self.disk_summary.setText("没有发现 Windows 可枚举的物理磁盘。")
            self.statusBar().showMessage("未发现物理磁盘")
            return

        # Avoid currentItemChanged causing a duplicate first read.
        self.device_list.setCurrentItem(self.device_items[0])
        self.device_list.blockSignals(False)
        self.selection_changed(0)


    def _show_disk_context_menu(self, position):
        item = self.device_list.itemAt(position)
        if item is None:
            return
        data = item.data(0, USER_ROLE)
        if not data or data[0] != "disk":
            return
        disk_index = int(data[1])
        if disk_index < 0 or disk_index >= len(self.devices):
            return
        self.device_list.setCurrentItem(item)
        device = self.devices[disk_index]
        menu = QMenu(self)
        eject_action = menu.addAction("安全弹出设备")
        allowed, reason = can_safely_eject_device(device)
        eject_worker_busy = self._eject_worker is not None and self._eject_worker.isRunning()
        read_worker = self._read_workers.get(disk_index)
        disk_read_busy = read_worker is not None and read_worker.isRunning()
        busy = eject_worker_busy or disk_read_busy
        eject_action.setEnabled(allowed and not busy)
        eject_action.setToolTip(
            "磁盘正在读取，暂不能弹出。"
            if disk_read_busy else
            reason if not allowed else "请求 Windows 安全移除该 USB / SD / MMC 设备"
        )
        refresh_action = menu.addAction("重新读取磁盘")
        refresh_action.setEnabled(not busy)
        eject_action.triggered.connect(
            lambda checked=False, index=disk_index: self._request_safe_eject(index)
        )
        refresh_action.triggered.connect(
            lambda checked=False, index=disk_index: self.selection_changed(index, force_refresh=True)
        )
        menu.exec(self.device_list.viewport().mapToGlobal(position))

    def _request_safe_eject(self, disk_index):
        if disk_index < 0 or disk_index >= len(self.devices):
            return
        device = self.devices[disk_index]
        allowed, reason = can_safely_eject_device(device)
        if not allowed:
            QMessageBox.warning(self, "不能弹出此设备", reason)
            return
        if self._eject_worker is not None and self._eject_worker.isRunning():
            self.statusBar().showMessage("另一个设备正在执行安全弹出。")
            return
        answer = QMessageBox.warning(
            self,
            "安全弹出设备",
            f"准备安全弹出以下设备：\n{device.model or device.name}\n"
            f"Windows 磁盘编号：{device.windows_disk_number}\n\n"
            "请先关闭该磁盘上的文件、资源管理器窗口和正在运行的程序。"
            "如果 Windows 检测到设备仍被占用，将拒绝弹出。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.statusBar().showMessage(f"正在请求安全弹出：{device.model or device.name}")
        worker = SafeEjectWorker(int(device.windows_disk_number), self)
        self._eject_worker = worker
        worker.completed.connect(self._on_safe_eject_completed)
        worker.finished.connect(self._on_safe_eject_worker_finished)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_safe_eject_completed(self, disk_number, success, message):
        self._pending_disk_rescan = bool(success)
        if success:
            QMessageBox.information(self, "安全弹出", message)
        else:
            QMessageBox.warning(self, "无法弹出设备", message)
        self.statusBar().showMessage(message, 10000)

    def _on_safe_eject_worker_finished(self):
        self._eject_worker = None
        if self._pending_disk_rescan:
            self._pending_disk_rescan = False
            self._device_change_pending = True
            self._device_change_timer.start(900)
        elif self._device_change_pending and not self._closing:
            QTimer.singleShot(200, self._run_pending_device_change_scan)

    def _tree_selection_changed(self, current, previous):
        if self._building_tree or current is None:
            return
        data = current.data(0, USER_ROLE)
        if not data:
            return
        if data[0] == "disk":
            # A single click switches to this disk; existing results are reused.
            self.selection_changed(int(data[1]))
        elif data[0] == "partition":
            disk_index = int(data[1])
            part_index = int(data[2])
            if disk_index == self.current_device_index and self.current_layout is not None:
                self._select_partition(part_index, sync_tree=False)

    def _tree_item_double_clicked(self, item, column):
        data = item.data(0, USER_ROLE)
        if not data or data[0] != "disk":
            return
        # Only a double-click on the physical-disk root forces a fresh read.
        self.selection_changed(int(data[1]), force_refresh=True)

    def selection_changed(self, index: int, force_refresh: bool = False):
        if index < 0 or index >= len(self.devices):
            return

        previous_index = self.current_device_index
        self.current_device_index = index
        device = self.devices[index]

        active_worker = self._read_workers.get(index)
        if active_worker is not None and active_worker.isRunning():
            if previous_index != index and self.current_layout is not None:
                self.current_partition_index = None
                self.current_payload = None
                self.current_layout = None
                self.hfsplus_reports = []
                self._clear_workbench()
            self.disk_summary.setText(
                f"{device.model or device.name} · {human_bytes(device.capacity_bytes)} · 正在读取……"
            )
            self.statusBar().showMessage(
                f"{device.model or device.name} 正在读取；不会重复启动读取任务。"
            )
            return

        cached = self._device_cache.get(index)
        if cached is not None and not force_refresh:
            self._display_device_result(index, cached)
            self.statusBar().showMessage(
                f"已切换到缓存结果：{device.model or device.name}。单击不重新读取，双击可刷新。"
            )
            return

        if previous_index != index and not force_refresh:
            self.current_partition_index = None
            self.current_payload = None
            self.current_layout = None
            self.hfsplus_reports = []
            self._clear_workbench()

        if not force_refresh:
            root_item = self.device_items.get(index)
            if root_item is not None:
                self._building_tree = True
                root_item.takeChildren()
                self._building_tree = False
        else:
            # Keep the previous successful content visible until refresh finishes.
            self.statusBar().showMessage(
                f"正在重新读取 {device.model or device.name}……"
            )

        self.disk_summary.setText(
            f"{device.model or device.name} · {human_bytes(device.capacity_bytes)} · "
            f"{device.bus_type or device.protocol or '总线未知'} · "
            f"{'正在重新读取……' if force_refresh else '正在读取……'}"
        )
        if self.workspace_stack.currentWidget() is self.partition_manager_page:
            self.partition_manager_page.set_loading(index, device)
        self._start_device_read(index, force_refresh=force_refresh)

    def _start_device_read(self, index: int, force_refresh: bool = False):
        if index < 0 or index >= len(self.devices):
            return
        existing = self._read_workers.get(index)
        if existing is not None and existing.isRunning():
            return

        device = self.devices[index]
        cached_payload = None if force_refresh else getattr(device, "cached_payload", None)
        if cached_payload is not None:
            device.cached_payload = None

        worker = DeviceReadWorker(device, cached_payload, self)
        self._read_workers[index] = worker
        worker.data_ready.connect(
            lambda payload, layout, smart_error, reports, disk_index=index, worker_ref=worker:
                self._on_device_data_ready(
                    disk_index, worker_ref, payload, layout, smart_error, reports
                )
        )
        worker.failed.connect(
            lambda message, disk_index=index:
                self._on_device_read_failed(disk_index, message)
        )
        worker.finished.connect(
            lambda disk_index=index, worker_ref=worker:
                self._on_read_thread_finished(disk_index, worker_ref)
        )
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_device_data_ready(
        self, index, worker, payload, layout, smart_error, hfsplus_reports
    ):
        # Cache every completed disk result, even when the user has switched away.
        # Stale worker responses must never overwrite another disk's visible state.
        if self._read_workers.get(index) is not worker:
            return
        result = {
            "payload": payload or {},
            "layout": layout or {},
            "smart_error": smart_error or "",
            "hfsplus_reports": hfsplus_reports or [],
        }
        self._device_cache[index] = result
        self._read_errors.pop(index, None)

        if index != self.current_device_index:
            return
        self._display_device_result(index, result)

    def _display_device_result(self, index: int, result: dict[str, Any]):
        if index < 0 or index >= len(self.devices) or index != self.current_device_index:
            return

        device = self.devices[index]
        payload = result.get("payload") or {}
        layout = result.get("layout") or {}
        smart_error = result.get("smart_error") or ""
        hfsplus_reports = result.get("hfsplus_reports") or []

        self.current_payload = payload or None
        self.current_layout = layout
        self.hfsplus_reports = hfsplus_reports
        self.partition_manager_page.set_inventory(
            self.devices, self.current_device_index
        )
        self.partition_manager_page.set_disk_data(index, device, layout)

        self._update_disk_summary(device, payload, layout, smart_error)
        self._populate_disk_map(layout, device)
        self._populate_smart(payload, smart_error, device)
        self._populate_partition_table(layout)
        self._populate_partition_tree(layout)
        self._populate_file_browser(self.hfsplus_reports)

        parts = layout.get("partitions", [])
        if parts:
            # Prefer a mounted NTFS volume so the file browser and MFT index
            # controls are immediately available. Selecting partition 0
            # unconditionally often lands on an unmounted EFI/MSR partition.
            selected_index = next(
                (
                    index for index, part in enumerate(parts)
                    if (
                        (root := windows_root_for_partition(part))
                        and is_ntfs_volume(root)
                    )
                ),
                None,
            )
            if selected_index is None:
                # Keep the browser useful on non-NTFS disks when a mounted
                # Windows volume exists; the NTFS-only index button remains
                # disabled for those filesystems.
                selected_index = next(
                    (
                        index for index, part in enumerate(parts)
                        if windows_root_for_partition(part)
                    ),
                    0,
                )
            self._select_partition(selected_index)
        else:
            self._show_disk_properties(device, payload, layout)

        message = (
            f"读取完成：{device.model or device.name}；"
            f"{len(parts)} 个分区；SMART {'可用' if payload else '不可用'}。"
        )
        self.statusBar().showMessage(message + " 单击切换缓存；双击重新读取。")
        self.disk_summary.setText(
            f"{device.model or device.name} · {human_bytes(device.capacity_bytes)} · "
            f"{device.bus_type or device.protocol or '总线未知'} · "
            f"{layout.get('partition_table_style') or device.partition_style or '未知分区表'} · 读取完成"
        )


    def _update_disk_summary(self, device, payload, layout, smart_error):
        disk_number = layout.get("disk_number", device.windows_disk_number)
        total = layout.get("disk_size") or device.capacity_bytes
        style = layout.get("partition_table_style") or device.partition_style or "未知分区表"
        bus = layout.get("bus_type") or device.bus_type or device.protocol or "未知总线"
        smart_text = "SMART 已读取" if payload else f"SMART 不可用：{smart_error or '设备不支持'}"
        self.disk_summary.setText(
            f"磁盘 {disk_number if disk_number is not None else '?'} · "
            f"{device.model or device.name} · {human_bytes(total)} · "
            f"{style} · {bus} · {smart_text}"
        )

    def _populate_disk_map(self, layout, device):
        layout = layout or {}
        parts = layout.get("partitions", []) or []
        total = int(layout.get("disk_size") or getattr(device, "capacity_bytes", 0) or 0)
        if total <= 0:
            total = sum(max(int(part.get("Size") or 0), 0) for part in parts)
        planning_model = getattr(self.partition_manager_page, "_planning_layout", None)
        verified = bool(planning_model is not None and planning_model.geometry_verified)
        free_extents = planning_model.free_extents() if verified else []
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
            free_extents=free_extents,
            geometry_verified=verified,
            partition_indices=map_partition_indices,
        )

    def _populate_partition_tree(self, layout):
        if self.current_device_index is None:
            return
        root = self.device_items.get(self.current_device_index)
        if root is None:
            return

        parts = layout.get("partitions", []) if layout else []
        self._building_tree = True
        root.takeChildren()
        for part_index, part in enumerate(parts):
            drive = str(part.get("DriveLetter") or "").strip().upper()
            partition_no = part.get("PartitionNumber", part_index + 1)
            role = PartitionMap.partition_role(part)
            fs = (
                part.get("DetectedFileSystem")
                or part.get("FileSystem")
                or part.get("PartitionTypeName")
                or "未识别格式"
            )
            label = part.get("FileSystemLabel") or part.get("PartitionName") or ""
            size = human_bytes(part.get("Size"))
            prefix = f"{drive}: " if drive else ""
            name = f"{prefix}{label or role}  ·  {size}  ·  {fs}"
            child = QTreeWidgetItem([name])
            child.setData(0, USER_ROLE, ("partition", self.current_device_index, part_index))
            child.setToolTip(
                0,
                f"分区编号：{partition_no}\n类型：{role}\n文件系统：{fs}"
                f"\n偏移：{part.get('Offset', 0)} 字节\n容量：{size}",
            )
            root.addChild(child)

        root.setExpanded(True)
        self._building_tree = False

    def _populate_partition_table(self, layout):
        parts = layout.get("partitions", []) if layout else []
        self.partition_table.setRowCount(len(parts))
        logical_sector = int(layout.get("logical_sector_size") or 512)

        for row, part in enumerate(parts):
            drive = str(part.get("DriveLetter") or "").strip().upper()
            name = part.get("FileSystemLabel") or part.get("PartitionName") or PartitionMap.partition_name(part)
            if drive:
                name = f"{drive}:  {name}"
            fs = part.get("DetectedFileSystem") or part.get("FileSystem") or "未知 / 未挂载"
            offset = int(part.get("Offset") or 0)
            start_lba = offset // max(logical_sector, 1)
            size = int(part.get("Size") or 0)
            used = part.get("SizeUsed")
            free = part.get("SizeRemaining")
            flags = []
            if part.get("IsHidden"):
                flags.append("隐藏")
            if part.get("NoDefaultDriveLetter"):
                flags.append("无默认盘符")
            if part.get("IsReadOnly"):
                flags.append("只读")
            if part.get("IsOffline"):
                flags.append("离线")
            type_name = str(part.get("PartitionTypeName") or "")
            if type_name:
                flags.append(type_name)

            values = [
                name,
                fs,
                f"{start_lba:,}",
                human_bytes(size),
                human_bytes(used),
                human_bytes(free),
                "；".join(flags) or "正常",
            ]
            for col, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                item.setData(USER_ROLE, {"kind": "partition", "index": row})
                self.partition_table.setItem(row, col, item)
            self.partition_table.setRowHeight(row, 27)

        planning_model = getattr(self.partition_manager_page, "_planning_layout", None)
        if planning_model is not None and planning_model.geometry_verified:
            try:
                free_extents = planning_model.free_extents()
            except (TypeError, ValueError):
                free_extents = []
            sector = max(int(layout.get("logical_sector_size") or 512), 1)
            minimum_visible_extent = int(0.001 * (1024 ** 3))
            visible_extent_number = 0
            for extent_index, extent in enumerate(free_extents):
                # Keep sub-MiB alignment holes in the geometry model, but do
                # not clutter the user-facing partition list with them.
                if extent.size_bytes < minimum_visible_extent:
                    continue
                visible_extent_number += 1
                table_row = self.partition_table.rowCount()
                self.partition_table.insertRow(table_row)
                values = [
                    f"未分配空间 {visible_extent_number}",
                    "未分配",
                    f"{extent.start_bytes // sector:,}",
                    human_bytes(extent.size_bytes),
                    "—",
                    "—",
                    "可用于新建分区",
                ]
                row_data = {
                    "kind": "free_extent",
                    "index": extent_index,
                    "start_bytes": extent.start_bytes,
                    "size_bytes": extent.size_bytes,
                }
                for col, value in enumerate(values):
                    item = QTableWidgetItem(str(value))
                    item.setData(USER_ROLE, row_data)
                    self.partition_table.setItem(table_row, col, item)
                self.partition_table.setRowHeight(table_row, 27)

        self.partition_table.clearSelection()

    def _partition_table_row_changed(self, row, column, previous_row, previous_column):
        if row < 0 or self.current_layout is None:
            return
        item = self.partition_table.item(row, 0)
        row_data = item.data(USER_ROLE) if item else None
        if isinstance(row_data, dict) and row_data.get("kind") == "free_extent":
            self._show_free_extent_properties(row_data)
            return
        part_index = (
            int(row_data.get("index", row))
            if isinstance(row_data, dict) and row_data.get("kind") == "partition"
            else int(row)
        )
        self._select_partition(part_index)

    def _on_disk_map_segment_selected(self, target):
        if not isinstance(target, dict):
            return
        kind = target.get("kind")
        for row in range(self.partition_table.rowCount()):
            item = self.partition_table.item(row, 0)
            row_data = item.data(USER_ROLE) if item else None
            if not isinstance(row_data, dict):
                continue
            if kind == "partition" and row_data.get("kind") == "partition":
                if int(row_data.get("index", -1)) == int(target.get("index", -2)):
                    self.partition_table.setCurrentCell(row, 0)
                    self.partition_table.selectRow(row)
                    return
            if kind == "free_extent" and row_data.get("kind") == "free_extent":
                if (
                    int(row_data.get("start_bytes", -1)) == int(target.get("start_bytes", -2))
                    and int(row_data.get("size_bytes", -1)) == int(target.get("size_bytes", -2))
                ):
                    self.partition_table.setCurrentCell(row, 0)
                    self.partition_table.selectRow(row)
                    return

    def _show_free_extent_properties(self, target):
        start = int(target.get("start_bytes") or 0)
        size = int(target.get("size_bytes") or 0)
        if size <= 0:
            return
        sector = max(int((self.current_layout or {}).get("logical_sector_size") or 512), 1)
        end = start + size
        creatable = size >= int(0.001 * (1024 ** 3))
        self.current_partition_index = None
        self.partition_map.set_selected_segment({
            "kind": "free_extent",
            "index": int(target.get("index", -1)),
            "start_bytes": start,
            "size_bytes": size,
        })
        self._reset_file_browser("当前选择的是未分配空间，没有文件系统或目录可浏览。")
        rows = [
            ("空间类型", "未分配空间" if creatable else "微小对齐间隙"),
            ("所属磁盘", f"磁盘 {(self.current_layout or {}).get('disk_number', '?')}"),
            ("起始偏移", f"{start:,} 字节"),
            ("结束偏移（不包含）", f"{end:,} 字节"),
            ("起始 LBA", f"{start // sector:,}"),
            ("结束 LBA（不包含）", f"{end // sector:,}"),
            ("容量", f"{human_bytes(size)}（{size:,} 字节）"),
            ("状态", "经验证未分配空间" if creatable else "微小对齐间隙，不提供新建操作"),
        ]
        self._set_property_rows(rows)
        self.property_title.setText("未分配空间参数" if creatable else "微小对齐间隙参数")
        self.property_hint.setText(human_bytes(size))
        self.statusBar().showMessage(
            f"{'未分配空间' if creatable else '微小对齐间隙'} · 起始 LBA {start // sector:,} · {human_bytes(size)}"
        )

    def _on_disk_map_create_partition(self, target):
        if not isinstance(target, dict) or target.get("kind") != "free_extent":
            return
        if int(target.get("size_bytes") or 0) < int(0.001 * (1024 ** 3)):
            self.statusBar().showMessage("微小对齐间隙不能用于新建分区。")
            return
        self.show_partition_manager()
        self.partition_manager_page._plan_create_partition(
            selected_start_bytes=int(target["start_bytes"])
        )

    def _select_partition(self, part_index: int, sync_tree: bool = True):
        parts = (self.current_layout or {}).get("partitions", [])
        if not (0 <= part_index < len(parts)):
            return
        self.current_partition_index = part_index
        part = parts[part_index]
        self.partition_map.set_selected_segment({
            "kind": "partition",
            "index": part_index,
            "start_bytes": int(part.get("Offset") or 0),
            "size_bytes": int(part.get("Size") or 0),
        })
        device = self.devices[self.current_device_index] if self.current_device_index is not None else None
        layout = self.current_layout or {}

        self.partition_table.blockSignals(True)
        self.partition_table.selectRow(part_index)
        self.partition_table.blockSignals(False)

        if sync_tree and self.current_device_index in self.device_items:
            root = self.device_items[self.current_device_index]
            if part_index < root.childCount():
                self._building_tree = True
                self.device_list.setCurrentItem(root.child(part_index))
                self._building_tree = False

        logical_sector = int(layout.get("logical_sector_size") or 512)
        offset = int(part.get("Offset") or 0)
        size = int(part.get("Size") or 0)
        drive = str(part.get("DriveLetter") or "").strip().upper()
        detected_fs = part.get("DetectedFileSystem") or part.get("FileSystem") or "未识别 / 未挂载"
        rows = [
            ("所属磁盘", f"磁盘 {layout.get('disk_number', '?')} · {device.model if device else ''}"),
            ("分区编号", str(part.get("PartitionNumber", part_index + 1))),
            ("盘符", f"{drive}:" if drive else "无盘符"),
            ("卷标 / 分区名称", str(part.get("FileSystemLabel") or part.get("PartitionName") or "无")),
            ("文件系统 / 容器", str(detected_fs)),
            ("文件系统识别来源", str(part.get("FileSystemSource") or "未提供")),
            (
                "识别置信度",
                str((part.get("FilesystemProbe") or {}).get("confidence_label") or "未提供"),
            ),
            (
                "结构验证范围",
                str((part.get("FilesystemProbe") or {}).get("validation_label") or "未提供"),
            ),
            (
                "识别证据",
                "；".join((part.get("FilesystemProbe") or {}).get("evidence") or []) or "无",
            ),
            (
                "当前可用能力",
                "；".join(
                    item for item in (
                        "Windows 挂载卷文件浏览"
                        if (part.get("FilesystemProbe") or {}).get("capabilities", {}).get("windows_volume_browse")
                        else "",
                        "HFS+ Catalog 只读目录元数据"
                        if (part.get("FilesystemProbe") or {}).get("capabilities", {}).get("directory_browse")
                        and str(detected_fs).casefold() in {"apple hfs+", "apple hfsx", "hfs+", "hfsx"}
                        else "",
                    ) if item
                ) or "仅识别；当前无直接文件浏览后端",
            ),
            ("未开放能力", "检查/修复、格式化、扩缩容、克隆、解密、文件恢复和分区写入"),
            ("分区类型", str(part.get("PartitionTypeName") or "未知")),
            ("分区表", str(part.get("PartitionTableStyle") or layout.get("partition_table_style") or "未知")),
            ("分区类型 GUID", str(part.get("PartitionTypeGuid") or part.get("GptType") or "不可用")),
            ("MBR 类型代码", str(part.get("MbrType") or "不适用")),
            ("起始偏移", f"{offset:,} 字节"),
            ("起始 LBA", f"{offset // max(logical_sector, 1):,}"),
            ("分区容量", f"{human_bytes(size)} ({size:,} 字节)"),
            ("逻辑扇区大小", f"{logical_sector} 字节"),
            ("已用空间", human_bytes(part.get("SizeUsed"))),
            ("可用空间", human_bytes(part.get("SizeRemaining"))),
            ("隐藏属性", "是" if part.get("IsHidden") else "否"),
            ("无默认盘符属性", "是" if part.get("NoDefaultDriveLetter") else "否"),
            ("只读属性", "是" if part.get("IsReadOnly") else "否"),
            ("离线属性", "是" if part.get("IsOffline") else "否"),
        ]

        selected_report = None
        for report in self.hfsplus_reports:
            if int(report.get("partition_offset", -1)) == offset:
                selected_report = report
                break
        if selected_report:
            if selected_report.get("error"):
                rows.append(("HFS+ 深度解析", f"失败：{selected_report['error']}"))
            else:
                rows.extend([
                    ("HFS+ 卷名", str(selected_report.get("catalog", {}).get("volume_name", "未知"))),
                    ("HFS+ 卷版本", f"{selected_report.get('filesystem')} v{selected_report.get('version')}"),
                    ("分配块大小", f"{selected_report.get('block_size', 0):,} 字节"),
                    ("总分配块数", f"{selected_report.get('total_blocks', 0):,}"),
                    ("空闲分配块数", f"{selected_report.get('free_blocks', 0):,}"),
                    ("文件数量（卷头）", f"{selected_report.get('file_count', 0):,}"),
                    ("文件夹数量（卷头）", f"{selected_report.get('folder_count', 0):,}"),
                    ("日志状态", "已启用" if selected_report.get("journaled") else "未启用"),
                    ("正常卸载标记", "是" if selected_report.get("clean_unmount") else "否 / 未确认"),
                ])
        self._set_property_rows(rows)
        self.property_title.setText(f"分区 {part.get('PartitionNumber', part_index + 1)} 参数")
        self.property_hint.setText(f"{human_bytes(size)} · {detected_fs}")
        self._configure_file_browser(part, selected_report)
        self.statusBar().showMessage(
            f"已选中分区 {part.get('PartitionNumber', part_index + 1)}：{detected_fs}，"
            f"起始偏移 {offset:,} 字节。"
        )

    def _show_disk_properties(self, device, payload, layout):
        rows = [
            ("型号", device.model or device.name),
            ("Windows 报告序列号", getattr(device, "windows_serial", "") or "不可用"),
            (
                "SMART 硬盘序列号",
                getattr(device, "smart_serial", "") or (payload or {}).get("serial_number") or "不可用",
            ),
            ("物理磁盘编号", str(layout.get("disk_number", device.windows_disk_number))),
            ("磁盘容量", human_bytes(layout.get("disk_size") or device.capacity_bytes)),
            ("接口 / 总线", device.bus_type or device.protocol or "未知"),
            ("分区表", layout.get("partition_table_style") or device.partition_style or "未知"),
            ("逻辑扇区大小", f"{layout.get('logical_sector_size', 512)} 字节"),
            ("物理扇区大小", f"{layout.get('physical_sector_size', 512)} 字节"),
            ("设备状态", device.operational_status or "未知"),
            ("SMART", "已读取" if payload else device.smart_error or "不可用"),
        ]
        self._set_property_rows(rows)

    def _set_property_rows(self, rows):
        self.details.setRowCount(len(rows))
        for row, (name, value) in enumerate(rows):
            self.details.setItem(row, 0, QTableWidgetItem(str(name)))
            self.details.setItem(row, 1, QTableWidgetItem(str(value)))
            self.details.setRowHeight(row, 25)

    def _populate_file_browser(self, reports):
        self._available_hfs_reports = reports or []
        self._reset_file_browser(
            "已读取分区信息。选择一个已挂载分区，或选择可读取的 HFS+ / HFSX 分区开始浏览。"
        )

    def _reset_file_browser(self, message):
        self._browser_generation += 1
        for worker in self._search_workers.values():
            if worker.isRunning():
                worker.requestInterruption()
        self._browser_search_active = False
        self._directory_cache.clear()
        self._browser_kind = "none"
        self._browser_root = ""
        self._browser_ntfs_db_path = ""
        self._browser_path = ""
        self._browser_history = []
        self._browser_report = None
        self.file_table.setRowCount(0)
        self.file_table.set_empty_state("")
        self.file_summary.setText(message)
        self.file_preview.clear()
        self.file_path_edit.clear()
        self.file_path_edit.setEnabled(False)
        self.file_back_button.setEnabled(False)
        self.file_up_button.setEnabled(False)
        self.file_refresh_button.setEnabled(False)
        self.file_go_button.setEnabled(False)
        self.file_open_button.setEnabled(False)
        self.file_preview_button.setEnabled(False)
        self.file_search_edit.clear()
        self.file_search_edit.setEnabled(False)
        self.file_search_button.setEnabled(False)
        self.file_index_button.setEnabled(False)
        self.file_search_clear_button.setEnabled(False)
        self.file_search_progress.setVisible(False)
        self.file_search_cancel_button.setVisible(False)
        self.file_search_cancel_button.setEnabled(False)
        self.file_search_progress_label.setText("搜索尚未开始")

    def _configure_file_browser(self, partition, hfs_report=None):
        self._reset_file_browser("正在准备所选分区的只读文件浏览器……")
        root = windows_root_for_partition(partition)
        if root:
            self._browser_kind = "windows"
            self._browser_root = root
            self._browser_path = root
            self.file_path_edit.setEnabled(True)
            self.file_refresh_button.setEnabled(True)
            self.file_go_button.setEnabled(True)
            self.file_search_edit.setEnabled(True)
            self.file_search_button.setEnabled(True)
            self.file_search_clear_button.setEnabled(True)
            try:
                if is_ntfs_volume(root):
                    self._browser_ntfs_db_path = index_path_for_volume(root)
                    self.file_index_button.setEnabled(True)
                    self.file_index_button.setToolTip(
                        "当前选择的是已挂载 NTFS 卷。可建立/重建完整 MFT 快照；"
                        "USN Journal 未启用时仍可建立，只是不支持增量同步。"
                    )
                else:
                    self._browser_ntfs_db_path = ""
                    self.file_index_button.setEnabled(False)
                    self.file_index_button.setToolTip(
                        "当前卷不是 NTFS，不能建立 MFT 索引；普通目录浏览仍可使用。"
                    )
            except Exception as exc:
                self._browser_ntfs_db_path = ""
                self.file_index_button.setEnabled(False)
                self.file_index_button.setToolTip(
                    f"无法验证当前卷是否为 NTFS：{exc}"
                )
            self._navigate_windows_directory(root, add_history=False)
            return

        if hfs_report and not hfs_report.get("error"):
            self._browser_ntfs_db_path = ""
            self._browser_kind = "hfs"
            self._browser_report = hfs_report
            self._browser_path = "/"
            self.file_path_edit.setEnabled(True)
            self.file_go_button.setEnabled(True)
            self.file_search_edit.setEnabled(False)
            self.file_search_button.setEnabled(False)
            self.file_index_button.setEnabled(False)
            self.file_search_clear_button.setEnabled(False)
            self._navigate_hfs_directory("/", add_history=False)
            return

        if hfs_report and hfs_report.get("error"):
            self.file_summary.setText(
                f"HFS+ / HFSX 元数据读取失败：{hfs_report['error']}。"
                "当前不会挂载或修改该分区。"
            )
        else:
            self.file_summary.setText(
                "该分区没有可用盘符，也没有可用的 HFS+ / HFSX Catalog 元数据。"
                "当前版本不能直接浏览此文件系统；不会擅自挂载、解密或修复。"
            )
        self.file_path_edit.setEnabled(False)
        self.file_go_button.setEnabled(False)

    def _update_browser_navigation(self):
        self.file_path_edit.setText(self._browser_path)
        self.file_back_button.setEnabled(bool(self._browser_history))
        self.file_up_button.setEnabled(
            bool(self._browser_path)
            and self._browser_path.rstrip("\\/") not in {
                self._browser_root.rstrip("\\/"),
                "/",
            }
        )
        self.file_refresh_button.setEnabled(self._browser_kind == "windows")
        self.file_go_button.setEnabled(self._browser_kind in {"windows", "hfs"})

    def _navigate_windows_directory(self, path, add_history=True):
        target = os.path.abspath(os.path.normpath(path))
        if not self._browser_root or not self._path_is_within_root(target, self._browser_root):
            self.file_summary.setText("访问路径超出当前分区范围，已阻止。")
            return

        for worker in self._search_workers.values():
            if worker.isRunning():
                worker.requestInterruption()
        self._browser_search_active = False
        self.file_search_progress.setVisible(False)
        self.file_search_cancel_button.setVisible(False)
        self.file_search_cancel_button.setEnabled(False)
        self.file_search_edit.setEnabled(True)
        self.file_search_button.setEnabled(True)
        if self.file_search_edit.text():
            self.file_search_edit.clear()
        if add_history and self._browser_path and target != self._browser_path:
            self._browser_history.append(self._browser_path)
        self._browser_kind = "windows"
        self._browser_path = target
        self._update_browser_navigation()
        self.file_table.setRowCount(0)
        self.file_table.set_empty_state("")
        self.file_preview.clear()
        self.file_summary.setText(f"正在读取目录：{target}")

        self._browser_generation += 1
        token = self._browser_generation
        cache_key = os.path.normcase(target)
        cached = self._directory_cache.get(cache_key)
        if cached is not None:
            self._directory_cache.move_to_end(cache_key)
            self._on_windows_directory_ready(token, cached)
            self.statusBar().showMessage("已从目录缓存快速打开。")
            return
        worker = DirectoryReadWorker(token, target, self._browser_root, self)
        self._browser_workers[token] = worker
        worker.completed.connect(self._on_windows_directory_ready)
        worker.finished.connect(
            lambda request_token=token, request_worker=worker:
                self._on_directory_worker_finished(request_token, request_worker)
        )
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _search_windows_volume(self):
        query = self.file_search_edit.text().strip()
        if not query:
            self.statusBar().showMessage("请输入要搜索的文件名或文件夹名。")
            self.file_search_edit.setFocus()
            return
        self._start_directory_search(query, force_rebuild=False)

    def _rebuild_ntfs_index(self):
        if self._browser_kind != "windows" or not self._browser_root:
            return
        self._start_directory_search("", force_rebuild=True)

    def _start_directory_search(self, query: str, force_rebuild: bool):
        if self._browser_kind != "windows" or not self._browser_root:
            self.statusBar().showMessage("搜索和 NTFS 索引仅支持已挂载的 Windows 卷。")
            return
        for worker in self._search_workers.values():
            if worker.isRunning():
                worker.requestInterruption()
        self._browser_generation += 1
        token = self._browser_generation
        self._browser_search_active = not force_rebuild
        self.file_table.setRowCount(0)
        self.file_table.set_empty_state("正在重建索引，请稍候……" if force_rebuild else "正在搜索，请稍候……")
        self.file_preview.clear()
        if force_rebuild:
            self.file_summary.setText(
                "正在重新枚举 NTFS MFT 并重建本地索引。此过程只读扫描卷，索引写入 Windows 系统盘……"
            )
        else:
            self.file_summary.setText(
                f"正在搜索：{query}。NTFS 首次使用会先完整枚举 MFT；之后从本地索引查询。"
            )
        self.file_search_edit.setEnabled(False)
        self.file_search_button.setEnabled(False)
        self.file_index_button.setEnabled(False)
        self.file_search_cancel_button.setEnabled(True)
        self.file_search_cancel_button.setVisible(True)
        self.file_search_progress.setRange(0, 0)
        self.file_search_progress.setTextVisible(False)
        self.file_search_progress.setVisible(True)
        self.file_search_progress_label.setText(
            "正在重建 NTFS 索引…" if force_rebuild else "准备查询 / 建立索引…"
        )
        worker = DirectorySearchWorker(
            token, self._browser_root, query, self, force_rebuild=force_rebuild
        )
        self._search_workers[token] = worker
        worker.completed.connect(self._on_windows_search_ready)
        worker.progress.connect(
            lambda scanned, request_token=token: self._on_search_progress(request_token, scanned)
        )
        worker.finished.connect(
            lambda request_token=token, request_worker=worker:
                self._on_search_worker_finished(request_token, request_worker)
        )
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_search_progress(self, token, scanned):
        if token == self._browser_generation:
            self.file_search_progress_label.setText(f"已处理 {scanned:,} 个项目…")
            self.statusBar().showMessage(f"正在扫描或建立文件索引……已处理 {scanned:,} 个项目")

    def _cancel_file_search(self):
        active = [
            worker for worker in self._search_workers.values()
            if worker.isRunning()
        ]
        if not active:
            return
        for worker in active:
            worker.requestInterruption()
        self.file_search_cancel_button.setEnabled(False)
        self.file_search_progress_label.setText("正在停止搜索…")
        self.statusBar().showMessage("正在取消搜索，请勿关闭程序。")

    def _on_windows_search_ready(self, token, result):
        if token != self._browser_generation or self._browser_kind != "windows":
            return
        self.file_search_edit.setEnabled(True)
        self.file_search_button.setEnabled(True)
        self.file_search_cancel_button.setEnabled(False)
        self.file_search_cancel_button.setVisible(False)
        self.file_search_progress.setRange(0, 1)
        self.file_search_progress.setValue(1)
        self.file_search_progress.setTextVisible(True)
        self.file_index_button.setEnabled(is_ntfs_volume(self._browser_root))
        if result.get("error"):
            error_message = str(result["error"])
            self.file_summary.setText(error_message)
            self.file_table.setRowCount(0)
            self.file_table.set_empty_state(f"搜索失败：\n{error_message}", error=True)
            self.file_search_progress.setFormat("失败")
            self.file_search_progress_label.setText("搜索失败")
            self.statusBar().showMessage(result["error"], 8000)
            return
        if result.get("rebuild_only"):
            self._directory_cache.clear()
            self.file_table.setRowCount(0)
            message = (
                f"NTFS 索引重建完成：{int(result.get('scanned', 0)):,} 条 MFT 记录。"
                "后续目录浏览和文件名搜索将优先使用本地索引；"
                "USN Journal 可用时将自动增量同步。"
            )
            if result.get("warnings"):
                message += " " + "；".join(str(item) for item in result["warnings"])
            self.file_summary.setText(message)
            self.file_search_progress.setFormat("索引完成")
            self.file_search_progress_label.setText("NTFS 索引已就绪")
            self._navigate_windows_directory(self._browser_path, add_history=False)
            return

        entries = result.get("entries", [])
        if result.get("cancelled"):
            empty_message = "搜索已取消，没有返回结果。"
        else:
            empty_message = "没有找到匹配的文件或文件夹。"
        self._render_file_entries(entries, empty_message=empty_message)
        scanned = int(result.get("scanned", 0))
        if result.get("indexed"):
            message = (
                f"NTFS 索引搜索“{self.file_search_edit.text().strip()}” · "
                f"索引记录 {scanned:,} 条 · 找到 {len(entries):,} 个匹配项"
            )
            if result.get("index_built"):
                self._directory_cache.clear()
                message += " · 本次已完成首次 MFT 索引建立"
        else:
            message = (
                f"搜索“{self.file_search_edit.text().strip()}” · "
                f"检查 {scanned:,} 项 · 找到 {len(entries):,} 个匹配项"
            )
        if result.get("truncated"):
            message += " · 已达到扫描或结果上限，请缩小关键词后重试"
        if result.get("cancelled"):
            message += " · 已取消"
        elif not entries:
            message += " · 没有找到匹配的文件或文件夹"
        if result.get("warnings"):
            message += " · " + "；".join(str(item) for item in result["warnings"][:2])
        self.file_summary.setText(message)
        self.file_search_progress.setFormat("已取消" if result.get("cancelled") else "完成")
        if result.get("cancelled"):
            self.file_search_progress_label.setText("搜索已取消")
        elif not entries:
            self.file_search_progress_label.setText("没有匹配项")
            self.statusBar().showMessage("搜索完成：没有找到匹配的文件或文件夹。", 8000)
        else:
            self.file_search_progress_label.setText(
                f"索引记录 {scanned:,} 条" if result.get("indexed") else f"已检查 {scanned:,} 项"
            )

    def _on_search_worker_finished(self, token, worker):
        if self._search_workers.get(token) is worker:
            self._search_workers.pop(token, None)

    def _clear_file_search(self):
        if self._browser_kind != "windows":
            return
        self.file_search_edit.clear()
        self._browser_search_active = False
        self.file_search_progress.setVisible(False)
        self.file_search_progress_label.setText("搜索尚未开始")
        self._navigate_windows_directory(self._browser_path, add_history=False)

    @staticmethod
    def _path_is_within_root(path, root):
        from .file_browser import is_path_within_root
        return is_path_within_root(path, root)

    def _on_windows_directory_ready(self, token, result):
        if token != self._browser_generation or self._browser_kind != "windows":
            return
        if not result.get("error"):
            cache_key = os.path.normcase(os.path.abspath(result.get("path") or self._browser_path))
            self._directory_cache[cache_key] = result
            self._directory_cache.move_to_end(cache_key)
            while len(self._directory_cache) > 12:
                self._directory_cache.popitem(last=False)
        if result.get("error"):
            error_message = str(result["error"])
            self.file_summary.setText(error_message)
            self.file_table.setRowCount(0)
            self.file_table.set_empty_state(error_message, error=True)
            return

        entries = result.get("entries", [])
        self._render_file_entries(entries)
        folder_count = sum(1 for item in entries if item.get("is_dir"))
        file_count = sum(1 for item in entries if item.get("is_file"))
        summary = (
            f"{self._browser_path} · {folder_count:,} 个文件夹 · "
            f"{file_count:,} 个文件 · 文件列表"
        )
        if result.get("truncated"):
            summary += " · 目录项目达到显示上限，列表已截断"
        if result.get("indexed"):
            summary += " · 来自 NTFS 本地索引快照"
        warnings = result.get("warnings") or []
        if warnings:
            summary += " · " + "；".join(str(item) for item in warnings[:2])
        self.file_summary.setText(summary)

    def _on_directory_worker_finished(self, token, worker):
        if self._browser_workers.get(token) is worker:
            self._browser_workers.pop(token, None)

    def _navigate_hfs_directory(self, path, add_history=True):
        if not self._browser_report or self._browser_report.get("error"):
            return
        target = posixpath.normpath("/" + str(path or "/").lstrip("/"))
        if not target.startswith("/"):
            self.file_summary.setText("HFS+ 路径无效。")
            return

        catalog = self._browser_report.get("catalog", {})
        if add_history and self._browser_path and target != self._browser_path:
            self._browser_history.append(self._browser_path)
        self._browser_kind = "hfs"
        self._browser_path = target
        self._update_browser_navigation()
        entries = catalog_directory_entries(catalog, target)
        self._render_file_entries(entries)
        volume_name = catalog.get("volume_name") or "未命名卷"
        self.file_summary.setText(
            f"{volume_name}:{target} · {len(entries):,} 个直接子项目 · "
            f"{self._browser_report.get('filesystem')} 只读 Catalog 浏览。"
            "HFS+ 文件内容读取尚未开放。"
        )

    def _render_file_entries(self, entries, empty_message=None):
        self.file_table.setUpdatesEnabled(False)
        signals_were_blocked = self.file_table.blockSignals(True)
        try:
            self.file_table.setRowCount(len(entries))
            for row, entry in enumerate(entries):
                size = (
                    f"{int(entry.get('child_count') or 0):,} 项"
                    if entry.get("is_dir") and entry.get("child_count") is not None
                    else "—" if entry.get("is_dir")
                    else human_bytes(entry.get("size"))
                )
                identifier = entry.get("id")
                id_label = str(entry.get("id_type") or "文件系统 ID")
                if identifier is None or identifier == "":
                    id_text = "—"
                else:
                    try:
                        id_text = f"{id_label}：{int(identifier):,}"
                    except (TypeError, ValueError, OverflowError):
                        id_text = f"{id_label}：{identifier}"

                values = [
                    str(entry.get("kind") or ""),
                    str(entry.get("name") or ""),
                    size,
                    str(entry.get("modified") or "—"),
                    str(entry.get("created") or "未知"),
                    str(entry.get("attributes") or "—"),
                    id_text,
                ]
                for col, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    if col == 1:
                        item.setData(USER_ROLE, entry)
                        if entry.get("is_link"):
                            icon_kind = QStyle.StandardPixmap.SP_FileLinkIcon
                            icon_tip = "链接 / 重解析点；为安全起见不会跟随"
                        elif entry.get("is_dir"):
                            icon_kind = QStyle.StandardPixmap.SP_DirIcon
                            icon_tip = "文件夹；双击进入"
                        elif entry.get("is_file"):
                            icon_kind = QStyle.StandardPixmap.SP_FileIcon
                            icon_tip = "文件；双击调用 Windows 默认关联程序"
                        else:
                            icon_kind = QStyle.StandardPixmap.SP_MessageBoxWarning
                            icon_tip = "未知类型项目"
                        item.setIcon(self.style().standardIcon(icon_kind))
                        item.setToolTip(icon_tip)
                    elif col == 6 and identifier is not None:
                        item.setToolTip(
                            "文件系统内部标识。Windows 文件 ID 或 HFS+ / HFSX CNID；"
                            "可用于关联文件系统元数据，不是路径，也不是全局唯一值。"
                        )
                    self.file_table.setItem(row, col, item)
                self.file_table.setRowHeight(row, 27)
        finally:
            self.file_table.blockSignals(signals_were_blocked)
            self.file_table.setUpdatesEnabled(True)
        self.file_table.set_empty_state(
            "" if entries else (empty_message or "当前目录为空，或 Catalog 中没有可显示的直接子项目。")
        )
        if entries:
            self.file_table.selectRow(0)
            self._browser_item_selected(0, 1, -1, -1)
        else:
            self.file_open_button.setEnabled(False)
            self.file_preview_button.setEnabled(False)
            self.file_preview.setPlainText(
                empty_message or "当前目录为空，或 Catalog 中没有可显示的直接子项目。"
            )

    def _browser_item_selected(self, row, column, previous_row, previous_column):
        if row < 0:
            self.file_open_button.setEnabled(False)
            self.file_preview_button.setEnabled(False)
            return
        item = self.file_table.item(row, 1)
        if item is None:
            self.file_open_button.setEnabled(False)
            self.file_preview_button.setEnabled(False)
            return
        entry = item.data(USER_ROLE)
        if not isinstance(entry, dict):
            self.file_open_button.setEnabled(False)
            self.file_preview_button.setEnabled(False)
            return
        available = (
            self._browser_kind == "windows"
            and bool(entry.get("is_file"))
            and not entry.get("is_link")
        )
        self.file_open_button.setEnabled(available)
        self.file_preview_button.setEnabled(available)
        self._show_file_entry_details(entry)


    def _show_file_entry_details(self, entry):
        details = [
            f"名称：{entry.get('name', '')}",
            f"类型：{entry.get('kind', '')}",
            f"路径：{entry.get('path', '')}",
            f"大小：{human_bytes(entry.get('size')) if entry.get('size') is not None else '目录 / 未提供'}",
            f"修改时间：{entry.get('modified') or '未提供'}",
            f"创建时间：{entry.get('created') or '未知'}",
            f"属性：{entry.get('attributes') or '未提供'}",
        ]
        if entry.get("id") is not None:
            id_label = str(entry.get("id_type") or "文件系统 ID")
            details.append(f"{id_label}：{entry['id']}")
            details.append("用途：文件系统内部对象编号，可帮助关联目录记录和元数据；不是完整路径或全局唯一编号。")
        else:
            details.append("文件 ID / CNID：当前文件系统接口未提供")
        if entry.get("is_link"):
            details.append("安全限制：不会跟随符号链接或 Windows 重解析点。")
        self.file_preview.setPlainText("\n".join(details))

    def _selected_browser_entries(self):
        rows = sorted({index.row() for index in self.file_table.selectionModel().selectedRows()})
        if not rows and self.file_table.currentRow() >= 0:
            rows = [self.file_table.currentRow()]
        entries = []
        for row in rows:
            item = self.file_table.item(row, 1)
            entry = item.data(USER_ROLE) if item is not None else None
            if isinstance(entry, dict):
                entries.append(entry)
        return entries

    def _show_file_context_menu(self, position):
        clicked = self.file_table.itemAt(position)
        if clicked is not None and not clicked.isSelected():
            self.file_table.clearSelection()
            self.file_table.selectRow(clicked.row())
        entries = self._selected_browser_entries()
        menu = QMenu(self)
        menu.addAction(self.copy_files_action)
        menu.addAction(self.paste_files_action)
        menu.addAction(self.copy_path_action)
        menu.addSeparator()
        menu.addAction(self.delete_files_action)
        menu.addSeparator()
        open_action = menu.addAction("用系统程序打开")
        preview_action = menu.addAction("文本预览")
        self.copy_files_action.setEnabled(bool(entries) and self._browser_kind == "windows")
        self.paste_files_action.setEnabled(self._browser_kind == "windows")
        self.delete_files_action.setEnabled(bool(entries) and self._browser_kind == "windows")
        self.copy_path_action.setEnabled(bool(entries))
        selected = entries[0] if len(entries) == 1 else None
        open_action.setEnabled(bool(selected and selected.get("is_file") and not selected.get("is_link")))
        preview_action.setEnabled(bool(
            selected and selected.get("is_file") and not selected.get("is_link")
            and self._browser_kind == "windows"
        ))
        open_action.triggered.connect(
            lambda: self._browser_item_activated(self.file_table.currentRow(), 1)
        )
        preview_action.triggered.connect(self._preview_selected_file)
        menu.exec(self.file_table.viewport().mapToGlobal(position))

    def _copy_selected_paths(self):
        entries = self._selected_browser_entries()
        if not entries:
            return
        paths = [str(entry.get("path") or "") for entry in entries if entry.get("path")]
        QApplication.clipboard().setText("\n".join(paths))
        self.statusBar().showMessage(f"已复制 {len(paths)} 个路径。")

    def _copy_selected_files(self):
        if self._browser_kind != "windows":
            self.statusBar().showMessage("只有已挂载的 Windows 分区支持文件复制。")
            return
        entries = self._selected_browser_entries()
        paths = [str(entry.get("path") or "") for entry in entries if entry.get("path")]
        if not paths:
            self.statusBar().showMessage("请先选择要复制的文件或文件夹。")
            return
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(path) for path in paths])
        QApplication.clipboard().setMimeData(mime)
        self.statusBar().showMessage(f"已复制 {len(paths)} 个项目，可在目标文件夹按 Ctrl+V 粘贴。")

    def _paste_files(self):
        if self._browser_kind != "windows" or not self._browser_root:
            self.statusBar().showMessage("粘贴仅适用于已挂载的 Windows 分区。")
            return
        mime = QApplication.clipboard().mimeData()
        sources = [url.toLocalFile() for url in mime.urls() if url.isLocalFile()]
        if not sources:
            self.statusBar().showMessage("剪贴板中没有可粘贴的本地文件。")
            return
        result = copy_paths_to_directory(sources, self._browser_path, self._browser_root)
        self._directory_cache.clear()
        if result.get("copied"):
            self.statusBar().showMessage(f"已粘贴 {len(result['copied'])} 个项目。")
        details = []
        if result.get("skipped"):
            details.append("未复制：\n" + "\n".join(result["skipped"][:20]))
        if result.get("errors"):
            details.append("复制失败：\n" + "\n".join(result["errors"][:20]))
        if details:
            QMessageBox.warning(self, "粘贴结果", "\n\n".join(details))
        if self._browser_search_active:
            self.statusBar().showMessage("文件列表已更新；按 Enter 键重新搜索以更新结果。", 8000)
        else:
            self._navigate_windows_directory(self._browser_path, add_history=False)

    def _delete_selected_files(self):
        if self._browser_kind != "windows" or not self._browser_root:
            self.statusBar().showMessage("删除仅适用于已挂载的 Windows 分区。")
            return
        entries = self._selected_browser_entries()
        paths = [str(entry.get("path") or "") for entry in entries if entry.get("path")]
        if not paths:
            self.statusBar().showMessage("请先选择要删除的文件或文件夹。")
            return
        answer = QMessageBox.question(
            self,
            "确认移至回收站",
            f"确定将选中的 {len(paths)} 个项目移至 Windows 回收站吗？\n\n"
            "项目不会被直接永久删除；分区根目录、链接和重解析点会被拒绝。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        moved = []
        errors = []
        for path in paths:
            valid, reason = validate_file_delete_target(path, self._browser_root)
            if not valid:
                errors.append(f"{path}：{reason}")
                continue
            try:
                if QFile.moveToTrash(path):
                    moved.append(path)
                else:
                    errors.append(f"{path}：Windows 未能将项目移至回收站。")
            except Exception as exc:
                errors.append(f"{path}：{exc}")
        self._directory_cache.clear()
        if moved:
            self.statusBar().showMessage(f"已将 {len(moved)} 个项目移至回收站。")
        if errors:
            QMessageBox.warning(self, "删除结果", "\n".join(errors[:20]))
        if self._browser_search_active:
            self.statusBar().showMessage("文件列表已变化；按 Enter 键重新搜索以更新结果。", 8000)
        else:
            self._navigate_windows_directory(self._browser_path, add_history=False)

    def _browser_item_activated(self, row, column):
        item = self.file_table.item(row, 1)
        if item is None:
            return
        entry = item.data(USER_ROLE)
        if not isinstance(entry, dict):
            return

        if entry.get("is_dir"):
            if self._browser_kind == "windows":
                self._navigate_windows_directory(entry.get("path", ""), add_history=True)
            elif self._browser_kind == "hfs":
                self._navigate_hfs_directory(entry.get("path", ""), add_history=True)
            return

        if not entry.get("is_file") or entry.get("is_link"):
            self._show_file_entry_details(entry)
            return

        if self._browser_kind == "hfs":
            self.file_preview.setPlainText(
                "HFS+ / HFSX 当前为离线只读目录浏览。虽然已读取文件名、CNID 和逻辑大小，"
                "但尚未解析 Data Fork extent，也没有 Windows 可访问的挂载路径，"
                "因此不能交给系统关联程序打开。"
            )
            return

        self._open_file_with_system_association(entry)

    def _selected_browser_entry(self):
        row = self.file_table.currentRow()
        if row < 0:
            return None
        item = self.file_table.item(row, 1)
        if item is None:
            return None
        entry = item.data(USER_ROLE)
        return entry if isinstance(entry, dict) else None

    def _open_selected_file(self):
        entry = self._selected_browser_entry()
        if entry is None:
            self.statusBar().showMessage("请先选择一个文件。")
            return
        self._open_file_with_system_association(entry)

    def _open_file_with_system_association(self, entry):
        if self._browser_kind != "windows":
            self.file_preview.setPlainText(
                "只有 Windows 已挂载分区中的文件，才能交给 Windows 默认关联程序打开。"
                "HFS+ / HFSX 当前尚未挂载，暂不支持从原始 Catalog 条目启动应用。"
            )
            return
        if not entry.get("is_file") or entry.get("is_link"):
            self.statusBar().showMessage("所选项目不是可打开的普通文件。")
            return

        path = os.path.abspath(str(entry.get("path") or ""))
        valid, reason = validate_file_open_target(path, self._browser_root)
        if not valid:
            QMessageBox.warning(self, "无法打开文件", reason)
            return

        risky_extensions = {
            ".exe", ".com", ".bat", ".cmd", ".ps1", ".psm1", ".vbs",
            ".vbe", ".js", ".jse", ".wsf", ".wsh", ".hta", ".scr",
            ".msi", ".msp", ".reg", ".lnk", ".url", ".jar", ".cpl",
            ".msc", ".appx", ".msix", ".psd1",
        }
        extension = os.path.splitext(path)[1].casefold()
        if extension in risky_extensions:
            answer = QMessageBox.warning(
                self,
                "确认打开可能执行代码的文件",
                f"该文件可能启动程序、脚本、安装包或更改系统设置：\n{path}\n\n"
                "只应打开你信任来源的文件。是否继续交给 Windows 默认关联程序？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return

        if QDesktopServices.openUrl(QUrl.fromLocalFile(path)):
            self.statusBar().showMessage(
                f"已请求 Windows 使用默认关联程序打开：{os.path.basename(path)}"
            )
        else:
            QMessageBox.warning(
                self,
                "系统无法打开文件",
                "Windows 未能通过默认文件关联打开该文件。请检查该扩展名是否安装了关联程序。"
                f"\n\n{path}",
            )

    def _preview_selected_file(self):
        entry = self._selected_browser_entry()
        if entry is None or not entry.get("is_file") or entry.get("is_link"):
            self.statusBar().showMessage("请选择一个普通文件进行文本预览。")
            return
        if self._browser_kind != "windows":
            self.file_preview.setPlainText(
                "当前文件系统没有 Windows 挂载路径，暂不能读取文件正文。"
            )
            return
        preview = read_text_preview(entry.get("path", ""), self._browser_root)
        if preview.get("error") and not preview.get("text"):
            self.file_preview.setPlainText(preview["error"])
            return
        note = preview.get("note") or preview.get("error") or "二进制数据预览"
        self.file_preview.setPlainText(
            f"{entry.get('name', '')}\n{note}\n\n{preview.get('text', '')}"
        )


    def _browser_back(self):
        if not self._browser_history:
            return
        target = self._browser_history.pop()
        if self._browser_kind == "windows":
            self._navigate_windows_directory(target, add_history=False)
        elif self._browser_kind == "hfs":
            self._navigate_hfs_directory(target, add_history=False)

    def _browser_up(self):
        if self._browser_kind == "windows":
            parent = os.path.dirname(self._browser_path.rstrip("\\/"))
            if not parent:
                parent = self._browser_root
            self._navigate_windows_directory(parent, add_history=True)
        elif self._browser_kind == "hfs":
            parent = posixpath.dirname(self._browser_path.rstrip("/")) or "/"
            self._navigate_hfs_directory(parent, add_history=True)

    def _browser_refresh(self):
        if self._browser_kind == "windows":
            if self._browser_search_active:
                self.statusBar().showMessage("请在搜索框按 Enter 键，重新执行当前关键词搜索。", 8000)
                return
            self._directory_cache.pop(os.path.normcase(os.path.abspath(self._browser_path)), None)
            self._navigate_windows_directory(self._browser_path, add_history=False)
        elif self._browser_kind == "hfs":
            self._navigate_hfs_directory(self._browser_path, add_history=False)

    def _browser_go_to_path(self):
        raw = self.file_path_edit.text().strip()
        if not raw:
            return
        if self._browser_kind == "windows":
            target = raw if os.path.isabs(raw) else os.path.join(self._browser_path, raw)
            self._navigate_windows_directory(target, add_history=True)
        elif self._browser_kind == "hfs":
            self._navigate_hfs_directory(raw, add_history=True)


    def _populate_smart(self, payload, smart_error, device=None):
        fallback = {
            "model": getattr(device, "model", ""),
            "serial": getattr(device, "serial", ""),
            "protocol": getattr(device, "protocol", ""),
            "capacity_bytes": getattr(device, "capacity_bytes", None),
            "smart_error": smart_error,
        }
        report = build_smart_report(payload or {}, fallback)
        self.smart_model.setText(report["model"])
        windows_serial = str(getattr(device, "windows_serial", "") or "").strip()
        smart_serial = str(
            getattr(device, "smart_serial", "")
            or (payload or {}).get("serial_number")
            or ""
        ).strip()
        self.smart_windows_serial.setText(
            f"Windows 报告序列号：{windows_serial or '设备未提供'}"
        )
        self.smart_serial.setText(
            f"SMART 硬盘序列号：{smart_serial or '设备未提供'}"
        )
        self.smart_firmware.setText(f"固件：{report['firmware']}")
        self.smart_health_value.setText(report["health"])
        self.smart_health_detail.setText(report["health_detail"])
        self.smart_temperature_value.setText(report["temperature"])

        health = report["health"]
        if health == "良好":
            self.smart_health_value.setStyleSheet("color:#28a745;font-size:27px;font-weight:700;")
        elif health in {"警告", "不可用"}:
            self.smart_health_value.setStyleSheet("color:#d04437;font-size:27px;font-weight:700;")
        else:
            self.smart_health_value.setStyleSheet("color:#9a6700;font-size:27px;font-weight:700;")

        for name, value in report["metrics"]:
            label = self.smart_metric_values.get(name)
            if label is not None:
                label.setText(value)

        attributes = report["attributes"]
        self.smart_attributes_table.setRowCount(len(attributes))
        for row, attribute in enumerate(attributes):
            values = [
                attribute["status"],
                attribute["id"],
                attribute["name"],
                attribute["raw_hex"],
                attribute["raw_decimal"],
            ]
            for col, value in enumerate(values):
                cell = QTableWidgetItem(str(value))
                self.smart_attributes_table.setItem(row, col, cell)
            self.smart_attributes_table.setRowHeight(row, 25)

        self.smart_attribute_summary.setText(
            f"{report['attribute_kind']} · {len(attributes)} 项 · 原始值同时显示十六进制和十进制"
            if report["available"] else "SMART 属性不可用"
        )
        if report["available"]:
            self.raw.setPlainText(json.dumps(report["raw_json"], ensure_ascii=False, indent=2))
            self.smart_summary.setText(
                f"协议：{report['protocol']} · 容量：{report['capacity']} · "
                f"未提供的字段会如实显示，不以 0 代替。"
            )
        else:
            self.raw.setPlainText(
                "该物理磁盘已由 Windows 识别，但没有取得 SMART 数据。\n"
                f"原因：{smart_error or '设备或 USB 转接桥未提供 SMART 直通'}"
            )
            self.smart_summary.setText(
                f"SMART 不可用：{smart_error or '设备未提供 SMART 直通'}。"
                "磁盘与分区信息仍可继续读取。"
            )

    def _on_device_read_failed(self, index, message):
        self._read_errors[index] = str(message)
        if index != self.current_device_index:
            return

        cached = self._device_cache.get(index)
        if cached is not None:
            self._display_device_result(index, cached)
            self.statusBar().showMessage(
                f"重新读取失败，继续显示上次成功结果：{message}"
            )
            return

        self.disk_summary.setText(f"读取失败：{message}")
        if self.workspace_stack.currentWidget() is self.partition_manager_page:
            self.partition_manager_page.disk_summary.setText(
                f"读取失败：{message}"
            )
        self.file_summary.setText(message)
        self.raw.setPlainText(message)
        self.statusBar().showMessage("磁盘信息读取失败")

    def _on_read_thread_finished(self, index, worker):
        if self._read_workers.get(index) is worker:
            self._read_workers.pop(index, None)
        if index == self.current_device_index and index in self._read_errors:
            self.statusBar().showMessage(
                f"读取失败：{self._read_errors[index]}；双击磁盘可重试。"
            )
        if self._device_change_pending and not self._closing:
            QTimer.singleShot(150, self._run_pending_device_change_scan)


    def _on_discovery_failed(self, message):
        self.scan_action.setEnabled(True)
        self.disk_summary.setText(f"磁盘识别失败：{message}")
        self.statusBar().showMessage("磁盘识别失败")

    def _on_discovery_thread_finished(self):
        self._discovery_thread = None
        if self._device_change_pending and not self._closing:
            QTimer.singleShot(250, self._run_pending_device_change_scan)

    def _clear_workbench(self):
        self.disk_summary.setText("正在读取所选磁盘……")
        self.partition_map.set_data([], 0)
        self.partition_table.setRowCount(0)
        self.details.setRowCount(0)
        self._reset_file_browser("正在读取文件系统信息……")
        self.smart_attributes_table.setRowCount(0)
        self.smart_model.setText("尚未读取 SMART 设备")
        self.smart_windows_serial.setText("Windows 报告序列号：设备未提供")
        self.smart_serial.setText("SMART 硬盘序列号：设备未提供")
        self.smart_firmware.setText("固件：设备未提供")
        self.smart_health_value.setText("设备未提供")
        self.smart_health_detail.setText("尚未读取")
        self.smart_temperature_value.setText("设备未提供")
        for value in self.smart_metric_values.values():
            value.setText("设备未提供")
        self.smart_summary.setText("SMART 数据尚未读取。")
        self.raw.clear()
        self.current_partition_index = None
        self.hfsplus_reports = []


    def closeEvent(self, event):
        self._closing = True
        self._device_change_timer.stop()
        app = QApplication.instance()
        if app is not None and self._device_event_filter_installed:
            app.removeNativeEventFilter(self._device_event_filter)
            self._device_event_filter_installed = False
        for worker in self._search_workers.values():
            if worker is not None and worker.isRunning():
                worker.requestInterruption()
        workers = (
            ([self._device_inventory_thread] if self._device_inventory_thread is not None else [])
            + list(self._read_workers.values())
            + list(self._browser_workers.values())
            + list(self._search_workers.values())
        )
        if self._eject_worker is not None:
            workers.append(self._eject_worker)
        if self._discovery_thread is not None:
            workers.append(self._discovery_thread)
        for worker in workers:
            if worker is not None and worker.isRunning():
                worker.wait(3000)
        super().closeEvent(event)
