import ctypes
import os
import struct
import tempfile
import unittest
from ctypes import wintypes
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import diskrescue.ntfs_index as ntfs_index_module
from diskrescue.ntfs_index import (
    NTFSIndex,
    NTFSIndexNeedsRebuild,
    USN_REASON_FILE_CREATE,
    USN_REASON_FILE_DELETE,
    USN_REASON_HARD_LINK_CHANGE,
    USN_REASON_RENAME_NEW_NAME,
    USN_REASON_RENAME_OLD_NAME,
    _connect_database,
    _set_metadata,
    apply_usn_records,
    check_journal_continuity,
    parse_usn_journal_data,
    parse_usn_records,
)


def make_usn_v2_record(
    frn: int,
    parent_frn: int,
    name: str,
    attributes: int = 0x20,
    usn: int = 123,
    timestamp: int = 132537600000000000,
) -> bytes:
    encoded_name = name.encode("utf-16le")
    name_offset = 60
    record_length = name_offset + len(encoded_name)
    record = bytearray(record_length)
    struct.pack_into("<IHH", record, 0, record_length, 2, 0)
    struct.pack_into("<QQqq", record, 8, frn, parent_frn, usn, timestamp)
    struct.pack_into("<I", record, 40, 0x00000001)
    struct.pack_into("<I", record, 44, 0)
    struct.pack_into("<I", record, 48, 0)
    struct.pack_into("<I", record, 52, attributes)
    struct.pack_into("<HH", record, 56, len(encoded_name), name_offset)
    record[name_offset:] = encoded_name
    return bytes(record)



class VolumeInformationDetectionTests(unittest.TestCase):
    def test_ntfs_detection_and_cache_identity_use_filesystem_name_buffer(self):
        class FakeGetVolumeInformation:
            def __call__(
                self, root, volume_name, volume_name_size, serial,
                max_component, flags, filesystem_name, filesystem_name_size,
            ):
                # A non-NTFS label ensures the code reads the final
                # lpFileSystemNameBuffer argument, not lpVolumeNameBuffer.
                volume_name.value = "ARCHIVE_DISK"
                if filesystem_name is not None:
                    filesystem_name.value = "NTFS"
                ctypes.cast(
                    serial, ctypes.POINTER(wintypes.DWORD)
                ).contents.value = 0xAB12CD34
                return 1

        fake_kernel32 = SimpleNamespace(
            GetVolumeInformationW=FakeGetVolumeInformation()
        )
        with (
            patch.object(ntfs_index_module.os, "name", "nt"),
            patch.object(
                ntfs_index_module.ctypes, "WinDLL",
                return_value=fake_kernel32, create=True,
            ),
            patch.object(ntfs_index_module.os.path, "abspath", return_value="F:\\"),
            patch.object(
                ntfs_index_module.os.path, "splitdrive",
                return_value=("F:", "\\\\"),
            ),
        ):
            self.assertTrue(ntfs_index_module.is_ntfs_volume("F:\\\\"))
            self.assertEqual(
                ntfs_index_module.volume_identity("F:\\\\"),
                "F_AB12CD34",
            )


class USNJournalContinuityTests(unittest.TestCase):
    def test_parses_usn_journal_data_v0(self):
        raw = struct.pack("<QqqqqQQ", 77, 100, 500, 90, 900, 1024 * 1024, 4096)
        parsed = parse_usn_journal_data(raw)
        self.assertEqual(parsed["journal_id"], 77)
        self.assertEqual(parsed["first_usn"], 100)
        self.assertEqual(parsed["next_usn"], 500)
        self.assertEqual(parsed["lowest_valid_usn"], 90)
        self.assertEqual(parsed["maximum_size"], 1024 * 1024)

    def test_rejects_truncated_usn_journal_data(self):
        with self.assertRaises(ValueError):
            parse_usn_journal_data(bytes(55))

    def test_accepts_contiguous_journal_position(self):
        current = {
            "journal_id": 77, "first_usn": 100,
            "next_usn": 500, "lowest_valid_usn": 90,
        }
        result = check_journal_continuity(77, 250, current)
        self.assertTrue(result["ok"])
        self.assertFalse(result["needs_rebuild"])

    def test_requires_rebuild_when_journal_identity_changes(self):
        current = {
            "journal_id": 78, "first_usn": 100,
            "next_usn": 500, "lowest_valid_usn": 90,
        }
        result = check_journal_continuity(77, 250, current)
        self.assertFalse(result["ok"])
        self.assertTrue(result["needs_rebuild"])

    def test_requires_rebuild_when_saved_usn_falls_before_valid_range(self):
        current = {
            "journal_id": 77, "first_usn": 300,
            "next_usn": 500, "lowest_valid_usn": 250,
        }
        result = check_journal_continuity(77, 200, current)
        self.assertTrue(result["needs_rebuild"])


