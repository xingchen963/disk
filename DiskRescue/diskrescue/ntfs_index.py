"""Read-only NTFS MFT index backed by a local SQLite database.

The index is built with FSCTL_ENUM_USN_DATA.  It never opens a volume for
writing and never modifies the scanned volume.  USN journal delta processing
is intentionally a separate layer; callers must not assume an index remains
current after filesystem changes until that layer is enabled.
"""
from __future__ import annotations

import ctypes
import os
import sqlite3
import struct
import stat
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

FSCTL_ENUM_USN_DATA = 0x000900B3
FSCTL_READ_USN_JOURNAL = 0x000900BB
FSCTL_QUERY_USN_JOURNAL = 0x000900F4
GENERIC_READ = 0x80000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
FILE_SHARE_DELETE = 0x00000004
OPEN_EXISTING = 3
ERROR_HANDLE_EOF = 38
ERROR_NO_MORE_FILES = 18
ERROR_JOURNAL_DELETE_IN_PROGRESS = 1178
ERROR_JOURNAL_NOT_ACTIVE = 1179
ERROR_JOURNAL_ENTRY_DELETED = 1181
USN_REASON_FILE_CREATE = 0x00000100
USN_REASON_FILE_DELETE = 0x00000200
USN_REASON_RENAME_OLD_NAME = 0x00001000
USN_REASON_RENAME_NEW_NAME = 0x00002000
USN_REASON_BASIC_INFO_CHANGE = 0x00008000
USN_REASON_HARD_LINK_CHANGE = 0x00010000
USN_REASON_REPARSE_POINT_CHANGE = 0x00100000
NTFS_ROOT_FILE_REFERENCE = "0000000000000005"
NTFS_MFT_RECORD_NUMBER_MASK = (1 << 48) - 1
DEFAULT_ENUM_BUFFER_SIZE = 1024 * 1024
DEFAULT_BATCH_SIZE = 4096
DEFAULT_DIRECTORY_LIMIT = 5000
DEFAULT_SEARCH_LIMIT = 500


def parse_usn_records(data: bytes | bytearray | memoryview) -> list[dict[str, Any]]:
    """Parse bounded USN_RECORD_V2/V3 entries from a record-only buffer."""
    view = memoryview(data)
    records: list[dict[str, Any]] = []
    offset = 0

    while offset < len(view):
        if len(view) - offset < 8:
            raise ValueError("USN record header is truncated")
        record_length, major, minor = struct.unpack_from("<IHH", view, offset)
        minimum = 60 if major == 2 else 76 if major == 3 else None
        if minimum is None:
            raise ValueError(f"Unsupported USN record major version: {major}")
        if record_length < minimum or offset + record_length > len(view):
            raise ValueError("USN record length is invalid or truncated")

        if major == 2:
            file_ref = struct.unpack_from("<Q", view, offset + 8)[0]
            parent_ref = struct.unpack_from("<Q", view, offset + 16)[0]
            usn = struct.unpack_from("<q", view, offset + 24)[0]
            timestamp = struct.unpack_from("<q", view, offset + 32)[0]
            reason = struct.unpack_from("<I", view, offset + 40)[0]
            attributes = struct.unpack_from("<I", view, offset + 52)[0]
            name_length, name_offset = struct.unpack_from("<HH", view, offset + 56)
            ref_text = f"{file_ref:016X}"
            parent_text = f"{parent_ref:016X}"
        else:
            file_ref = int.from_bytes(view[offset + 8:offset + 24], "little")
            parent_ref = int.from_bytes(view[offset + 24:offset + 40], "little")
            usn = struct.unpack_from("<q", view, offset + 40)[0]
            timestamp = struct.unpack_from("<q", view, offset + 48)[0]
            reason = struct.unpack_from("<I", view, offset + 56)[0]
            attributes = struct.unpack_from("<I", view, offset + 68)[0]
            name_length, name_offset = struct.unpack_from("<HH", view, offset + 72)
            ref_text = f"{file_ref:032X}"
            parent_text = f"{parent_ref:032X}"

        if name_length % 2:
            raise ValueError("USN file name has an odd UTF-16 byte length")
        if name_offset < minimum or name_offset + name_length > record_length:
            raise ValueError("USN file name lies outside its record")
        raw_name = bytes(view[offset + name_offset:offset + name_offset + name_length])
        name = raw_name.decode("utf-16le", errors="strict")
        if "\x00" in name:
            name = name.replace("\x00", "")
        records.append({
            "frn": ref_text,
            "parent_frn": parent_text,
            "name": name,
            "name_fold": name.casefold(),
            "usn": usn,
            "timestamp": timestamp,
            "reason": reason,
            "attributes": attributes,
            "is_dir": bool(attributes & 0x10),
            "is_reparse": bool(attributes & 0x400),
            "major_version": major,
            "minor_version": minor,
        })
        offset += record_length

    return records


def parse_usn_journal_data(data: bytes | bytearray | memoryview) -> dict[str, int]:
    """Parse the fixed USN_JOURNAL_DATA_V0 prefix returned by QueryUsnJournal."""
    if len(data) < 56:
        raise ValueError("USN Journal 数据结构被截断")
    values = struct.unpack_from("<QqqqqQQ", data, 0)
    names = (
        "journal_id", "first_usn", "next_usn", "lowest_valid_usn",
        "max_usn", "maximum_size", "allocation_delta",
    )
    return {name: int(value) for name, value in zip(names, values)}


