"""Read-only filesystem identification and capability discovery."""
from .capabilities import FilesystemCapabilities, get_filesystem_capabilities
from .probe import probe_filesystem_bytes, probe_partition_filesystem

__all__ = [
    "FilesystemCapabilities",
    "get_filesystem_capabilities",
    "probe_filesystem_bytes",
    "probe_partition_filesystem",
]
