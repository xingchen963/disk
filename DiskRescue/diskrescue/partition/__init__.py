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
from .recovery_simulation import (
    GPTRecoverySimulationError, GPTRecoverySimulationResult,
    simulate_gpt_backup_restore,
)
from .transaction import (
    BackupExtent, PartitionTableBackup, TransactionPreflight, TransactionSafetyError,
    capture_partition_table_backup, verify_backup_matches_layout,
    verify_transaction_preflight,
)

__all__ = [
    "BackupExtent", "DiskIdentity", "GPTRecoverySimulationError", "GPTRecoverySimulationResult", "FilesystemCapabilities", "FreeExtent", "OperationQueue", "OperationStatus",
    "OperationType", "Partition", "PartitionLayout", "PartitionRole",
    "PartitionTableBackup", "PartitionTableType", "PlanResult", "PlannedOperation",
    "TransactionPreflight", "TransactionSafetyError",
    "calculate_free_extents", "capture_partition_table_backup", "simulate_gpt_backup_restore", "get_filesystem_capabilities",
    "validate_layout", "verify_backup_matches_layout", "verify_transaction_preflight",
    "plan_copy", "plan_create",
    "plan_delete", "plan_merge", "plan_resize", "plan_split",
]
