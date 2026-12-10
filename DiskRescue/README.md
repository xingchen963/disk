# DiskRescue

DiskRescue is an early-stage Windows disk diagnostics and data-rescue project.

## Interface
- The workbench uses a dark charcoal theme across the disk tree, partition tables, properties, SMART report, tabs, menus, toolbars, scrollbars, and status bar.
- Partition-map colors keep their capacity meaning; separators and drive labels are adjusted for contrast.

## File browsing
- Mounted Windows volumes with a drive letter can be browsed one directory at a time. Folder double-click navigates; Back, Up, Refresh, path entry, and recursive filename search across the selected volume are available.
- NTFS volumes can build a local read-only MFT name index in SQLite under the Windows user's LocalAppData directory. After the first full enumeration, directory navigation and filename searches use the local index; a search starts only when the user presses Enter or clicks the Search button.
- When an NTFS volume has an active USN Journal, DiskRescue records the Journal ID and last applied USN, replays changes that occur during the initial MFT scan, and incrementally updates creates, deletes, renames and supported metadata changes during later navigation/search. Journal ID changes, truncation gaps, hard-link changes or stalled reads invalidate incremental sync and require a full rebuild. If no Journal is active, the UI reports that the index is only a snapshot.
- FAT32, exFAT, ReFS, and other non-NTFS volumes continue to use the existing bounded recursive search. Directory/search work runs in background workers and can be cancelled; directory navigation uses a small recent-folder cache.
- The physical-disk tree has a right-click menu with refresh and safe eject. Safe eject is offered only for USB / SD / MMC devices that Windows does not identify as boot or system disks; Windows Configuration Manager performs the PnP eject request and can refuse it when files or handles remain in use.
- The Windows file browser supports clipboard copy/paste and moving selected files or folders to the Windows Recycle Bin. Paste never overwrites an existing item; links/reparse points and the selected volume root are protected. These actions are only enabled for mounted Windows volumes.
- Directory listings and recursive searches do not follow symbolic links or Windows reparse points and are constrained to the selected partition root.
- Double-clicking a mounted-volume file opens it with the Windows default file association; the “文本预览” button retains a bounded 128 KiB read-only preview.
- Executables, scripts, installers, registry files, shortcuts, and similar formats require explicit confirmation before the default handler is launched.
- The file list shows modification time followed by creation time. Windows uses the native birth/creation timestamp; HFS+ / HFSX uses Catalog createDate. Missing values are shown as unknown.
- HFS+ / HFSX directories can be navigated from the already-read Catalog B-tree. File names, CNIDs, and logical sizes are shown; file contents are not yet readable because Data Fork extent mapping is not implemented. Search and write actions remain disabled for these unmounted volumes.
- Unmounted, encrypted, unsupported, or inaccessible partitions are not mounted or modified automatically. The browser reports why they cannot be opened.

## File browser presentation and identifiers
- File and directory names use native Windows/Qt system icons; link/reparse-point entries use a distinct link icon and are never followed.
- The identifier column shows a Windows file ID when the platform exposes a non-zero file index, or an HFS+ / HFSX CNID from the Catalog B-tree.
- “用系统程序打开” requests Windows shell association for mounted-volume files. Raw HFS+ / HFSX Catalog entries cannot be launched because those volumes are not mounted.
- A Windows file ID is a volume-scoped filesystem object identifier; an HFS+ CNID is a Catalog Node ID used to associate catalog records and parent/child relationships. Neither should be treated as a path or globally unique identifier.

## Current milestone: physical-disk inventory + read-only partition identification

