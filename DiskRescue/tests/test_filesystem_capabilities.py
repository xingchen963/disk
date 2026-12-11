import unittest

from diskrescue.partition.filesystems import get_filesystem_capabilities


class FilesystemCapabilityTests(unittest.TestCase):
    def test_known_filesystem_enables_recognition_only(self):
        capabilities = get_filesystem_capabilities("NTFS")
        self.assertEqual(capabilities.name, "NTFS")
        self.assertEqual(capabilities.category, "filesystem")
        self.assertTrue(capabilities.signature_detection)
        self.assertFalse(capabilities.metadata_read)
        self.assertFalse(capabilities.directory_browse)
        self.assertFalse(capabilities.format)
        self.assertFalse(capabilities.resize)
        self.assertFalse(capabilities.repair)
        self.assertFalse(capabilities.writable)
        self.assertEqual(capabilities.supported_operations, ("signature_detection",))

    def test_existing_detector_names_are_normalized(self):
        cases = {
            "Apple APFS": "APFS",
            "Apple HFS+": "HFS+",
            "Apple HFSX": "HFSX",
            "BitLocker 加密卷": "BitLocker",
            "LUKS 加密容器": "LUKS",
            "Linux LVM PV": "Linux LVM PV",
            "Linux Swap": "Linux Swap",
        }
        for detected_name, expected in cases.items():
            with self.subTest(detected_name=detected_name):
                self.assertEqual(
                    get_filesystem_capabilities(detected_name).name,
                    expected,
                )

    def test_container_and_volume_member_categories_are_distinct(self):
        self.assertEqual(
            get_filesystem_capabilities("LUKS").category,
            "encrypted_container",
        )
        self.assertEqual(
            get_filesystem_capabilities("Linux LVM PV").category,
            "volume_manager",
        )
        self.assertEqual(
            get_filesystem_capabilities("RAID").category,
            "volume_member",
        )

    def test_unknown_filesystem_has_no_claimed_capabilities(self):
        capabilities = get_filesystem_capabilities("some future filesystem")
        self.assertEqual(capabilities.category, "unknown")
        self.assertFalse(capabilities.signature_detection)
        self.assertEqual(capabilities.supported_operations, ())

    def test_empty_name_is_safe(self):
        capabilities = get_filesystem_capabilities(None)
        self.assertEqual(capabilities.name, "Unknown")
        self.assertEqual(capabilities.category, "unknown")


if __name__ == "__main__":
    unittest.main()
