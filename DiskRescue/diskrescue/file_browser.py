"""Read-only directory browsing helpers for mounted Windows volumes and HFS+ catalogs."""

from __future__ import annotations

import os
import posixpath
import stat
import time
from datetime import datetime
from pathlib import Path
from typing import Any


DEFAULT_MAX_ENTRIES = 5000
DEFAULT_PREVIEW_BYTES = 128 * 1024
DEFAULT_SEARCH_SCAN_LIMIT = 30_000
DEFAULT_SEARCH_RESULT_LIMIT = 500
DEFAULT_SEARCH_TIME_LIMIT_SECONDS = 20.0
_FILE_ATTRIBUTE_HIDDEN = 0x2
_FILE_ATTRIBUTE_SYSTEM = 0x4
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def is_path_within_root(path: str, root_path: str) -> bool:
    """Return whether path resolves lexically inside the selected volume root."""
    try:
        root = os.path.normcase(os.path.abspath(os.path.normpath(root_path)))
        candidate = os.path.normcase(os.path.abspath(os.path.normpath(path)))
        return os.path.commonpath([root, candidate]) == root
    except (OSError, ValueError):
        return False


def _is_reparse_or_link(entry: os.DirEntry) -> bool:
    try:
        if entry.is_symlink():
            return True
        info = entry.stat(follow_symlinks=False)
        attributes = getattr(info, "st_file_attributes", 0)
        return bool(attributes & _FILE_ATTRIBUTE_REPARSE_POINT)
    except OSError:
        return True


def _path_has_reparse_component(path: str, root_path: str) -> bool:
    """Reject a path whose components below the selected root contain a link/junction."""
    if not is_path_within_root(path, root_path):
        return True
    root = os.path.abspath(os.path.normpath(root_path))
    target = os.path.abspath(os.path.normpath(path))
    try:
        relative = os.path.relpath(target, root)
    except ValueError:
        return True
    if relative in ("", "."):
        return False

    current = root
    for component in relative.split(os.sep):
        if component in ("", "."):
            continue
        current = os.path.join(current, component)
        try:
            info = os.lstat(current)
        except OSError:
            # Missing or inaccessible components are not followed. The actual
            # directory/file operation will report the concrete OS error.
            return False
        attributes = getattr(info, "st_file_attributes", 0)
        if stat.S_ISLNK(info.st_mode) or attributes & _FILE_ATTRIBUTE_REPARSE_POINT:
            return True
    return False


def format_creation_time(info: Any, windows: bool | None = None) -> str:
    """Use birth/creation time; POSIX ctime is not a creation timestamp."""
    if windows is None:
        windows = os.name == "nt"
    value = getattr(info, "st_birthtime", None)
    if value is None and windows:
        value = getattr(info, "st_ctime", None)
    if value is None:
        return "未知"
    try:
        return datetime.fromtimestamp(float(value)).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, TypeError, ValueError):
        return "未知"


def validate_file_open_target(path: str, root_path: str) -> tuple[bool, str]:
    """Only permit regular non-link files contained in the selected volume."""
    if not is_path_within_root(path, root_path):
        return False, "文件路径超出当前分区范围，已阻止打开。"
    if _path_has_reparse_component(path, root_path):
        return False, "文件路径包含符号链接或 Windows 重解析点，已阻止打开。"
    try:
        info = os.lstat(path)
    except OSError as exc:
        return False, f"无法访问所选文件：{exc}"
    attributes = getattr(info, "st_file_attributes", 0)
    if stat.S_ISLNK(info.st_mode) or attributes & _FILE_ATTRIBUTE_REPARSE_POINT:
        return False, "所选项目是链接或重解析点，为安全起见不会打开。"
    if not stat.S_ISREG(info.st_mode):
        return False, "所选项目不是普通文件。"
    return True, ""


