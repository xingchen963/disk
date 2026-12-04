import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from diskrescue.file_browser import (
    catalog_directory_entries,
    copy_paths_to_directory,
    format_creation_time,
    DEFAULT_SEARCH_RESULT_LIMIT,
    DEFAULT_SEARCH_SCAN_LIMIT,
    DEFAULT_SEARCH_TIME_LIMIT_SECONDS,
    is_path_within_root,
    validate_file_open_target,
    list_windows_directory,
    read_text_preview,
    search_windows_volume,
    validate_file_delete_target,
    windows_root_for_partition,
)


class ReadOnlyFileBrowserTests(unittest.TestCase):
    def test_creation_time_uses_birth_time_and_windows_creation_fallback_only(self):
        from datetime import datetime
        from types import SimpleNamespace

        stamp = 1_700_000_000
        expected = datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M:%S")
        self.assertEqual(format_creation_time(SimpleNamespace(st_birthtime=stamp), windows=False), expected)
        self.assertEqual(format_creation_time(SimpleNamespace(st_ctime=stamp), windows=True), expected)
        self.assertEqual(format_creation_time(SimpleNamespace(st_ctime=stamp), windows=False), "未知")

    def test_validate_file_open_target_restricts_root_and_regular_files(self):
        with tempfile.TemporaryDirectory() as root:
            file_path = Path(root) / "open.txt"
            file_path.write_text("safe", encoding="utf-8")
            self.assertEqual(validate_file_open_target(str(file_path), root), (True, ""))
            outside = Path(root).parent / "outside-file.txt"
            outside.write_text("outside", encoding="utf-8")
            valid, message = validate_file_open_target(str(outside), root)
            self.assertFalse(valid)
            self.assertIn("超出当前分区范围", message)

    def test_lists_directories_before_files_and_returns_metadata(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / "Docs"
            folder.mkdir()
            file_path = Path(root) / "readme.txt"
            file_path.write_text("hello", encoding="utf-8")

            result = list_windows_directory(root, root)
            self.assertEqual(result["error"], "")
            self.assertEqual([entry["name"] for entry in result["entries"]], ["Docs", "readme.txt"])
            self.assertTrue(result["entries"][0]["is_dir"])
            self.assertTrue(result["entries"][1]["is_file"])
            self.assertEqual(result["entries"][1]["size"], 5)
            self.assertEqual(result["entries"][1]["id"], file_path.stat().st_ino)
            self.assertEqual(result["entries"][1]["id_type"], "文件 ID")
            self.assertIn("created", result["entries"][1])
            self.assertNotEqual(result["entries"][1]["created"], "")

    def test_blocks_paths_outside_selected_partition_root(self):
        with tempfile.TemporaryDirectory() as parent:
            root = Path(parent) / "volume"
            outside = Path(parent) / "outside"
            root.mkdir()
            outside.mkdir()
            result = list_windows_directory(str(outside), str(root))
            self.assertIn("超出当前分区范围", result["error"])
            self.assertFalse(is_path_within_root(str(outside), str(root)))

    def test_catalog_listing_returns_only_immediate_children(self):
        catalog = {
            "entries": [
                {"kind": "目录", "name": "Docs", "path": "/Docs", "id": 16, "child_count": 1},
                {"kind": "文件", "name": "README.txt", "path": "/README.txt", "id": 17, "size": 64},
                {"kind": "文件", "name": "note.txt", "path": "/Docs/note.txt", "id": 18, "size": 1234},
                {"kind": "文件", "name": "deep.txt", "path": "/Docs/More/deep.txt", "id": 19, "size": 9},
            ]
        }
        root_entries = catalog_directory_entries(catalog, "/")
        self.assertEqual([item["name"] for item in root_entries], ["Docs", "README.txt"])
        docs_entries = catalog_directory_entries(catalog, "/Docs")
        self.assertEqual([item["name"] for item in docs_entries], ["note.txt"])
        self.assertEqual(root_entries[0]["id_type"], "CNID")
        self.assertEqual(docs_entries[0]["id"], 18)
        self.assertEqual(root_entries[0]["created"], "文件系统未提供")

    def test_text_preview_is_bounded_and_decodes_utf8(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "large.txt"
            path.write_text("A" * 1000, encoding="utf-8")
            preview = read_text_preview(str(path), root, max_bytes=100)
            self.assertEqual(preview["error"], "")
            self.assertEqual(len(preview["text"]), 100)
            self.assertTrue(preview["truncated"])
            self.assertIn("已截断", preview["note"])

    def test_binary_preview_is_limited_to_hex_sample(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "sample.bin"
            path.write_bytes(b"\x00\x01\x02" * 300)
            preview = read_text_preview(str(path), root, max_bytes=128)
            self.assertTrue(preview["binary"])
            self.assertIn("二进制内容", preview["error"])
            self.assertLessEqual(len(preview["text"].split()), 512)

    def test_windows_drive_root_resolution(self):
        self.assertEqual(windows_root_for_partition({"DriveLetter": "D"}), "D:\\")
        self.assertEqual(windows_root_for_partition({"DriveLetter": ""}), "")

    def test_does_not_traverse_symlink_or_junction_inside_selected_root(self):
        with tempfile.TemporaryDirectory() as parent:
            root = Path(parent) / "volume"
            outside = Path(parent) / "outside"
            root.mkdir()
            outside.mkdir()
            (outside / "secret.txt").write_text("not inside selected volume", encoding="utf-8")
            link = root / "portal"
            try:
                link.symlink_to(outside, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("This Windows runner does not allow creating directory symlinks.")

            result = list_windows_directory(str(link), str(root))
            self.assertIn("重解析点", result["error"])
            preview = read_text_preview(str(link / "secret.txt"), str(root))
            self.assertIn("重解析点", preview["error"])



    def test_search_windows_volume_finds_nested_entries_by_name(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / "Library"
            folder.mkdir()
            target = folder / "MyPhoto.RAW"
            target.write_bytes(b"raw")
            (Path(root) / "notes.txt").write_text("notes", encoding="utf-8")

            result = search_windows_volume(root, "photo")
            self.assertEqual(result["error"], "")
            self.assertEqual([Path(item["path"]).name for item in result["entries"]], ["MyPhoto.RAW"])
            self.assertGreaterEqual(result["scanned"], 2)
            self.assertFalse(result["truncated"])

    def test_search_respects_scan_and_result_limits(self):
        with tempfile.TemporaryDirectory() as root:
            for index in range(5):
                (Path(root) / f"photo-{index}.jpg").write_bytes(b"x")
            result = search_windows_volume(root, "photo", max_scanned=2)
            self.assertTrue(result["truncated"])
            self.assertLessEqual(result["scanned"], 2)

    def test_delete_target_rejects_volume_root_and_outside_paths(self):
        with tempfile.TemporaryDirectory() as root:
            child = Path(root) / "delete.txt"
            child.write_text("x", encoding="utf-8")
            self.assertEqual(validate_file_delete_target(str(child), root), (True, ""))
            ok, message = validate_file_delete_target(root, root)
            self.assertFalse(ok)
            self.assertIn("分区根目录", message)
            ok, message = validate_file_delete_target(str(Path(root).parent), root)
            self.assertFalse(ok)
            self.assertIn("超出当前分区", message)

    def test_copy_paths_to_directory_copies_files_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as parent:
            source_dir = Path(parent) / "source"
            target_dir = Path(parent) / "volume"
            source_dir.mkdir()
            target_dir.mkdir()
            source = source_dir / "photo.jpg"
            source.write_bytes(b"image-data")

            result = copy_paths_to_directory([str(source)], str(target_dir), str(target_dir))
            self.assertEqual(len(result["copied"]), 1)
            self.assertEqual((target_dir / "photo.jpg").read_bytes(), b"image-data")

            result = copy_paths_to_directory([str(source)], str(target_dir), str(target_dir))
            self.assertFalse(result["copied"])
            self.assertTrue(result["skipped"])
            self.assertEqual((target_dir / "photo.jpg").read_bytes(), b"image-data")

    def test_copy_paths_rejects_destination_outside_selected_volume(self):
        with tempfile.TemporaryDirectory() as parent:
            root = Path(parent) / "volume"
            outside = Path(parent) / "outside"
            source = Path(parent) / "source.txt"
            root.mkdir()
            outside.mkdir()
            source.write_text("x", encoding="utf-8")
            result = copy_paths_to_directory([str(source)], str(outside), str(root))
            self.assertFalse(result["copied"])
            self.assertTrue(result["errors"])


    def test_search_is_cancellable(self):
        with tempfile.TemporaryDirectory() as root:
            for index in range(10):
                (Path(root) / f"item-{index}.txt").write_text("x", encoding="utf-8")
            result = search_windows_volume(root, "item", cancel_check=lambda: True)
            self.assertTrue(result["cancelled"])
            self.assertEqual(result["scanned"], 0)

    def test_search_stats_only_matching_files_not_every_file(self):
        with tempfile.TemporaryDirectory() as root:
            for index in range(30):
                (Path(root) / f"unmatched-{index}.txt").write_text("x", encoding="utf-8")
            (Path(root) / "wanted-photo.raw").write_bytes(b"x")
            from diskrescue.file_browser import _windows_entry_metadata
            with patch("diskrescue.file_browser._windows_entry_metadata", wraps=_windows_entry_metadata) as metadata:
                result = search_windows_volume(root, "wanted-photo")
            self.assertEqual([Path(item["path"]).name for item in result["entries"]], ["wanted-photo.raw"])
            self.assertEqual(metadata.call_count, 1)

    def test_search_defaults_are_bounded_for_interactive_use(self):
        self.assertEqual(DEFAULT_SEARCH_SCAN_LIMIT, 30_000)
        self.assertEqual(DEFAULT_SEARCH_RESULT_LIMIT, 500)
        self.assertEqual(DEFAULT_SEARCH_TIME_LIMIT_SECONDS, 20.0)


if __name__ == "__main__":
    unittest.main()