The application now:
- Enumerates physical disks through Windows Storage (Get-Disk), with Win32_DiskDrive as a fallback. Disk listing does not depend on SMART support.
- Starts an automatic scan when the application opens. A Qt native event filter listens for Windows `WM_DEVICECHANGE` notifications (`DBT_DEVICEARRIVAL`, `DBT_DEVICEREMOVECOMPLETE`, and `DBT_DEVNODES_CHANGED`) so plugging in a disk, safely ejecting it through Windows, or physically removing it automatically refreshes the disk inventory. Bursts of PnP notifications are debounced; refreshes wait until active disk-read or eject workers finish. The Scan Disks button remains available for a manual re-scan.
- Loads the selected disk when its row is clicked.
- Reads SMART data through smartmontools when the device/USB bridge supports passthrough. A SMART failure does not hide the physical disk or prevent partition inspection.
- Reads Windows partition and volume metadata, including partitions without drive letters.
- Reads a small number of metadata sectors from the physical disk in read-only mode. The packaged EXE requests Administrator elevation for this operation.
- Parses GPT (including primary/backup table validation), MBR/EBR (including extended and logical partitions), Apple Partition Map (APM), standalone and MBR-nested BSD Disklabels, and standalone and MBR-nested Solaris VTOC8/VTOC16. APM parsing validates DDM block geometry, every PM entry signature/count, the self-map extent, partition bounds and overlaps; Apple_Free entries are treated as unallocated space. BSD Disklabel parsing validates dual magic, XOR checksum, bounded partition arrays, sector geometry, partition bounds and overlaps; MBR FreeBSD/OpenBSD/NetBSD slices are expanded into bounded child partitions, with FreeBSD relative offsets and OpenBSD/NetBSD absolute offsets handled separately. Solaris VTOC parsing validates the 512-byte label magic and XOR checksum, VTOC sanity/version/count fields, VTOC8 cylinder geometry or VTOC16 direct-sector extents, bounds and overlaps; MBR Solaris x86 slices are inspected after their pboot sector and expanded only when the embedded VTOC structure is recognized.
- The APM, BSD, and Solaris parsers retain readable candidates when supported structures are recognized but checks fail; they mark geometry unverified and keep all partition write/maintenance actions disabled. Embedded table metadata extents are propagated into the parent layout.
- Detects common file-system/container signatures: NTFS, FAT12/16/32, exFAT, ReFS signature candidate, BitLocker, ext2/3/4, XFS, Btrfs, APFS, HFS+, HFSX, Apple CoreStorage, LUKS, Linux Swap, LVM PV, UDF, and ISO 9660.
- Windows Storage is the authoritative physical-disk inventory. SMART results only enrich Windows-confirmed disks; a successful empty Windows inventory stays empty, so stale smartctl aliases (for example `/dev/sdc`) cannot make safely removed devices reappear. SMART-only fallback is retained only when Windows disk enumeration itself fails.
- HFS+ / HFSX volumes are inspected read-only: volume header, allocation bitmap, Catalog B-tree, folder/file names, CNIDs, paths, and data-fork logical sizes are reported when the required metadata extents are readable.
- HFS+ / HFSX catalog inspection does not read file contents, restore files, replay a journal, decrypt volumes, or repair metadata. Extended extents are resolved through the Extents Overflow B-tree where available.
- APFS detection currently remains signature-level only; APFS container/volume parsing is a later milestone.

## Detection limits

- The packaged EXE requests Administrator permission because raw physical-sector metadata reads require elevation on many Windows systems. Without elevation, Windows-reported GPT/MBR layout and mounted-volume file-system information are still shown, but an unmounted hidden partition may only be identified by its partition-type GUID or MBR type.
- A file-system signature match is identification only. It does not mean that DiskRescue can mount, browse, repair, or recover that file system.
- Linux LVM, RAID members, LUKS, BitLocker, and swap areas are identified as container/partition types where possible; their contents are not mounted or decrypted.
- EFI/MSR structural partitions receive a dedicated minimum visual width in the disk map so their type labels remain readable. This is display-only: true byte offsets, capacities, LBA boundaries and hit-testing identities remain unchanged.
- Windows Storage natively reports GPT, MBR, or RAW. APM is parsed and structurally verified from raw sectors when its DDM and complete partition map pass validation. Standalone and MBR-nested BSD Disklabels are parsed when supported layouts and checksums pass validation; FreeBSD slice-relative addressing is handled separately from OpenBSD/NetBSD absolute addressing. Standalone Solaris VTOC8/VTOC16 labels and VTOC labels embedded in supported MBR Solaris x86 slices are parsed read-only. MBR type 0x82 is shared with Linux swap, so a Solaris label is only accepted when its VTOC signature and structure checks match. Embedded VTOC is currently limited to MBR Solaris slices; GPT Solaris containers and deeper recursive partition tables are not expanded. APM/BSD/Solaris parsing has automated memory-image coverage but has not yet been validated against physical APM/BSD/Solaris disks.
- Unknown or damaged partition metadata is reported as unknown; the program must not guess a partition type or file system.

## Requirements
- Windows 10/11 (x64)
- Python 3.10+
- Install dependencies: `pip install -r requirements.txt`
- smartmontools is optional for disk inventory, but required for SMART data. Install it and make `smartctl.exe` available on PATH:
  https://www.smartmontools.org/

## Run from source
```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python main.py
```

## Build an EXE
```powershell
pip install pyinstaller
pyinstaller --noconfirm --clean --windowed --uac-admin --name DiskRescue main.py
```