class USNJournalApplyTests(unittest.TestCase):
    def _make_record(self, frn, parent_frn, name, reason):
        return {
            "frn": frn,
            "parent_frn": parent_frn,
            "name": name,
            "name_fold": name.casefold(),
            "attributes": 0x20,
            "usn": 200,
            "timestamp": 132537600000000000,
            "is_dir": False,
            "is_reparse": False,
            "reason": reason,
        }

    def test_applies_file_create_rename_and_delete_records(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = str(Path(directory) / "journal.sqlite3")
            connection = _connect_database(db_path)
            root = "0005000000000005"
            old_name = self._make_record("0001000000000100", root, "Old.txt", USN_REASON_FILE_CREATE)
            created = apply_usn_records(connection, [old_name])
            self.assertEqual(created["inserted_or_updated"], 1)

            renamed_old = self._make_record(
                "0001000000000100", root, "Old.txt", USN_REASON_RENAME_OLD_NAME
            )
            renamed_new = self._make_record(
                "0001000000000100", root, "New.txt", USN_REASON_RENAME_NEW_NAME
            )
            apply_usn_records(connection, [renamed_old, renamed_new])
            names = [
                row[0] for row in connection.execute(
                    "SELECT name FROM entries WHERE frn=?", ("0001000000000100",)
                )
            ]
            self.assertEqual(names, ["New.txt"])

            deleted = self._make_record(
                "0001000000000100", root, "New.txt", USN_REASON_FILE_DELETE
            )
            result = apply_usn_records(connection, [deleted])
            self.assertEqual(result["deleted"], 1)
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM entries WHERE frn=?", ("0001000000000100",)
                ).fetchone()[0],
                0,
            )
            connection.close()

    def test_incremental_updates_keep_fts_rows_in_sync(self):
        with tempfile.TemporaryDirectory() as directory:
            connection = _connect_database(str(Path(directory) / "journal-fts.sqlite3"))
            try:
                connection.execute(
                    "CREATE VIRTUAL TABLE names_fts USING fts5(name, tokenize='trigram')"
                )
            except Exception as exc:
                connection.close()
                self.skipTest(f"SQLite FTS5 trigram tokenizer unavailable: {exc}")

            root = "0005000000000005"
            created = self._make_record(
                "0001000000000100", root, "AlphaDocument.txt", USN_REASON_FILE_CREATE
            )
            apply_usn_records(connection, [created], fts_enabled=True)
            row = connection.execute(
                "SELECT row_id FROM entries WHERE name=?", ("AlphaDocument.txt",)
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM names_fts WHERE names_fts MATCH ?",
                    ('"AlphaDocument"',),
                ).fetchone()[0],
                1,
            )

            old_name = self._make_record(
                "0001000000000100", root, "AlphaDocument.txt", USN_REASON_RENAME_OLD_NAME
            )
            new_name = self._make_record(
                "0001000000000100", root, "BetaDocument.txt", USN_REASON_RENAME_NEW_NAME
            )
            apply_usn_records(connection, [old_name, new_name], fts_enabled=True)
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM names_fts WHERE names_fts MATCH ?",
                    ('"AlphaDocument"',),
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM names_fts WHERE names_fts MATCH ?",
                    ('"BetaDocument"',),
                ).fetchone()[0],
                1,
            )
            connection.close()

    def test_hard_link_change_requires_full_rebuild(self):
        with tempfile.TemporaryDirectory() as directory:
            connection = _connect_database(str(Path(directory) / "journal.sqlite3"))
            record = self._make_record(
                "0001000000000100", "0005000000000005",
                "link.txt", USN_REASON_HARD_LINK_CHANGE,
            )
            with self.assertRaises(NTFSIndexNeedsRebuild):
                apply_usn_records(connection, [record])
            connection.close()


class USNRecordParserTests(unittest.TestCase):
    def test_parses_usn_record_v2_fields_and_utf16_name(self):
        raw = make_usn_v2_record(
            frn=0x0001000000000100,
            parent_frn=0x0005000000000005,
            name="测试文件.txt",
            attributes=0x20,
        )
        records = parse_usn_records(raw)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["frn"], "0001000000000100")
        self.assertEqual(records[0]["parent_frn"], "0005000000000005")
        self.assertEqual(records[0]["name"], "测试文件.txt")
        self.assertEqual(records[0]["name_fold"], "测试文件.txt")
        self.assertFalse(records[0]["is_dir"])
        self.assertEqual(records[0]["attributes"], 0x20)

    def test_parses_multiple_records_without_crossing_record_boundaries(self):
        first = make_usn_v2_record(0x100, 0x5000000000005, "one.txt")
        second = make_usn_v2_record(0x101, 0x5000000000005, "two.txt")
        records = parse_usn_records(first + second)
        self.assertEqual([item["name"] for item in records], ["one.txt", "two.txt"])

    def test_rejects_truncated_or_invalid_name_ranges(self):
        raw = bytearray(make_usn_v2_record(0x100, 0x5000000000005, "bad.txt"))
        with self.assertRaises(ValueError):
            parse_usn_records(raw[:-1])

        raw = bytearray(make_usn_v2_record(0x100, 0x5000000000005, "bad.txt"))
        struct.pack_into("<H", raw, 58, 59)
        with self.assertRaises(ValueError):
            parse_usn_records(raw)

    def test_parses_usn_record_v3_128_bit_file_references(self):
        name = "refs.txt".encode("utf-16le")
        name_offset = 76
        raw = bytearray(name_offset + len(name))
        struct.pack_into("<IHH", raw, 0, len(raw), 3, 0)
        raw[8:24] = (1 << 80 | 0x100).to_bytes(16, "little")
        raw[24:40] = (1 << 80 | 5).to_bytes(16, "little")
        struct.pack_into("<qq", raw, 40, 55, 132537600000000000)
        struct.pack_into("<I", raw, 56, 1)
        struct.pack_into("<I", raw, 60, 0)
        struct.pack_into("<I", raw, 64, 0)
        struct.pack_into("<I", raw, 68, 0x20)
        struct.pack_into("<HH", raw, 72, len(name), name_offset)
        raw[name_offset:] = name

        records = parse_usn_records(raw)
        self.assertEqual(records[0]["major_version"], 3)
        self.assertEqual(records[0]["name"], "refs.txt")
        self.assertEqual(len(records[0]["frn"]), 32)