def check_journal_continuity(
    saved_journal_id: int,
    saved_last_usn: int,
    current: dict[str, int],
) -> dict[str, Any]:
    """Decide whether the saved index can be incrementally replayed safely."""
    if not saved_journal_id:
        return {"ok": False, "needs_rebuild": True, "reason": "索引没有记录 USN Journal 身份。"}
    if int(current["journal_id"]) != int(saved_journal_id):
        return {"ok": False, "needs_rebuild": True, "reason": "USN Journal ID 已改变，日志可能已重建。"}
    earliest = max(int(current["first_usn"]), int(current["lowest_valid_usn"]))
    if int(saved_last_usn) < earliest:
        return {"ok": False, "needs_rebuild": True, "reason": "索引起点早于当前 Journal 最早有效 USN，存在日志断档。"}
    if int(saved_last_usn) > int(current["next_usn"]):
        return {"ok": False, "needs_rebuild": True, "reason": "索引记录的 USN 超过当前 Journal 位置，日志状态不连续。"}
    return {"ok": True, "needs_rebuild": False, "reason": ""}


class NTFSIndexNeedsRebuild(RuntimeError):
    """Raised when incremental updates cannot be proven complete."""


def _filetime_to_local(timestamp: int) -> str:
    if timestamp <= 0:
        return "未知"
    try:
        unix_seconds = (timestamp - 116444736000000000) / 10_000_000
        return datetime.fromtimestamp(unix_seconds).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return "未知"


def _volume_device_path(root_path: str) -> str:
    root = os.path.abspath(root_path)
    drive, _ = os.path.splitdrive(root)
    if not drive or not drive.startswith("\\\\"):
        if len(drive) != 2 or drive[1] != ":":
            raise ValueError("NTFS 索引目前需要带盘符的卷路径，例如 C:\\")
        return "\\\\.\\" + drive
    raise ValueError("NTFS 原始卷索引暂不支持无盘符的卷挂载点")


def is_ntfs_volume(root_path: str) -> bool:
    """Return True only when Windows reports the selected root as NTFS."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        volume_name = ctypes.create_unicode_buffer(261)
        fs_name = ctypes.create_unicode_buffer(64)
        serial = wintypes.DWORD()
        max_component = wintypes.DWORD()
        flags = wintypes.DWORD()
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        function = kernel32.GetVolumeInformationW
        function.argtypes = [
            wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR, wintypes.DWORD,
        ]
        function.restype = wintypes.BOOL
        ok = function(
            os.path.abspath(root_path), volume_name, len(volume_name),
            ctypes.byref(serial), ctypes.byref(max_component),
            ctypes.byref(flags), fs_name, len(fs_name),
        )
        return bool(ok and fs_name.value.upper() == "NTFS")
    except (AttributeError, OSError, TypeError, ValueError):
        return False


def volume_identity(root_path: str) -> str:
    """Return a stable-enough local cache key from drive letter and volume serial."""
    if os.name != "nt":
        raise OSError("NTFS volume indexing is available only on Windows")
    from ctypes import wintypes

    root = os.path.abspath(root_path)
    drive, _ = os.path.splitdrive(root)
    if len(drive) != 2 or drive[1] != ":":
        raise ValueError("索引缓存需要带盘符的卷路径")
    volume_name = ctypes.create_unicode_buffer(261)
    fs_name = ctypes.create_unicode_buffer(64)
    serial = wintypes.DWORD()
    max_component = wintypes.DWORD()
    flags = wintypes.DWORD()
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    function = kernel32.GetVolumeInformationW
    function.argtypes = [
        wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR, wintypes.DWORD,
    ]
    function.restype = wintypes.BOOL
    ok = function(
        root, volume_name, len(volume_name), ctypes.byref(serial),
        ctypes.byref(max_component), ctypes.byref(flags), fs_name, len(fs_name),
    )
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    if fs_name.value.upper() != "NTFS":
        raise ValueError(f"所选卷不是 NTFS：{fs_name.value}")
    return f"{drive[0].upper()}_{serial.value:08X}"


def index_path_for_volume(root_path: str) -> str:
    """Place the index on the system volume, never on the indexed volume."""
    identity = volume_identity(root_path)
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    directory = Path(base) / "DiskRescue" / "NTFSIndex"
    directory.mkdir(parents=True, exist_ok=True)
    return str(directory / f"{identity}.sqlite3")


def _connect_database(path: str) -> sqlite3.Connection:
    connection = sqlite3.connect(path, timeout=30.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=DELETE")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("PRAGMA temp_store=MEMORY")
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS metadata (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS entries (
            row_id INTEGER PRIMARY KEY,
            frn TEXT NOT NULL,
            parent_frn TEXT NOT NULL,
            name TEXT NOT NULL,
            name_fold TEXT NOT NULL,
            attributes INTEGER NOT NULL,
            usn INTEGER NOT NULL,
            timestamp INTEGER NOT NULL,
            is_dir INTEGER NOT NULL,
            is_reparse INTEGER NOT NULL,
            UNIQUE(frn, parent_frn, name)
        );
        CREATE INDEX IF NOT EXISTS entries_parent_idx
            ON entries(parent_frn, name_fold);
        CREATE INDEX IF NOT EXISTS entries_frn_idx
            ON entries(frn);
        """
    )
    return connection