def _windows_entry_metadata(
    entry: os.DirEntry,
    info: os.stat_result | None = None,
) -> dict[str, Any]:
    """Build one listing row from a single DirEntry.stat call where possible."""
    if info is None:
        info = entry.stat(follow_symlinks=False)
    attributes = getattr(info, "st_file_attributes", 0)
    is_link = bool(stat.S_ISLNK(info.st_mode) or attributes & _FILE_ATTRIBUTE_REPARSE_POINT)
    is_dir = bool(not is_link and stat.S_ISDIR(info.st_mode))
    is_file = bool(not is_link and stat.S_ISREG(info.st_mode))

    if is_link:
        kind = "链接 / 重解析点（不跟随）"
    elif is_dir:
        kind = "文件夹"
    elif is_file:
        kind = "文件"
    else:
        kind = "其他"

    flags = []
    if entry.name.startswith(".") or attributes & _FILE_ATTRIBUTE_HIDDEN:
        flags.append("隐藏")
    if attributes & _FILE_ATTRIBUTE_SYSTEM:
        flags.append("系统")
    if not (info.st_mode & stat.S_IWUSR):
        flags.append("只读")
    if is_link:
        flags.append("不跟随链接")

    try:
        modified = datetime.fromtimestamp(info.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, TypeError, ValueError):
        modified = "未知"

    file_id = int(getattr(info, "st_ino", 0) or 0)
    if file_id <= 0:
        # Some Windows file-system providers omit the index from DirEntry.stat().
        # Keep this slower fallback only for those providers.
        try:
            file_id = int(getattr(os.stat(entry.path, follow_symlinks=False), "st_ino", 0) or 0)
        except (OSError, TypeError, ValueError, OverflowError):
            file_id = 0

    return {
        "name": entry.name,
        "kind": kind,
        "path": entry.path,
        "size": int(info.st_size) if is_file else None,
        "modified": modified,
        "created": format_creation_time(info),
        "attributes": "；".join(flags) or "正常",
        "id": file_id if file_id > 0 else None,
        "id_type": "文件 ID" if file_id > 0 else "",
        "is_dir": is_dir,
        "is_file": is_file,
        "is_link": is_link,
    }


def list_windows_directory(
    path: str,
    root_path: str,
    max_entries: int = DEFAULT_MAX_ENTRIES,
) -> dict[str, Any]:
    """List one directory without following links or leaving the selected volume."""
    if not is_path_within_root(path, root_path):
        return {"path": path, "entries": [], "error": "访问路径超出当前分区范围，已阻止。"}
    if _path_has_reparse_component(path, root_path):
        return {"path": path, "entries": [], "error": "路径包含符号链接或 Windows 重解析点，已阻止跟随。"}
    if max_entries <= 0:
        return {"path": path, "entries": [], "error": "目录读取上限必须大于零。"}

    target = os.path.abspath(os.path.normpath(path))
    entries: list[dict[str, Any]] = []
    warnings: list[str] = []
    truncated = False

    try:
        with os.scandir(target) as iterator:
            for entry in iterator:
                if len(entries) >= max_entries:
                    truncated = True
                    break
                try:
                    entries.append(_windows_entry_metadata(entry))
                except OSError as exc:
                    warnings.append(f"{entry.name}：{exc}")
    except OSError as exc:
        return {
            "path": target,
            "entries": [],
            "warnings": warnings,
            "truncated": False,
            "error": f"无法读取目录：{exc}",
        }

    entries.sort(key=lambda item: (not item["is_dir"], item["name"].casefold()))
    return {
        "path": target,
        "entries": entries,
        "warnings": warnings,
        "truncated": truncated,
        "error": "",
    }