## Safety rules
1. Disk inventory, partition-table parsing, raw-sector inspection, and file-system metadata parsing are read-only. The separate Windows file-browser copy/paste operations write ordinary files only to the selected mounted volume; delete moves items to the Recycle Bin after confirmation. Raw sectors and partition tables are never written.
2. Do not run destructive tests on a disk containing data you need.
3. If a disk clicks, disconnects, freezes the system, or becomes extremely slow, stop repeated scans.
4. For an unstable disk, image/clone it first with a recovery-oriented tool or consult a professional lab.
5. Always recover files to a different physical disk.
6. A SMART "PASSED" result does not guarantee a healthy disk.

## Development status
This is a source-code prototype, not a tested production recovery tool. Hardware-specific USB bridge behavior, raw-sector access permissions, damaged partition structures, and Windows PE compatibility require validation on real hardware.

## Partition Manager workspace

- GPT create-plan preview requires a verified layout and explicitly selects one continuous unallocated extent. The dialog shows the extent's start/end LBA and capacity; the requested partition size is bounded by that selected extent.
- Unallocated space is not an unknown filesystem partition and is not an existing partition. The gray disk-map area represents space not currently assigned to a partition.
- In the disk map, left-click selects the corresponding partition or verified unallocated extent and synchronizes the partition table/property panel. Right-click a verified free extent to open a create-plan preview pinned to that exact extent.
- Unverified gaps and reserved metadata ranges are not treated as selectable unallocated space. Alignment gaps smaller than about 1 MiB are hidden from the visible partition list; their exact extents remain in the geometry model and are never reclassified as allocatable space.
- The detection-workbench map and the dedicated Partition Manager map share the same hit-testing and selection behavior; creating a plan only adds it to the review queue and never writes to disk.
- Adding a plan to the queue does not change the partition table or write to the disk. GPT serialization and safe write transactions are not implemented.

## Partition Manager (new independent module)

The independent `diskrescue.partition` package establishes the platform-neutral foundation for partition administration: normalized disk/partition/table models, byte-accurate free-space calculation, layout validation, and side-effect-free preview plans for create, delete, adjacent merge, copy, and grow operations. It does **not** write to physical disks yet. See [Partition Manager architecture and roadmap](docs/PARTITION_MANAGER.md).


## Partition transaction safety foundation
- Transaction preflight rechecks the freshly read disk identity, serial, partition-table geometry, layout fingerprint and planned source/target ranges.
- Parser-identified partition-table metadata can be captured through a read-only reader and serialized with per-range and manifest SHA-256 verification. The backup contains table metadata only, not user files.
- A passing preflight is not write authorization. Device locking, backup-file export/restore and all physical partition-table writes remain disabled.

## Filesystem identification and capability limits
- File-system probes report the detected name, source, confidence, validation scope, evidence, warnings, and current application capabilities separately.
- FAT12/16/32 are classified from BPB geometry. UFS1/UFS2 superblock candidates and ZFS vdev-label Uberblock candidates are detected through bounded read-only probes.
- Windows-mounted volumes can be browsed through Windows APIs. HFS+ / HFSX supports read-only Catalog metadata and directory browsing; reading raw HFS file contents is not implemented.
- ext, XFS, Btrfs, APFS, UFS, and ZFS are currently identification-only. BitLocker and LUKS are not decrypted.
- File recovery, decryption, filesystem check/repair, formatting, resizing, cloning, and partition writes remain disabled. See docs/FILESYSTEM_CAPABILITIES.md.


## Read-only hardware validation for the designated 3 TB USB GPT disk

The hardware validation command is intentionally pinned to Windows Disk 2,
model ST3000DM001-1ER166, approximately 3 TB, USB, GPT. It checks the disk
identity twice, parses the GPT layout twice, reads the parser-identified
partition-table metadata twice, and writes a SHA-256-protected metadata backup
to a separate output path. It never writes to the physical test disk.

Run from the DiskRescue directory in an elevated PowerShell window. First create a fresh backup on C: (the existing backup file is never overwritten):