class NTFSIndexQueryTests(unittest.TestCase):
    def _make_index(self, root: str, db_path: str) -> None:
        root_frn = "0005000000000005"
        users_frn = "0001000000000100"
        docs_frn = "0001000000000200"
        connection = _connect_database(db_path)
        rows = [
            (users_frn, root_frn, "Users", "users", 0x10, 1, 132537600000000000, 1, 0),
            (docs_frn, users_frn, "Documents", "documents", 0x10, 2, 132537600000000000, 1, 0),
            ("0001000000000300", docs_frn, "ProjectNotes.txt", "projectnotes.txt",
             0x20, 3, 132537600000000000, 0, 0),
            ("0001000000000400", root_frn, "root.bin", "root.bin",
             0x20, 4, 132537600000000000, 0, 0),
        ]
        connection.executemany(
            "INSERT INTO entries("
            "frn,parent_frn,name,name_fold,attributes,usn,timestamp,is_dir,is_reparse"
            ") VALUES(?,?,?,?,?,?,?,?,?)",
            rows,
        )
        _set_metadata(connection, {
            "state": "ready",
            "root_path": os.path.abspath(root),
            "root_frn": root_frn,
            "volume_serial": "TEST",
            "record_count": str(len(rows)),
            "fts_enabled": "0",
        })
        connection.commit()
        connection.close()

    def test_lists_indexed_directory_children_and_resolves_nested_paths(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as cache:
            db_dir = Path(cache) / "index cache with spaces"
            db_dir.mkdir()
            db_path = str(db_dir / "index.sqlite3")
            self._make_index(root, db_path)
            with NTFSIndex(db_path, root) as index:
                top = index.list_directory(root)
                self.assertEqual(top["error"], "")
                self.assertEqual([entry["name"] for entry in top["entries"]], ["Users", "root.bin"])
                nested = index.list_directory(os.path.join(root, "Users", "Documents"))
                self.assertEqual(nested["error"], "")
                self.assertEqual([entry["name"] for entry in nested["entries"]], ["ProjectNotes.txt"])

    def test_search_returns_full_path_from_parent_reference_chain(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as cache:
            db_dir = Path(cache) / "index cache with spaces"
            db_dir.mkdir()
            db_path = str(db_dir / "index.sqlite3")
            self._make_index(root, db_path)
            with NTFSIndex(db_path, root) as index:
                result = index.search("projectnotes")
                self.assertEqual(result["error"], "")
                self.assertEqual(len(result["entries"]), 1)
                self.assertEqual(
                    result["entries"][0]["path"],
                    os.path.join(root, "Users", "Documents", "ProjectNotes.txt"),
                )
                self.assertEqual(result["entries"][0]["id_type"], "MFT FRN")

    def test_search_skips_entries_with_orphaned_parent_references(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as cache:
            db_path = str(Path(cache) / "orphan.sqlite3")
            self._make_index(root, db_path)
            connection = _connect_database(db_path)
            orphan = (
                "0001000000000500", "0001000000000999", "lost-child.txt",
                "lost-child.txt", 0x20, 5, 132537600000000000, 0, 0,
            )
            connection.execute(
                "INSERT INTO entries("
                "frn,parent_frn,name,name_fold,attributes,usn,timestamp,is_dir,is_reparse"
                ") VALUES(?,?,?,?,?,?,?,?,?)",
                orphan,
            )
            connection.commit()
            connection.close()
            with NTFSIndex(db_path, root) as index:
                result = index.search("lost-child")
                self.assertEqual(result["error"], "")
                self.assertEqual(result["entries"], [])

    def test_directory_resolution_blocks_paths_outside_selected_root(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as cache:
            db_dir = Path(cache) / "index cache with spaces"
            db_dir.mkdir()
            db_path = str(db_dir / "index.sqlite3")
            self._make_index(root, db_path)
            outside = str(Path(root).parent / "outside")
            with NTFSIndex(db_path, root) as index:
                result = index.list_directory(outside)
                self.assertIn("超出当前分区范围", result["error"])


if __name__ == "__main__":
    unittest.main()
