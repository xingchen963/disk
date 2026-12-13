"""Conservative filesystem capability registry.

Detection is not proof that a filesystem is healthy or recoverable. Capabilities
describe only features already implemented by DiskRescue, not format theory.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FilesystemCapabilities:
    name: str
    category: str
    signature_detection: bool = False
    windows_volume_browse: bool = False
    metadata_read: bool = False
    directory_browse: bool = False
    file_content_read: bool = False
    raw_file_content_read: bool = False
    check: bool = False
    format: bool = False
    resize: bool = False
    shrink: bool = False
    grow: bool = False
    change_label: bool = False
    clone: bool = False
    repair: bool = False
    decrypt: bool = False
    file_recovery: bool = False
    partition_write: bool = False

    @property
    def writable(self) -> bool:
        return any((
            self.format, self.resize, self.shrink, self.grow,
            self.change_label, self.repair, self.partition_write,
        ))

    @property
    def supported_operations(self) -> tuple[str, ...]:
        return tuple(
            field for field in (
                "signature_detection", "windows_volume_browse", "metadata_read",
                "directory_browse", "file_content_read", "raw_file_content_read",
                "check", "format", "resize", "shrink", "grow", "change_label",
                "clone", "repair", "decrypt", "file_recovery", "partition_write",
            )
            if getattr(self, field)
        )


_RECOGNIZED: dict[str, tuple[str, str]] = {
    "ntfs": ("NTFS", "filesystem"),
    "fat": ("FAT", "filesystem"),
    "fat12": ("FAT12", "filesystem"),
    "fat16": ("FAT16", "filesystem"),
    "fat32": ("FAT32", "filesystem"),
    "exfat": ("exFAT", "filesystem"),
    "refs": ("ReFS", "filesystem"),
    "ext2": ("ext2", "filesystem"),
    "ext3": ("ext3", "filesystem"),
    "ext4": ("ext4", "filesystem"),
    "xfs": ("XFS", "filesystem"),
    "btrfs": ("Btrfs", "filesystem"),
    "hfs+": ("HFS+", "filesystem"),
    "hfsx": ("HFSX", "filesystem"),
    "apfs": ("APFS", "container"),
    "ufs": ("UFS", "filesystem"),
    "ufs1/ffs": ("UFS1/FFS", "filesystem"),
    "ufs2/ffs": ("UFS2/FFS", "filesystem"),
    "zfs": ("ZFS", "filesystem"),
    "iso9660": ("ISO 9660", "filesystem"),
    "udf": ("UDF", "filesystem"),
    "bitlocker": ("BitLocker", "encrypted_container"),
    "luks": ("LUKS", "encrypted_container"),
    "linux lvm pv": ("Linux LVM PV", "volume_manager"),
    "linux swap": ("Linux Swap", "swap"),
    "raid": ("RAID member", "volume_member"),
}

_ALIASES = {
    "apple apfs": "apfs",
    "apple hfs+": "hfs+",
    "apple hfsx": "hfsx",
    "refs（签名候选）": "refs",
    "bitlocker 加密卷": "bitlocker",
    "luks 加密容器": "luks",
    "linux lvm": "linux lvm pv",
    "linux swap（按分区类型推断）": "linux swap",
    "linux swap（按分区类型推断，未验证卷内容）": "linux swap",
    "linux lvm（按分区类型推断）": "linux lvm pv",
    "raid 成员分区（按分区类型推断）": "raid",
}


def _normalize(name: str) -> str:
    value = str(name or "").strip().casefold()
    return _ALIASES.get(value, value)


def get_filesystem_capabilities(name: str | None) -> FilesystemCapabilities:
    """Return conservative capabilities for a detected filesystem/container.

    Unknown names intentionally return an all-disabled result. Signature
    recognition is the only capability enabled by this static registry.
    Runtime Windows/HFS browsing is attached by the disk-layout probe.
    """
    key = _normalize(name or "")
    entry = _RECOGNIZED.get(key)
    if entry is None:
        return FilesystemCapabilities(name=str(name or "Unknown"), category="unknown")
    canonical, category = entry
    return FilesystemCapabilities(
        name=canonical,
        category=category,
        signature_detection=True,
    )
