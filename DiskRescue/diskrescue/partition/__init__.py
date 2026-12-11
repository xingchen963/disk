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
from .gpt_transaction import (
    FileGPTJournalStore, GPTRestoreJournal, GPTRestoreTransactionResult,
    InMemoryGPTJournalStore, SparseMemoryVirtualDisk, VirtualDiskOnlyError,
    recover_interrupted_gpt_restore, restore_gpt_backup_to_virtual_disk,
)
from .transaction import (
    BackupExtent, PartitionTableBackup, TransactionPreflight, TransactionSafetyError,
    capture_partition_table_backup, verify_backup_matches_layout,
    verify_transaction_preflight,
)

__all__ = [
    "BackupExtent", "DiskIdentity", "GPTRecoverySimulationError",
    "GPTRecoverySimulationResult", "GPTRestoreJournal",
    "GPTRestoreTransactionResult", "FilesystemCapabilities", "FreeExtent",
    "FileGPTJournalStore", "InMemoryGPTJournalStore", "OperationQueue", "OperationStatus",
    "OperationType", "Partition", "PartitionLayout", "PartitionRole",
    "PartitionTableBackup", "PartitionTableType", "PlanResult",
    "PlannedOperation", "SparseMemoryVirtualDisk", "TransactionPreflight",
    "TransactionSafetyError", "VirtualDiskOnlyError",
    "calculate_free_extents", "capture_partition_table_backup",
    "get_filesystem_capabilities", "recover_interrupted_gpt_restore",
    "restore_gpt_backup_to_virtual_disk", "simulate_gpt_backup_restore",
    "validate_layout", "verify_backup_matches_layout",
    "verify_transaction_preflight", "plan_copy", "plan_create",
    "plan_delete", "plan_merge", "plan_resize", "plan_split",
]
