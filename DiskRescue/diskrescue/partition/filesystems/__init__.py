"""Read-only filesystem identification and conservative capability discovery."""
from .capabilities import FilesystemCapabilities, get_filesystem_capabilities

__all__ = ["FilesystemCapabilities", "get_filesystem_capabilities"]