def search_windows_volume(
    root_path: str,
    query: str,
    max_scanned: int = DEFAULT_SEARCH_SCAN_LIMIT,
    max_results: int = DEFAULT_SEARCH_RESULT_LIMIT,
    cancel_check=None,
    progress_callback=None,
    max_seconds: float = DEFAULT_SEARCH_TIME_LIMIT_SECONDS,
) -> dict[str, Any]:
    """Search names recursively, statting only directories and matching entries."""
    needle = str(query or "").strip().casefold()
    if not needle:
        return {"entries": [], "scanned": 0, "truncated": False, "cancelled": False,
                "warnings": [], "error": "请输入要搜索的文件名或文件夹名。"}
    if max_scanned <= 0 or max_results <= 0:
        return {"entries": [], "scanned": 0, "truncated": False, "cancelled": False,
                "warnings": [], "error": "搜索上限必须大于零。"}

    root = os.path.abspath(os.path.normpath(root_path))
    if not os.path.isdir(root) or _path_has_reparse_component(root, root):
        return {"entries": [], "scanned": 0, "truncated": False, "cancelled": False,
                "warnings": [], "error": "所选分区根目录不可访问或包含重解析点。"}

    pending = [root]
    entries: list[dict[str, Any]] = []
    warnings: list[str] = []
    scanned = 0
    truncated = False
    cancelled = False
    started_at = time.monotonic()

    while pending:
        if cancel_check is not None and cancel_check():
            cancelled = True
            break
        directory = pending.pop()
        try:
            with os.scandir(directory) as iterator:
                for child in iterator:
                    if cancel_check is not None and cancel_check():
                        cancelled = True
                        break
                    if time.monotonic() - started_at >= max(0.1, float(max_seconds)):
                        truncated = True
                        break
                    if scanned >= max_scanned or len(entries) >= max_results:
                        truncated = True
                        break
                    scanned += 1

                    try:
                        if child.is_symlink():
                            continue
                        is_dir = child.is_dir(follow_symlinks=False)
                        info = None
                        if is_dir:
                            # Stat directories only: on Windows this detects junctions
                            # and other reparse points before adding them to the queue.
                            info = child.stat(follow_symlinks=False)
                            attrs = getattr(info, "st_file_attributes", 0)
                            if attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
                                is_dir = False
                                continue
                        if needle in child.name.casefold():
                            item = _windows_entry_metadata(child, info=info)
                            if not item.get("is_link"):
                                entries.append(item)
                        if is_dir:
                            pending.append(child.path)
                    except OSError as exc:
                        if len(warnings) < 50:
                            warnings.append(f"{child.path}：{exc}")

                    if progress_callback is not None and scanned % 250 == 0:
                        progress_callback(scanned)
                if cancelled or truncated:
                    break
        except OSError as exc:
            if len(warnings) < 50:
                warnings.append(f"{directory}：{exc}")

    if pending and not cancelled:
        truncated = True
    entries.sort(key=lambda item: (item["path"].casefold(), not item["is_dir"]))
    if progress_callback is not None:
        progress_callback(scanned)
    return {
        "entries": entries,
        "scanned": scanned,
        "truncated": truncated,
        "cancelled": cancelled,
        "warnings": warnings,
        "error": "",
    }


def validate_file_delete_target(path: str, root_path: str) -> tuple[bool, str]:
    """Allow moving a file/folder to the recycle bin, but never the volume root or links."""
    if not is_path_within_root(path, root_path):
        return False, "删除目标超出当前分区范围，已阻止。"
    target = os.path.abspath(os.path.normpath(path))
    root = os.path.abspath(os.path.normpath(root_path))
    if os.path.normcase(target) == os.path.normcase(root):
        return False, "为避免清空整个分区，禁止删除分区根目录。"
    if _path_has_reparse_component(target, root):
        return False, "路径包含符号链接或 Windows 重解析点，已阻止删除。"
    try:
        info = os.lstat(target)
    except OSError as exc:
        return False, f"无法访问删除目标：{exc}"
    attributes = getattr(info, "st_file_attributes", 0)
    if stat.S_ISLNK(info.st_mode) or attributes & _FILE_ATTRIBUTE_REPARSE_POINT:
        return False, "目标是符号链接或重解析点，不允许删除。"
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        return False, "只允许删除普通文件或文件夹。"
    return True, ""