def _set_metadata(connection: sqlite3.Connection, values: dict[str, str]) -> None:
    connection.executemany(
        "INSERT INTO metadata(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        list(values.items()),
    )


class NTFSIndex:
    """Read-only query facade for a completed local NTFS MFT index."""

    def __init__(self, db_path: str, root_path: str):
        self.db_path = os.path.abspath(db_path)
        self.root_path = os.path.abspath(root_path)
        # Path.as_uri percent-encodes spaces and non-ASCII characters.
        # A manually concatenated file: URI breaks under common Windows user
        # profile paths such as "C:\\Users\\First Last\\AppData\\Local".
        database_uri = Path(self.db_path).as_uri() + "?mode=ro"
        self._connection = sqlite3.connect(
            database_uri,
            uri=True, timeout=15.0,
        )
        self._connection.row_factory = sqlite3.Row
        metadata = dict(self._connection.execute("SELECT key, value FROM metadata"))
        if metadata.get("state") != "ready":
            self.close()
            raise ValueError("NTFS 索引尚未完整建立")
        indexed_root = os.path.normcase(os.path.abspath(metadata.get("root_path", "")))
        if indexed_root != os.path.normcase(self.root_path):
            self.close()
            raise ValueError("NTFS 索引对应的卷路径与当前卷不一致")
        self.volume_serial = metadata.get("volume_serial", "")
        self.root_frn = metadata.get("root_frn", NTFS_ROOT_FILE_REFERENCE)
        self.record_count = int(metadata.get("record_count", "0"))
        self.fts_enabled = metadata.get("fts_enabled", "0") == "1"

    def close(self) -> None:
        connection = getattr(self, "_connection", None)
        if connection is not None:
            connection.close()
            self._connection = None

    def __enter__(self) -> "NTFSIndex":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _resolve_directory_frn(self, path: str) -> str:
        target = os.path.abspath(path)
        if os.path.commonpath([self.root_path, target]).casefold() != self.root_path.casefold():
            raise ValueError("访问路径超出当前分区范围")
        relative = os.path.relpath(target, self.root_path)
        if relative in ("", "."):
            return self.root_frn
        current = self.root_frn
        for component in relative.split(os.sep):
            row = self._connection.execute(
                "SELECT frn FROM entries "
                "WHERE parent_frn=? AND name_fold=? AND is_dir=1 AND is_reparse=0 "
                "ORDER BY row_id LIMIT 1",
                (current, component.casefold()),
            ).fetchone()
            if row is None:
                raise FileNotFoundError(f"索引中找不到目录：{component}")
            current = str(row["frn"])
        return current

    @staticmethod
    def _attributes_text(attributes: int, is_reparse: bool) -> str:
        labels = []
        if attributes & 0x2:
            labels.append("隐藏")
        if attributes & 0x4:
            labels.append("系统")
        if attributes & 0x1:
            labels.append("只读")
        if attributes & 0x20:
            labels.append("存档")
        if attributes & 0x800:
            labels.append("压缩")
        if attributes & 0x4000:
            labels.append("加密")
        if is_reparse:
            labels.append("不跟随链接")
        return "；".join(labels) or "正常"

    def _row_to_entry(self, row: sqlite3.Row, parent_path: str) -> dict[str, Any]:
        name = str(row["name"])
        is_dir = bool(row["is_dir"])
        is_reparse = bool(row["is_reparse"])
        path = os.path.join(parent_path, name)
        frn_text = str(row["frn"])
        try:
            identifier = int(frn_text, 16)
        except ValueError:
            identifier = None

        size = None
        modified = _filetime_to_local(int(row["timestamp"]))
        created = "索引未提供"
        # The USN record does not carry file length. Read metadata for the
        # bounded set of rows being rendered, without following reparse points.
        if not is_reparse:
            try:
                info = os.lstat(path)
                current_attributes = int(getattr(info, "st_file_attributes", 0) or 0)
                if current_attributes & 0x400 or stat.S_ISLNK(info.st_mode):
                    is_reparse = True
                else:
                    is_dir = stat.S_ISDIR(info.st_mode)
                    if stat.S_ISREG(info.st_mode):
                        size = int(info.st_size)
                    try:
                        modified = datetime.fromtimestamp(info.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                    except (OverflowError, OSError, ValueError):
                        pass
                    creation_stamp = getattr(info, "st_birthtime", None)
                    if creation_stamp is None and os.name == "nt":
                        creation_stamp = getattr(info, "st_ctime", None)
                    if creation_stamp is not None:
                        try:
                            created = datetime.fromtimestamp(float(creation_stamp)).strftime("%Y-%m-%d %H:%M:%S")
                        except (OverflowError, OSError, TypeError, ValueError):
                            created = "未知"
            except OSError:
                # Keep the MFT snapshot row visible when access is denied or
                # the file changed after indexing; a manual rebuild reconciles it.
                pass

        return {
            "name": name,
            "kind": (
                "链接 / 重解析点（不跟随）" if is_reparse
                else "文件夹" if is_dir else "文件"
            ),
            "path": path,
            "size": size,
            "modified": modified,
            "created": created,
            "attributes": self._attributes_text(int(row["attributes"]), is_reparse),
            "id": identifier,
            "id_type": "MFT FRN",
            "is_dir": is_dir and not is_reparse,
            "is_file": not is_dir and not is_reparse,
            "is_link": is_reparse,
            "frn": frn_text,
            "parent_frn": str(row["parent_frn"]),
        }

    def list_directory(self, path: str, max_entries: int = DEFAULT_DIRECTORY_LIMIT) -> dict[str, Any]:
        if max_entries <= 0:
            return {"path": path, "entries": [], "warnings": [], "truncated": False,
                    "error": "目录读取上限必须大于零。"}
        try:
            parent_frn = self._resolve_directory_frn(path)
            target = os.path.abspath(path)
        except (OSError, ValueError) as exc:
            return {"path": path, "entries": [], "warnings": [], "truncated": False,
                    "error": f"无法定位索引目录：{exc}"}
        rows = self._connection.execute(
            "SELECT * FROM entries WHERE parent_frn=? "
            "ORDER BY is_dir DESC, name_fold ASC LIMIT ?",
            (parent_frn, max_entries + 1),
        ).fetchall()
        truncated = len(rows) > max_entries
        rows = rows[:max_entries]
        entries = [self._row_to_entry(row, target) for row in rows]
        return {
            "path": target, "entries": entries, "warnings": [],
            "truncated": truncated, "error": "",
            "indexed": True,
        }

    def search(self, query: str, max_results: int = DEFAULT_SEARCH_LIMIT) -> dict[str, Any]:
        needle = str(query or "").strip().casefold()
        if not needle:
            return {"entries": [], "scanned": 0, "truncated": False,
                    "warnings": [], "error": "请输入要搜索的文件名或文件夹名。"}
        if max_results <= 0:
            return {"entries": [], "scanned": 0, "truncated": False,
                    "warnings": [], "error": "搜索结果上限必须大于零。"}
        rows = None
        if self.fts_enabled and len(needle) >= 3:
            phrase = '"' + needle.replace('"', '""') + '"'
            try:
                rows = self._connection.execute(
                    "SELECT e.* FROM names_fts "
                    "JOIN entries e ON e.row_id=names_fts.rowid "
                    "WHERE names_fts MATCH ? LIMIT ?",
                    (phrase, max_results + 1),
                ).fetchall()
            except sqlite3.OperationalError:
                # A query containing unusual punctuation can be rejected by
                # the FTS query parser. Keep search correct with the fallback.
                rows = None
        if rows is None:
            rows = self._connection.execute(
                "SELECT * FROM entries WHERE instr(name_fold, ?) > 0 LIMIT ?",
                (needle, max_results + 1),
            ).fetchall()
        truncated = len(rows) > max_results
        rows = rows[:max_results]

        parent_cache: dict[str, str] = {self.root_frn: self.root_path}

        def path_for_parent(parent_frn: str) -> str | None:
            cached = parent_cache.get(parent_frn)
            if cached is not None:
                return cached
            parts: list[str] = []
            current = parent_frn
            seen: set[str] = set()
            reached_root = False
            for _ in range(128):
                if current == self.root_frn:
                    reached_root = True
                    break
                if current in seen:
                    break
                seen.add(current)
                item = self._connection.execute(
                    "SELECT parent_frn, name FROM entries "
                    "WHERE frn=? AND is_dir=1 AND is_reparse=0 ORDER BY row_id LIMIT 1",
                    (current,),
                ).fetchone()
                if item is None:
                    break
                parts.append(str(item["name"]))
                current = str(item["parent_frn"])
            if not reached_root:
                return None
            full_path = os.path.join(self.root_path, *reversed(parts))
            parent_cache[parent_frn] = full_path
            return full_path

        entries = []
        for row in rows:
            parent_path = path_for_parent(str(row["parent_frn"]))
            if parent_path is None:
                continue
            entry = self._row_to_entry(row, parent_path)
            if not entry["is_link"]:
                entries.append(entry)
        return {
            "entries": entries,
            "scanned": self.record_count,
            "matched": len(entries),
            "truncated": truncated,
            "cancelled": False,
            "warnings": [],
            "error": "",
            "indexed": True,
        }


def _open_volume_read_only(root_path: str):
    if os.name != "nt":
        raise OSError("NTFS MFT 索引只能在 Windows 上运行")
    from ctypes import wintypes

    device_path = _volume_device_path(root_path)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    handle = create_file(
        device_path, GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        None, OPEN_EXISTING, 0, None,
    )
    invalid = ctypes.c_void_p(-1).value
    if handle == invalid:
        raise ctypes.WinError(ctypes.get_last_error())
    return kernel32, handle


def _device_io_control(
    kernel32,
    handle,
    control_code: int,
    input_data: bytes | None = None,
    output_size: int = DEFAULT_ENUM_BUFFER_SIZE,
) -> bytes:
    from ctypes import wintypes

    device_io = kernel32.DeviceIoControl
    device_io.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
        wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    device_io.restype = wintypes.BOOL
    input_buffer = ctypes.create_string_buffer(input_data) if input_data is not None else None
    output_buffer = ctypes.create_string_buffer(output_size)
    bytes_returned = wintypes.DWORD()
    ok = device_io(
        handle, control_code,
        input_buffer, len(input_data) if input_data is not None else 0,
        output_buffer, output_size,
        ctypes.byref(bytes_returned), None,
    )
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    return output_buffer.raw[:int(bytes_returned.value)]


def _query_usn_journal_handle(kernel32, handle) -> dict[str, int]:
    data = _device_io_control(
        kernel32, handle, FSCTL_QUERY_USN_JOURNAL,
        input_data=None, output_size=128,
    )
    return parse_usn_journal_data(data)


def _read_usn_journal_page(
    kernel32,
    handle,
    start_usn: int,
    journal_id: int,
    buffer_size: int = DEFAULT_ENUM_BUFFER_SIZE,
) -> tuple[int, list[dict[str, Any]]]:
    # READ_USN_JOURNAL_DATA_V0: StartUsn, ReasonMask, ReturnOnlyOnClose,
    # Timeout, BytesToWaitFor, UsnJournalID.
    request = struct.pack(
        "<qIIQQQ",
        int(start_usn), 0xFFFFFFFF, 0, 0, 0, int(journal_id),
    )
    data = _device_io_control(
        kernel32, handle, FSCTL_READ_USN_JOURNAL,
        input_data=request, output_size=buffer_size,
    )
    if len(data) < 8:
        raise ValueError("USN Journal 读取结果缺少 NextUsn")
    next_usn = struct.unpack_from("<q", data, 0)[0]
    return int(next_usn), parse_usn_records(data[8:])


def _delete_indexed_name(
    connection: sqlite3.Connection,
    frn: str,
    parent_frn: str,
    name: str,
    fts_enabled: bool,
) -> int:
    rows = connection.execute(
        "SELECT row_id FROM entries WHERE frn=? AND parent_frn=? AND name=?",
        (frn, parent_frn, name),
    ).fetchall()
    for row in rows:
        row_id = int(row["row_id"])
        if fts_enabled:
            connection.execute("DELETE FROM names_fts WHERE rowid=?", (row_id,))
    connection.execute(
        "DELETE FROM entries WHERE frn=? AND parent_frn=? AND name=?",
        (frn, parent_frn, name),
    )
    return len(rows)


def _upsert_indexed_name(
    connection: sqlite3.Connection,
    record: dict[str, Any],
    fts_enabled: bool,
) -> None:
    connection.execute(
        "INSERT INTO entries("
        "frn,parent_frn,name,name_fold,attributes,usn,timestamp,is_dir,is_reparse"
        ") VALUES(?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(frn,parent_frn,name) DO UPDATE SET "
        "name_fold=excluded.name_fold, attributes=excluded.attributes, "
        "usn=excluded.usn, timestamp=excluded.timestamp, "
        "is_dir=excluded.is_dir, is_reparse=excluded.is_reparse",
        (
            record["frn"], record["parent_frn"], record["name"],
            record["name_fold"], int(record["attributes"]), int(record["usn"]),
            int(record["timestamp"]), int(record["is_dir"]),
            int(record["is_reparse"]),
        ),
    )
    if fts_enabled:
        row = connection.execute(
            "SELECT row_id FROM entries WHERE frn=? AND parent_frn=? AND name=?",
            (record["frn"], record["parent_frn"], record["name"]),
        ).fetchone()
        if row is not None:
            row_id = int(row["row_id"])
            connection.execute("DELETE FROM names_fts WHERE rowid=?", (row_id,))
            connection.execute(
                "INSERT INTO names_fts(rowid, name) VALUES(?, ?)",
                (row_id, record["name"]),
            )


def apply_usn_records(
    connection: sqlite3.Connection,
    records: list[dict[str, Any]],
    fts_enabled: bool = False,
) -> dict[str, int]:
    """Apply journal name/metadata events in USN order to an open DB transaction."""
    inserted_or_updated = 0
    deleted = 0
    ignored = 0
    for record in records:
        reason = int(record["reason"])
        if reason & USN_REASON_HARD_LINK_CHANGE:
            raise NTFSIndexNeedsRebuild(
                "检测到 NTFS 硬链接变化；当前索引器尚不安全地维护多名称链接，需全量重建。"
            )
        if reason & USN_REASON_FILE_DELETE:
            deleted += _delete_indexed_name(
                connection, record["frn"], record["parent_frn"],
                record["name"], fts_enabled,
            )
            continue
        if reason & USN_REASON_RENAME_OLD_NAME:
            deleted += _delete_indexed_name(
                connection, record["frn"], record["parent_frn"],
                record["name"], fts_enabled,
            )
            if not (reason & USN_REASON_RENAME_NEW_NAME):
                continue
        update_mask = (
            USN_REASON_FILE_CREATE
            | USN_REASON_RENAME_NEW_NAME
            | USN_REASON_BASIC_INFO_CHANGE
            | USN_REASON_REPARSE_POINT_CHANGE
        )
        if reason & update_mask and record["name"]:
            if int(record["frn"], 16) & NTFS_MFT_RECORD_NUMBER_MASK == 5:
                ignored += 1
                continue
            _upsert_indexed_name(connection, record, fts_enabled)
            inserted_or_updated += 1
        else:
            ignored += 1
    return {
        "inserted_or_updated": inserted_or_updated,
        "deleted": deleted,
        "ignored": ignored,
    }


def _read_journal_range(
    kernel32,
    handle,
    start_usn: int,
    end_usn: int,
    journal_id: int,
    connection: sqlite3.Connection,
    fts_enabled: bool,
    cancel_check: Callable[[], bool] | None = None,
    progress_callback: Callable[[int], None] | None = None,
) -> tuple[int, dict[str, int]]:
    cursor = int(start_usn)
    totals = {"inserted_or_updated": 0, "deleted": 0, "ignored": 0, "records": 0}
    while cursor < int(end_usn):
        if cancel_check is not None and cancel_check():
            raise InterruptedError("USN 增量同步已取消")
        next_usn, records = _read_usn_journal_page(
            kernel32, handle, cursor, journal_id,
        )
        if next_usn < cursor:
            raise NTFSIndexNeedsRebuild("USN Journal 返回了倒退的 NextUsn。")
        if records:
            applied = apply_usn_records(connection, records, fts_enabled)
            for key, value in applied.items():
                totals[key] += int(value)
            totals["records"] += len(records)
        if progress_callback is not None:
            progress_callback(totals["records"])
        if next_usn <= cursor:
            raise NTFSIndexNeedsRebuild(
                "USN Journal 没有推进读取位置，不能证明增量完整。"
            )
        cursor = next_usn
    return cursor, totals


def synchronize_ntfs_index(
    root_path: str,
    db_path: str,
    cancel_check: Callable[[], bool] | None = None,
    progress_callback: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    """Replay complete USN Journal changes; request a rebuild on any continuity gap."""
    if os.name != "nt":
        return {"ok": False, "needs_rebuild": False, "error": "USN 增量同步只能在 Windows 上运行。"}
    if not os.path.isfile(db_path):
        return {"ok": False, "needs_rebuild": True, "error": "NTFS 索引数据库不存在，需要全量建立。"}

    connection = None
    kernel32 = None
    handle = None
    try:
        connection = sqlite3.connect(os.path.abspath(db_path), timeout=30.0)
        connection.row_factory = sqlite3.Row
        metadata = dict(connection.execute("SELECT key, value FROM metadata"))
        if metadata.get("state") != "ready":
            return {"ok": False, "needs_rebuild": True, "error": "NTFS 索引未完整建立。"}
        if metadata.get("index_format") != "2":
            return {
                "ok": False, "needs_rebuild": True,
                "error": "NTFS 索引格式较旧，需要重建后才能启用 USN 增量同步。",
            }
        if os.path.normcase(os.path.abspath(metadata.get("root_path", ""))) != os.path.normcase(os.path.abspath(root_path)):
            return {"ok": False, "needs_rebuild": True, "error": "NTFS 索引与当前卷路径不匹配。"}
        current_serial = volume_identity(root_path)
        if metadata.get("volume_serial") != current_serial:
            return {"ok": False, "needs_rebuild": True, "error": "卷序列号已改变，不能复用旧索引。"}
        if metadata.get("journal_available") != "1":
            return {
                "ok": True, "needs_rebuild": False, "supported": False,
                "changed": False,
                "warning": metadata.get("journal_warning") or "该卷在建立索引时没有可用的 USN Journal；当前使用快照，文件变化后请手动重建。",
            }

        kernel32, handle = _open_volume_read_only(root_path)
        current = _query_usn_journal_handle(kernel32, handle)
        saved_journal_id = int(metadata.get("journal_id", "0"))
        saved_last_usn = int(metadata.get("last_usn", "0"))
        continuity = check_journal_continuity(saved_journal_id, saved_last_usn, current)
        if not continuity["ok"]:
            return {
                "ok": False, "needs_rebuild": True,
                "error": continuity["reason"],
            }
        if int(current["next_usn"]) == saved_last_usn:
            return {
                "ok": True, "needs_rebuild": False, "supported": True,
                "changed": False, "last_usn": saved_last_usn,
                "updated": 0, "deleted": 0,
            }

        connection.execute("BEGIN IMMEDIATE")
        cursor, totals = _read_journal_range(
            kernel32, handle, saved_last_usn, int(current["next_usn"]),
            saved_journal_id, connection,
            metadata.get("fts_enabled", "0") == "1",
            cancel_check=cancel_check,
            progress_callback=progress_callback,
        )
        _set_metadata(connection, {
            "last_usn": str(cursor),
            "journal_first_usn": str(current["first_usn"]),
            "journal_next_usn": str(current["next_usn"]),
            "indexed_at": str(time.time()),
            "freshness": "USN Journal incrementally synchronized",
            "record_count": str(connection.execute("SELECT COUNT(*) FROM entries").fetchone()[0]),
        })
        connection.commit()
        return {
            "ok": True, "needs_rebuild": False, "supported": True,
            "changed": bool(totals["records"]),
            "last_usn": cursor,
            "updated": totals["inserted_or_updated"],
            "deleted": totals["deleted"],
            "journal_records": totals["records"],
        }
    except InterruptedError as exc:
        if connection is not None:
            connection.rollback()
        return {"ok": False, "cancelled": True, "needs_rebuild": False, "error": str(exc)}
    except NTFSIndexNeedsRebuild as exc:
        if connection is not None:
            connection.rollback()
        return {"ok": False, "needs_rebuild": True, "error": str(exc)}
    except OSError as exc:
        if connection is not None:
            connection.rollback()
        code = getattr(exc, "winerror", None)
        needs_rebuild = code in (
            ERROR_JOURNAL_DELETE_IN_PROGRESS,
            ERROR_JOURNAL_NOT_ACTIVE,
            ERROR_JOURNAL_ENTRY_DELETED,
        )
        return {
            "ok": False, "needs_rebuild": needs_rebuild,
            "error": f"USN Journal 同步失败：{exc}",
        }
    except (sqlite3.Error, ValueError, KeyError, TypeError) as exc:
        if connection is not None:
            connection.rollback()
        return {"ok": False, "needs_rebuild": False, "error": f"NTFS 索引同步失败：{exc}"}
    finally:
        if connection is not None:
            connection.close()
        if handle is not None and kernel32 is not None:
            kernel32.CloseHandle(handle)


def build_ntfs_index(
    root_path: str,
    db_path: str,
    cancel_check: Callable[[], bool] | None = None,
    progress_callback: Callable[[int], None] | None = None,
    buffer_size: int = DEFAULT_ENUM_BUFFER_SIZE,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> dict[str, Any]:
    """Build a local MFT index through read-only FSCTL_ENUM_USN_DATA calls."""
    if not is_ntfs_volume(root_path):
        return {"ok": False, "cancelled": False, "records": 0,
                "error": "Windows 未将所选卷识别为 NTFS。"}
    if buffer_size < 64 * 1024 or batch_size <= 0:
        return {"ok": False, "cancelled": False, "records": 0,
                "error": "索引缓冲区或批次大小无效。"}

    destination = os.path.abspath(db_path)
    Path(destination).parent.mkdir(parents=True, exist_ok=True)
    temporary = destination + ".building"
    for suffix in ("", "-journal", "-wal", "-shm"):
        try:
            os.remove(temporary + suffix)
        except FileNotFoundError:
            pass

    started = time.monotonic()
    connection: sqlite3.Connection | None = None
    kernel32 = None
    handle = None
    record_count = 0
    root_frn = ""
    journal_at_start: dict[str, int] | None = None
    journal_warning = ""
    journal_final: dict[str, int] | None = None
    journal_last_usn = 0
    batch: list[tuple[Any, ...]] = []
    cancelled = False
    try:
        connection = _connect_database(temporary)
        try:
            kernel32, handle = _open_volume_read_only(root_path)
        except OSError as exc:
            raise OSError(f"无法以只读方式打开卷：{exc}") from exc

        try:
            journal_at_start = _query_usn_journal_handle(kernel32, handle)
            journal_last_usn = int(journal_at_start["next_usn"])
        except OSError as exc:
            if getattr(exc, "winerror", None) == ERROR_JOURNAL_NOT_ACTIVE:
                journal_warning = "该卷未启用 USN Journal；本次索引只能作为快照使用。"
            else:
                journal_warning = f"无法查询 USN Journal；本次索引只能作为快照使用：{exc}"

        device_io = kernel32.DeviceIoControl
        from ctypes import wintypes
        device_io.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
            wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        ]
        device_io.restype = wintypes.BOOL

        cursor = 0
        output_buffer = ctypes.create_string_buffer(buffer_size)
        bytes_returned = wintypes.DWORD()
        high_usn = 0x7FFFFFFFFFFFFFFF

        while True:
            if cancel_check is not None and cancel_check():
                cancelled = True
                break
            input_data = struct.pack("<Qqq", cursor, 0, high_usn)
            input_buffer = ctypes.create_string_buffer(input_data)
            bytes_returned.value = 0
            ok = device_io(
                handle, FSCTL_ENUM_USN_DATA,
                input_buffer, len(input_data),
                output_buffer, buffer_size,
                ctypes.byref(bytes_returned), None,
            )
            if not ok:
                error = ctypes.get_last_error()
                if error in (ERROR_HANDLE_EOF, ERROR_NO_MORE_FILES):
                    break
                raise ctypes.WinError(error)
            returned = int(bytes_returned.value)
            if returned <= 8:
                break

            block = output_buffer.raw[:returned]
            next_cursor = struct.unpack_from("<Q", block, 0)[0]
            records = parse_usn_records(block[8:])
            if not records:
                if next_cursor <= cursor:
                    break
                cursor = next_cursor
                continue

            for record in records:
                # NTFS FRNs include a sequence number in the upper 16 bits.
                # Discover the exact root FRN from a record parent, rather than
                # assuming that the root's full reference number is simply 5.
                parent_number = int(record["parent_frn"], 16) & NTFS_MFT_RECORD_NUMBER_MASK
                file_number = int(record["frn"], 16) & NTFS_MFT_RECORD_NUMBER_MASK
                if parent_number == 5:
                    root_frn = record["parent_frn"]
                elif file_number == 5:
                    root_frn = record["frn"]
                if record["frn"] == record["parent_frn"]:
                    continue
                # FILE_DELETE records are no longer live names in the MFT view.
                if record["reason"] & 0x00000200:
                    continue
                batch.append((
                    record["frn"], record["parent_frn"], record["name"],
                    record["name_fold"], record["attributes"], record["usn"],
                    record["timestamp"], int(record["is_dir"]),
                    int(record["is_reparse"]),
                ))
            record_count += len(records)

            if len(batch) >= batch_size:
                connection.executemany(
                    "INSERT INTO entries("
                    "frn,parent_frn,name,name_fold,attributes,usn,timestamp,is_dir,is_reparse"
                    ") VALUES(?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(frn,parent_frn,name) DO UPDATE SET "
                    "name_fold=excluded.name_fold, attributes=excluded.attributes, "
                    "usn=excluded.usn, timestamp=excluded.timestamp, "
                    "is_dir=excluded.is_dir, is_reparse=excluded.is_reparse",
                    batch,
                )
                connection.commit()
                batch.clear()
                if progress_callback is not None:
                    progress_callback(record_count)

            if next_cursor <= cursor:
                break
            cursor = next_cursor

        if cancelled:
            return {"ok": False, "cancelled": True, "records": record_count,
                    "error": "索引建立已取消；未发布不完整索引。"}

        if batch:
            connection.executemany(
                "INSERT INTO entries("
                "frn,parent_frn,name,name_fold,attributes,usn,timestamp,is_dir,is_reparse"
                ") VALUES(?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(frn,parent_frn,name) DO UPDATE SET "
                "name_fold=excluded.name_fold, attributes=excluded.attributes, "
                "usn=excluded.usn, timestamp=excluded.timestamp, "
                "is_dir=excluded.is_dir, is_reparse=excluded.is_reparse",
                batch,
            )
        connection.commit()
        # MFT enumeration is not atomic. Replay all Journal changes since
        # the initial NextUsn before publishing the snapshot, so creates,
        # deletes and renames that raced the scan are not silently lost.
        journal_sync_totals = {"inserted_or_updated": 0, "deleted": 0, "ignored": 0, "records": 0}
        if journal_at_start is not None:
            try:
                journal_final = _query_usn_journal_handle(kernel32, handle)
            except OSError as exc:
                raise NTFSIndexNeedsRebuild(
                    f"MFT 枚举期间 USN Journal 不可用，无法确认索引一致性：{exc}"
                ) from exc
            continuity = check_journal_continuity(
                int(journal_at_start["journal_id"]), journal_last_usn, journal_final
            )
            if not continuity["ok"]:
                raise NTFSIndexNeedsRebuild(
                    "MFT 枚举期间 USN Journal 发生断档：" + continuity["reason"]
                )
            connection.execute("BEGIN")
            journal_last_usn, journal_sync_totals = _read_journal_range(
                kernel32, handle, journal_last_usn,
                int(journal_final["next_usn"]),
                int(journal_at_start["journal_id"]),
                connection, False,
                cancel_check=cancel_check,
                progress_callback=progress_callback,
            )
            connection.commit()

        connection.execute("CREATE INDEX IF NOT EXISTS entries_name_idx ON entries(name_fold)")
        fts_enabled = False
        try:
            connection.execute(
                "CREATE VIRTUAL TABLE names_fts USING fts5(name, tokenize='trigram')"
            )
            connection.execute(
                "INSERT INTO names_fts(rowid, name) SELECT row_id, name FROM entries"
            )
            fts_enabled = True
        except sqlite3.OperationalError:
            connection.execute("DROP TABLE IF EXISTS names_fts")

        serial = volume_identity(root_path)
        _set_metadata(connection, {
            "state": "ready",
            "root_path": os.path.abspath(root_path),
            "volume_serial": serial,
            "root_frn": root_frn or NTFS_ROOT_FILE_REFERENCE,
            "record_count": str(connection.execute("SELECT COUNT(*) FROM entries").fetchone()[0]),
            "indexed_at": str(time.time()),
            "fts_enabled": "1" if fts_enabled else "0",
            "index_format": "2",
            "journal_available": "1" if journal_at_start is not None else "0",
            "journal_id": str(journal_at_start["journal_id"]) if journal_at_start is not None else "0",
            "journal_warning": journal_warning,
            "last_usn": str(journal_last_usn if journal_at_start is not None else 0),
            "journal_first_usn": str(journal_final["first_usn"]) if journal_final is not None else "0",
            "journal_next_usn": str(journal_final["next_usn"]) if journal_final is not None else "0",
            "freshness": (
                "USN Journal synchronized at initial build"
                if journal_at_start is not None
                else "full-scan snapshot; USN Journal unavailable"
            ),
        })
        connection.commit()
        connection.close()
        connection = None
        kernel32.CloseHandle(handle)
        handle = None
        os.replace(temporary, destination)
        elapsed = time.monotonic() - started
        return {
            "ok": True, "cancelled": False, "records": record_count,
            "fts_enabled": fts_enabled, "elapsed_seconds": elapsed,
            "db_path": destination, "error": "",
            "journal_available": journal_at_start is not None,
            "journal_records_replayed": int(journal_sync_totals["records"]),
            "warning": journal_warning,
        }
    except Exception as exc:
        return {"ok": False, "cancelled": cancelled, "records": record_count,
                "error": f"NTFS 索引建立失败：{exc}"}
    finally:
        if connection is not None:
            connection.close()
        if handle is not None and kernel32 is not None:
            kernel32.CloseHandle(handle)
        if os.path.exists(temporary):
            try:
                os.remove(temporary)
            except OSError:
                pass
