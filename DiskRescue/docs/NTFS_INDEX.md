# NTFS MFT Index (Read-Only)

## Current implementation

DiskRescue now has an isolated NTFS index core in `diskrescue/ntfs_index.py`.

- Opens a drive-letter NTFS volume as `\\.\X:` with `GENERIC_READ` only.
- Enumerates file records through `FSCTL_ENUM_USN_DATA`.
- Parses bounded `USN_RECORD_V2` and `USN_RECORD_V3` entries.
- Stores file reference, parent reference, name, attributes and journal timestamp in a SQLite database under `%LOCALAPPDATA%\DiskRescue\NTFSIndex`.
- Uses SQLite FTS5's trigram tokenizer when available, with a safe SQLite substring-query fallback.
- Resolves paths through parent file references and refuses paths outside the selected volume root.
- Uses a temporary database and publishes it only after a complete enumeration. Cancellation or failure does not publish a partial index.
- Does not mount, dismount, repair, format, decrypt, or write to the indexed volume.

## UI integration

The Windows file browser can use the local index for directory listing and name searches. The first NTFS search performs a full MFT enumeration; later queries use the local SQLite index. Once a snapshot exists, typing in the search box triggers a 220 ms debounced indexed search (Enter and the Search button remain available). The file browser also exposes an explicit **Build / Rebuild NTFS Index** action.

The SQLite file is stored on the Windows system volume, not on the volume being indexed.

## Important limitation in this first iteration

USN Journal incremental replay is not implemented yet. The index represents a full-scan snapshot. After files are created, deleted, renamed or moved, use **Build / Rebuild NTFS Index** before relying on search results. The UI surfaces this limitation instead of claiming the index is live.

The next implementation step is to add journal identity / range validation and `FSCTL_READ_USN_JOURNAL` replay. The journal ID and `FirstUsn` range must be checked; if the journal is recreated or entries have been deleted, DiskRescue must discard the incremental path and perform a full rebuild.

## Known scope

- Windows NTFS volumes with drive letters are supported by this first implementation.
- FAT32, exFAT, ReFS, network shares, and volumes mounted only through a volume GUID path continue using the existing browser/search code.
- The MFT index provides names and parent relationships. File size and live timestamps are read from the mounted volume for the bounded set of rows being displayed.
- The USN record timestamp is not a substitute for NTFS Standard Information creation time.