def _copy_tree_without_links(source: str, destination: str) -> None:
    """Copy a tree while rejecting links/reparse points instead of following them."""
    info = os.lstat(source)
    attributes = getattr(info, "st_file_attributes", 0)
    if stat.S_ISLNK(info.st_mode) or attributes & _FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError(f"不复制符号链接或重解析点：{source}")
    if stat.S_ISREG(info.st_mode):
        import shutil
        shutil.copy2(source, destination, follow_symlinks=False)
        return
    if not stat.S_ISDIR(info.st_mode):
        raise OSError(f"不支持复制该项目类型：{source}")

    os.mkdir(destination)
    with os.scandir(source) as iterator:
        for child in iterator:
            child_info = child.stat(follow_symlinks=False)
            child_attributes = getattr(child_info, "st_file_attributes", 0)
            if stat.S_ISLNK(child_info.st_mode) or child_attributes & _FILE_ATTRIBUTE_REPARSE_POINT:
                raise OSError(f"目录中包含链接或重解析点，已停止复制：{child.path}")
            child_destination = os.path.join(destination, child.name)
            _copy_tree_without_links(child.path, child_destination)
    import shutil
    shutil.copystat(source, destination, follow_symlinks=False)


def copy_paths_to_directory(
    sources: list[str],
    destination: str,
    root_path: str,
) -> dict[str, Any]:
    """Copy clipboard file URLs into the selected mounted volume without overwriting."""
    target_dir = os.path.abspath(os.path.normpath(destination))
    if not is_path_within_root(target_dir, root_path) or _path_has_reparse_component(target_dir, root_path):
        return {"copied": [], "skipped": [], "errors": ["粘贴目标超出当前分区或包含重解析点。"]}
    if not os.path.isdir(target_dir):
        return {"copied": [], "skipped": [], "errors": ["粘贴目标不是可访问的文件夹。"]}

    import shutil
    copied: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []
    for raw_source in sources:
        source = os.path.abspath(os.path.normpath(str(raw_source or "")))
        name = os.path.basename(source.rstrip("\\/"))
        if not name or not os.path.exists(source):
            skipped.append(f"{source}（路径不存在或无效）")
            continue
        destination_path = os.path.join(target_dir, name)
        if os.path.normcase(source) == os.path.normcase(destination_path):
            skipped.append(f"{name}（源与目标相同）")
            continue
        if os.path.exists(destination_path):
            skipped.append(f"{name}（目标已存在，未覆盖）")
            continue
        if os.path.isdir(source) and is_path_within_root(target_dir, source):
            skipped.append(f"{name}（不能把文件夹复制到自身内部）")
            continue
        try:
            source_info = os.lstat(source)
            source_attributes = getattr(source_info, "st_file_attributes", 0)
            if stat.S_ISLNK(source_info.st_mode) or source_attributes & _FILE_ATTRIBUTE_REPARSE_POINT:
                raise OSError("源项目是符号链接或重解析点，不复制。")
            _copy_tree_without_links(source, destination_path)
            copied.append(destination_path)
        except (OSError, shutil.Error) as exc:
            try:
                if os.path.isdir(destination_path) and not os.path.islink(destination_path):
                    shutil.rmtree(destination_path)
                elif os.path.exists(destination_path):
                    os.remove(destination_path)
            except OSError:
                pass
            errors.append(f"{source}：{exc}")
    return {"copied": copied, "skipped": skipped, "errors": errors}

