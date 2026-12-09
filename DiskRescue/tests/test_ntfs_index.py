import os
import struct
import tempfile
import unittest
from pathlib import Path

from diskrescue.ntfs_index import (
    NTFSIndex,
    _connect_database,
    _set_metadata,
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
