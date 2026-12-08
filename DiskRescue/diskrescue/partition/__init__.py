"""Public entry points for the DiskRescue partition manager core."""
from .models import (
    DiskIdentity, FreeExtent, OperationStatus, OperationType, Partition,
    PartitionLayout, PartitionRole, PartitionTableType,
)
from .operations import (
    OperationQueue, PlanResult, PlannedOperation, plan_copy, plan_create,
    plan_delete, plan_merge, plan_resize, plan_split,
)
from .validator import calculate_free_extents, validate_layout
from .filesystems import FilesystemCapabilities, get_filesystem_capabilities

__all__ = [
    "DiskIdentity", "FilesystemCapabilities", "FreeExtent", "OperationQueue", "OperationStatus",
    "OperationType", "Partition", "PartitionLayout", "PartitionRole",
    "PartitionTableType", "PlanResult", "PlannedOperation",
    "calculate_free_extents", "get_filesystem_capabilities", "validate_layout", "plan_copy", "plan_create",
    "plan_delete", "plan_merge", "plan_resize", "plan_split",
]
