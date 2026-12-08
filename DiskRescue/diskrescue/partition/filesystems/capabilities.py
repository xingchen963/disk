"""Conservative filesystem capability registry.

A recognized on-disk signature is not proof that a filesystem can be mounted,
checked, resized, repaired, or safely written. Until a dedicated backend is
implemented and tested, those operations remain explicitly unsupported.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FilesystemCapabilities:
    name: str
    category: str
    signature_detection: bool = False
    metadata_read: bool = False
    directory_browse: bool = False
    check: bool = False
    format: bool = False
    resize: bool = False
    shrink: bool = False
    grow: bool = False
    change_label: bool = False
    clone: bool = False
    repair: bool = False

    @property
    def writable(self) -> bool:
        return any((
            self.format, self.resize, self.shrink, self.grow,
            self.change_label, self.repair,
        ))

    @property
    def supported_operations(self) -> tuple[str, ...]:
        return tuple(
            field for field in (
                "metadata_read", "directory_browse", "check", "format",
                "resize", "shrink", "grow", "change_label", "clone", "repair",
            )
            if getattr(self, field)
        )


# Stage 3 begins with recognition coverage only. No filesystem operation
# backend is advertised as available until it has its own implementation.
_RECOGNIZED: dict[str, tuple[str, str]] = {
    "ntfs": ("NTFS", "filesystem"),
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
    recognition is the only capability enabled by this initial registry.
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
