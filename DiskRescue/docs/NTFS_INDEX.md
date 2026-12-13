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

## USN Journal incremental synchronization

When the volume has an active USN Journal, the index stores its Journal ID and the last fully applied USN position.

- The initial MFT enumeration captures the Journal ID / NextUsn before scanning, then replays journal records that arrived during enumeration before publishing the index.
- Subsequent directory navigation, refreshes and searches query the current journal and use `FSCTL_READ_USN_JOURNAL` to apply changes to SQLite.
- File create, delete, rename-old, rename-new, basic-information and reparse-point events update the matching file-reference / parent-reference rows.
- FTS5 rows are updated in the same SQLite transaction as the directory index.
- Hard-link change events deliberately invalidate the incremental path and require a full MFT rebuild; the current implementation does not guess how to reconcile multiple names.
- The saved Journal ID and USN position are checked against the current ID, `FirstUsn` and `LowestValidUsn`. Journal recreation, deletion, wrap/truncation gaps, stalled reads or unrecognized state fail closed and trigger a full rebuild on the next search.
- If the volume has no active USN Journal, DiskRescue keeps a clearly identified snapshot and reports that automatic updates are unavailable. It does not create a Journal because that would modify the volume.

## Remaining limitations

The index is refreshed on directory navigation, refresh and search; there is not yet a permanent background watcher while the browser is idle. Non-NTFS volumes continue using their existing browser/search backends. The index is for names and directory relationships, not file-content search. The current NTFS raw indexer supports drive-letter volumes only.

## Known scope

- Windows NTFS volumes with drive letters are supported by this first implementation.
- FAT32, exFAT, ReFS, network shares, and volumes mounted only through a volume GUID path continue using the existing browser/search code.
- The MFT index provides names and parent relationships. File size and live timestamps are read from the mounted volume for the bounded set of rows being displayed.
- The USN record timestamp is not a substitute for NTFS Standard Information creation time.