\`\`\`powershell
python -m diskrescue.partition.hardware_test --output "$env:USERPROFILE\\Desktop\\Disk2-partition-table-backup-v2.json" --serial BB3931010220
\`\`\`

Then run the restore simulation against that saved backup:

\`\`\`powershell
python -m diskrescue.partition.hardware_test --simulate-backup "$env:USERPROFILE\\Desktop\\Disk2-partition-table-backup-v2.json"
\`\`\`

The simulation re-enumerates Disk 2 and re-reads its current GPT layout in
read-only mode, then reconstructs the saved metadata only in a sparse
in-memory virtual disk. The backup file must be outside the test disk's
mounted volumes (currently F: and G:). A PASS result verifies the four GPT
CRC32 values, protective MBR, primary/backup consistency, metadata extents,
and recovered partition geometry. It does not write to the physical disk or
prove that the physical disk can be restored or booted from.


- After creating a partition-table metadata backup, DiskRescue reopens the exact destination file, deserializes it, rechecks every SHA-256 and manifest digest, and matches its device identity, layout fingerprint, and metadata extents against the freshly parsed disk. A failed read-back removes the incomplete file and reports a blocked test.
- Drive letters and volume access paths are normalized and de-duplicated before they are exposed in the partition model or read-only hardware-validation report.


## GPT metadata restore simulation

DiskRescue can reconstruct a GPT metadata backup onto a sparse in-memory virtual disk and run the production GPT parser over the reconstructed metadata. It verifies all four independent GPT CRC32 values, the protective MBR, primary/backup consistency, metadata extent locations, and recovered partition geometry/identifiers. A multi-terabyte virtual disk does not allocate its full capacity. The simulation does not open a physical disk or write to a physical device. It currently supports GPT only.


- The hardware-validation module supports --simulate-backup with a saved backup path. It rechecks the current Disk 2 identity and GPT layout read-only, then runs the saved backup through the sparse in-memory GPT restore simulator. Use a newly generated backup created by the current code so the strict layout fingerprint matches the normalized mount-path model.


## GPT transaction journal test

The GPT transaction engine accepts only exact backend types:
`SparseMemoryVirtualDisk`, or the internal `WindowsVHDXDiskBackend` used by
the explicit disposable-VHDX integration command. Arbitrary objects,
subclasses, and physical hardware disks are rejected.

`FileGPTJournalStore` persists the full pre-transaction metadata image and
journal state. It writes a same-directory temporary file, flushes it, and
atomically replaces the prior journal. A new store instance can reload an
interrupted transaction and restore the virtual disk's pre-transaction
metadata. This is a restart-recovery test facility, not a guarantee of
power-loss durability across all Windows filesystems and storage hardware.


## Disposable Windows VHDX integration and GPT transaction test

Run this opt-in test from an elevated PowerShell window:

```powershell
.\.venv\Scripts\python.exe -m diskrescue.partition.windows_vhdx_test --confirm-vhdx-only --confirm-gpt-transaction-vhdx-only
```

The command creates a new 128 MiB expandable VHDX in a random temporary
directory, verifies that Windows maps that exact image to a non-boot,
non-system **File Backed Virtual** disk, initializes GPT, formats one NTFS
partition, writes and SHA-256-verifies a temporary file, and parses the GPT.
The two confirmation flags are intentionally separate: the second one
explicitly authorizes GPT metadata transaction writes, fault injection and
rollback/recovery testing on this disposable VHDX. The old stage 5.7 command
with only `--confirm-vhdx-only` is no longer sufficient to start the test.

It then runs the production GPT metadata transaction engine against that
same disposable VHDX:

- A normal transaction restores all five parser-verified GPT metadata ranges
  and verifies every write by flushing and reading it back.
- A fault injected after Windows accepts the final PMBR write must roll
  the changed GPT metadata back to the exact pre-transaction image.
- A second injected failure on that PMBR rollback forces
  `RECOVERY_REQUIRED`; a fresh backend and a fresh `FileGPTJournalStore`
  reload the saved preimage and recover it.
- A final transaction restores the original GPT metadata before cleanup.

Before raw metadata writes, the test removes the temporary NTFS drive-letter
access path. The backend accepts only the exact newly-created VHDX path under
`%SystemRoot%\Temp\DiskRescue-VHDX-Test-<random-id>`, checks the Windows
`Get-DiskImage` association, File Backed Virtual bus, disk number, UniqueId,
capacity, sector geometry and boot/system flags, then confirms the opened
device number through `IOCTL_STORAGE_GET_DEVICE_NUMBER`. It permits writes
only to the five GPT metadata ranges parsed from that same VHDX; no partition
data or filesystem data range is writable.

The command has no parameter for a physical disk number or an existing VHDX
path. It refuses to use a USB host volume or the designated 3 TB test disk as
the image workspace. If a transaction/recovery check fails, the VHDX and
journal workspace are retained and the report marks the test `BLOCKED`;
do not manually delete a retained workspace before reviewing the journal.

The fresh backend/store test models application-object loss and recovery
from a persisted journal, but it does not terminate a separate process or
certify sudden power-loss behavior. The journal uses file flush and atomic
replacement; hardware/controller cache guarantees remain unproven.


**Host-volume I/O note:** the VHDX container and transaction journals are
ordinary files on the Windows system temporary volume, so that host volume
receives normal file writes. The transaction backend opens a raw Windows disk
device handle only after verifying that it maps to the newly created
**File Backed Virtual** disk; it does not open the host's physical hardware disk.
The report distinguishes `raw_device_write_attempted` from
`raw_physical_disk_write_attempted`. The designated 3 TB USB test disk is
excluded by serial and bus-type checks.