def catalog_directory_entries(
    catalog: dict[str, Any] | None,
    current_path: str = "/",
) -> list[dict[str, Any]]:
    """Return immediate children from the flat HFS+ / HFSX Catalog B-tree listing."""
    catalog = catalog or {}
    normalized_current = posixpath.normpath("/" + str(current_path or "/").lstrip("/"))
    if normalized_current == ".":
        normalized_current = "/"

    result = []
    for entry in catalog.get("entries", []) or []:
        raw_path = str(entry.get("path") or "")
        if not raw_path.startswith("/"):
            continue
        normalized = posixpath.normpath(raw_path)
        if normalized == normalized_current or normalized == "/":
            continue
        parent = posixpath.dirname(normalized) or "/"
        if parent != normalized_current:
            continue

        kind = str(entry.get("kind") or "")
        is_dir = kind == "目录"
        result.append({
            "name": str(entry.get("name") or posixpath.basename(normalized)),
            "kind": "文件夹" if is_dir else "文件",
            "path": normalized,
            "size": entry.get("size") if not is_dir else None,
            "modified": entry.get("modified") or "文件系统未提供",
            "created": entry.get("created") or "文件系统未提供",
            "attributes": "HFS+ 目录元数据",
            "id": entry.get("id"),
            "id_type": "CNID",
            "child_count": entry.get("child_count"),
            "is_dir": is_dir,
            "is_file": not is_dir,
            "is_link": False,
        })
    result.sort(key=lambda item: (not item["is_dir"], item["name"].casefold()))
    return result


def read_text_preview(
    path: str,
    root_path: str,
    max_bytes: int = DEFAULT_PREVIEW_BYTES,
) -> dict[str, Any]:
    """Read a strictly bounded preview of a mounted-volume file; never write to disk."""
    if not is_path_within_root(path, root_path):
        return {"error": "访问路径超出当前分区范围，已阻止。", "text": ""}
    if _path_has_reparse_component(path, root_path):
        return {"error": "路径包含符号链接或 Windows 重解析点，已阻止跟随。", "text": ""}

    if max_bytes <= 0:
        return {"error": "预览长度必须大于零。", "text": ""}

    target = os.path.abspath(os.path.normpath(path))
    try:
        info = os.lstat(target)
        attributes = getattr(info, "st_file_attributes", 0)
        if stat.S_ISLNK(info.st_mode) or attributes & _FILE_ATTRIBUTE_REPARSE_POINT:
            return {"error": "为避免跟随链接或重解析点，不能预览该项目。", "text": ""}
        if not stat.S_ISREG(info.st_mode):
            return {"error": "所选项目不是普通文件。", "text": ""}

        with open(target, "rb") as handle:
            data = handle.read(max_bytes + 1)
    except OSError as exc:
        return {"error": f"无法读取文件预览：{exc}", "text": ""}

    truncated = len(data) > max_bytes
    data = data[:max_bytes]
    if b"\x00" in data:
        hex_text = " ".join(f"{byte:02X}" for byte in data[:512])
        return {
            "error": "检测到二进制内容，仅显示前 512 字节十六进制；没有加载完整文件。",
            "text": hex_text,
            "binary": True,
            "truncated": truncated or len(data) > 512,
        }

    decoded = None
    encoding_used = ""
    for encoding in ("utf-8-sig", "utf-16", "gb18030"):
        try:
            decoded = data.decode(encoding)
            encoding_used = encoding
            break
        except UnicodeDecodeError:
            continue
    if decoded is None:
        decoded = data.decode("utf-8", errors="replace")
        encoding_used = "UTF-8（替换无效字符）"

    note = f"编码：{encoding_used}；预览上限：{max_bytes:,} 字节"
    if truncated:
        note += "；文件较大，内容已截断"
    return {
        "error": "",
        "text": decoded,
        "binary": False,
        "encoding": encoding_used,
        "truncated": truncated,
        "note": note,
    }


def windows_root_for_partition(partition: dict[str, Any]) -> str:
    """Find a mounted root for a Windows partition; prefer a drive-letter path."""
    drive = str(partition.get("DriveLetter") or "").strip().rstrip(":")
    if drive:
        return f"{drive}:\\"

    access_paths = partition.get("AccessPaths") or []
    if isinstance(access_paths, str):
        access_paths = [access_paths]
    for candidate in access_paths:
        text = str(candidate or "").strip()
        if len(text) >= 3 and text[1:3] == ":\\":
            return text
        if text.startswith("\\\\?\\Volume{") and text.endswith("\\"):
            return text
    return ""
