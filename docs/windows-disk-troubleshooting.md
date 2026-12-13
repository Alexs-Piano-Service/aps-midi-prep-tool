<a id="windows-image-creation-and-temporary-file-warnings"></a>

# Windows floppy and image troubleshooting

[All user guides](README.md) · [Getting started](getting-started.md)

Start with the symptom you see:

| Symptom | What to do |
| --- | --- |
| Reading or image creation stops progressing | [Check the current operation and try a local IMG](#if-reading-or-image-creation-stalls). |
| Image Floppy fails after APS successfully reads the songs | [Choose a labeled logical recovery image](disk-recovery.md#when-exact-floppy-imaging-fails). |
| Saving reports “The request is not supported” (error 50) | [Preserve the prepared songs and check the save result](#save-files-to-floppy-windows-error-50). |
| APS reads the songs but Windows cannot open the disk | [Save an image, then apply it to a backed-up or spare floppy](#applying-an-image-when-windows-cannot-mount-the-disk). |
| A file save fails or is cancelled | [Keep the recovery package](#recovering-a-failed-windows-file-save). |
| Closing shows “Failed to remove temporary directory … _MEI…” | [Check the operation result before using the disk](#temporary-directory-warning-when-closing). |

## If reading or image creation stalls

Different operations use different progress scales.
In the fast floppy reader, 25% is the start of reading song data after the file
map has been read. A pause there can involve the disk or drive. Image preparation
also runs helper programs, so the percentage alone does not identify the cause.

1. Note the text below the progress bar and the percentage.
2. If the songs are already loaded, try **File → Save As Image…** and save an IMG
   to a folder on the computer. This preserves the prepared songs and helps
   identify whether the problem occurs before writing to the floppy.
3. If reading an original floppy fails, choose **Disk → Read Floppy…**, select
   **Start in recovery mode**, and keep the original disk write-protected.
4. If drive detection stalls, cancel, reconnect the USB drive, and retry.
   Each detection attempt starts fresh; you do not need to restart APS.
5. If the problem continues, use the error dialog's bug-report option, or
   **Help → Report a Bug…**, and include the exact operation, error, and log.

When closing during disk work, APS shows **Stopping Disk Work**. Wait for the
operation to stop, then close APS again. [Timeouts and cancellation](#timeouts-and-cancellation)
explains what APS waits for.

An exact imaging failure such as **The disk media is not recognized** does not
by itself establish that the disk is unformatted. An unreadable sector outside
the allocated songs can cause a full-disk read to fail. The error dialog offers
**Create Logical Recovery**, which saves a separately labeled IMG and a recovery
report. Check that report for unreadable or omitted sectors and metadata
reconstruction. This operation reads the original floppy without changing it.

## Save Files to Floppy: Windows error 50

If **Disk → Save Files to Floppy…** reports **The request is not supported**,
keep the session open and choose **Save Image and Apply to Floppy…** in the
failure dialog. This saves your prepared songs on the computer before offering
to replace a whole floppy. Follow the [image-write steps below](#applying-an-image-when-windows-cannot-mount-the-disk)
and use a backed-up or spare disk.

If APS has already closed, open `prepared.img` from the recovery folder shown
in the error dialog, if that file is present. Then use **Disk → Write Current
Image to Floppy…** with a backed-up or spare disk. Enable **Settings → Floppy
Settings → Verify Floppy Contents After Writing** for that manual write. See
[recovery packages](#recovering-a-failed-windows-file-save) for saves that do not
include `prepared.img`.

This error alone does not mean that the disk is damaged or write-protected.
Include the failure's bug report so the save stage and Windows results can be
checked. Windows can reject the free-space query, the
directory listing, or both, even though APS read the disk as an image. Reading
an image and copying files through Windows use different access paths. This
also means a successful read does not guarantee that a file save will work.

### What the diagnostics mean

When `GetDiskFreeSpaceExW` returns error 50, APS tries the older
[`GetDiskFreeSpaceW` query](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-getdiskfreespacew).
Saving proceeds only if the capacity query and directory listing succeed.
If both queries fail and `directory_status` is `failed` with `winerror: 50`, the
legacy query cannot help: Windows also rejected listing the files. APS
explains this case in the failure dialog and identifies the separate image-write
workflow. It does not automatically switch to a whole-disk write.
Other Windows errors still stop the operation. This compatibility fallback needs
validation with the affected Windows drive and disk.

The FAT root directory has a separate limit from free file-data space. APS reads
that limit and the stored long-filename allocations through an ordinary Windows
directory handle, without raw-volume access or an administrator prompt. The
`root_directory_check` diagnostic records required, free, and reclaimed entries.
It reserves one entry for a volume label, including a blank label; on an unlabeled
disk this can leave one directory entry unused. Existing entries can still be
reused when the directory is full.

Windows can compact a fragmented FAT12/16 root directory, so APS does not reject
a save just because the free entries are separated. If the filesystem metadata
query is unavailable, APS allows same-name replacements and deletions only when
the affected files demonstrably provide enough directory entries. Otherwise it stops before changing file
attributes or deleting originals. This check assumes a valid FAT directory;
it is not a filesystem-repair or hardware-write test. It does not reserve entries:
another writer or Windows restoring a long name cached from an earlier deletion
can change the allocation needed at copy time. Keep recovery backups enabled.

Bug reports include a `floppy_save` diagnostic block with the save stage,
both capacity-query results and Windows error codes, whether a change to the
target was attempted, and the numbers of files successfully removed and copied.
It distinguishes a failure before changes from a failure in the final directory
check, which can occur after files have been written. It contains no disk bytes.
A successful directory check does not replace optional readback verification.

For example, `stage: preflight_listing`, `target_mutation_attempted: false`, and
zero staged/copied/removed files mean APS stopped before changing the floppy.
If the failure occurs at `post_write_listing`, files may already have changed;
keep the recovery package. Neither result identifies the underlying disk or
driver incompatibility from error 50 alone. Include the failure's bug report so
the exact stage and API results can be checked.

## Applying an image when Windows cannot mount the disk

A missing or invalid boot sector, including a blank first sector, can prevent
Windows from mounting a floppy even when APS can read its songs through raw disk
access. Yamaha protection may be involved, but a repaired boot sector alone does
not prove copy protection or establish the physical condition of the disk.

When APS has repaired the source boot sector in its working copy, **Save** and
**Disk → Save Files to Floppy...** offer **Save Image and Apply to Floppy…**.
The same action is available after failed file saves and failed image writes.
It guides you through these steps:

1. Save the current songs, including pending edits and conversions, as a
   persistent IMG on the computer.
2. Select the target floppy and confirm the existing whole-disk overwrite
   warning. Check the drive and image format before confirming. Applying the
   image replaces the entire disk, including its boot sector; use a backed-up or
   spare disk.
3. APS writes the image, reads the floppy back, and verifies the written files.
   This guided action always verifies, regardless of the normal verification
   setting. Check the result before using the disk.

There is no separate blank-format step: image preparation completes before the
write begins. Cancelling image export or failing to save the IMG does not start
a floppy write. Cancelling drive selection or the overwrite confirmation also
leaves the floppy untouched by this action, and the saved IMG remains available.
An earlier failed save or write may already have changed the disk; keep its
recovery package.

If the songs require several images, APS saves them and asks you to open one of
the saved images, then use **Disk → Write Current Image to Floppy…**. Select each
image and target deliberately; the guided action does not choose one for you.
Enable verification for these manual writes. Successful reading does not
establish that the drive and disk can write the selected format; physical writes
still need testing on the affected hardware.

<a id="changes-for-stalled-operations"></a>

## Timeouts and cancellation

- Songs such as `1MOMENT.FIL` can carry the DOS System, Hidden, or Read-only
  attributes. Before replacing or deleting a song in an image, APS clears those
  flags on that entry in its temporary output image. This prevents `mdel` from
  waiting for an invisible protection confirmation. The source image and
  unrelated entries retain their attributes. A timeout here occurs during image
  preparation, before the physical floppy write.
- Drive detection runs in separate helper processes with a Cancel button. If a
  capacity, label, or device query does not finish within ten seconds, APS reports
  it and still offers any completed detection results. Unfinished helpers are
  terminated on timeout or cancellation. Reconnect an unresponsive USB drive and
  retry: each attempt starts fresh, without requiring APS to restart.
- Image tools such as mformat, mcopy, and the Greaseweazle format converter stop
  after two minutes per command and report which tool timed out. They receive
  no console input, so an unseen command-line question cannot hold up the app.
- Ordinary Windows floppy reads use cancellable I/O. A read request that has
  not completed within 30 seconds requests cancellation and stops with recovery
  guidance. A timeout is not treated as a completed read or zero-filled output.
  Opening a drive and Windows driver cancellation can still take additional time.
- Closing APS during disk work requests cancellation and displays **Stopping
  Disk Work**. Wait for the operation to finish, then close APS again. The app
  keeps its working files available until the disk worker has finished.
- Cancelling an external tool on Windows stops its process tree, including
  children of packaged helpers that could otherwise keep temporary files open.

The Windows bundle includes mtools. If an error says a tool is missing, download
and extract a complete APS build using the [download and launch instructions](getting-started.md).
You do not need to install a developer toolchain. APS checks PATH first and then
bundled tool folders, including `bin/mtools` and `aps_midi_prep_tool_app/bin/mtools`.

<a id="failed-to-remove-temporary-directory--_mei"></a>

## Temporary directory warning when closing

If you see **Failed to remove temporary directory … _MEI…**, check the saved
image and the operation's result before using the disk. If the warning persists
after a normal shutdown, restart Windows and send the error text and APS log
with a bug report.

The `_MEI…` directory holds unpacked application files. This message comes from
PyInstaller's single-file launcher when it cannot remove those files during
shutdown. A helper process or another program holding a file open can cause it.
It does not establish why a disk copy stalled or whether that copy completed.
Check the saved image and the operation's result before using it.

APS gives a plain-language explanation when closing during disk work and
waits for that work to stop before allowing exit. The launcher's own warning
runs outside APS's Qt dialogs, after the Python application exits, so these
changes do not replace its wording.

See PyInstaller's documentation on [subprocess lifetime and single-file cleanup](https://pyinstaller.org/en/stable/common-issues-and-pitfalls.html#using-sys-executable-to-spawn-subprocesses-that-outlive-the-application-process-implementing-application-restart)
and its [Windows cleanup issue](https://github.com/pyinstaller/pyinstaller/issues/8701).

## Recovering a failed Windows file save

1. Keep the recovery folder shown in the failure dialog. A failed or cancelled
   save can leave a partial song set; do not treat that floppy as ready to use.
2. If the failure dialog offers **Save Image and Apply to Floppy…**, use it to
   preserve the intended songs, then follow the [image-write steps](#applying-an-image-when-windows-cannot-mount-the-disk).
   Otherwise, while APS is still open, use **File → Save As Image…** to retain
   the prepared songs.
3. If APS has closed, recover the prepared songs from the package as described
   below. Check the recovered files before writing them to another disk.
4. Include the error and recovery location in a bug report if you need help.
   Keep the package until the disk's songs and any reported file-attribute
   changes have been checked.

### Find and use the recovery package

The failure dialog shows the recovery directory. On Windows, the default is
`%LOCALAPPDATA%\APS MIDI Prep Tool\floppy-save-recovery\save-...`.

| Package contents | How to recover them |
| --- | --- |
| `prepared.img` (Image/Floppy Mode only) | Open it in APS to recover the intended song set. |
| Replacement `.bin` files | Copy them to a local folder using the filenames in the `replacements` section of `manifest.json`. These are the intended new files. |
| Original `.bin` files (when floppy backups are enabled) | Copy them to a local folder using their original filenames from `manifest.json` to recover the previous files. |
| `manifest.json` | Maps the numbered `.bin` files to names and checksums and records completed changes and any remaining cleanup. |

Failed, cancelled, and unfinished packages remain available after APS closes
until you delete them manually. APS retains at most the five most recent
successful packages, for up to 30 days. Copy a successful package elsewhere if
you need it longer. A package becomes complete only after the save and any
requested physical readback succeed.

For advanced setups, `APS_FLOPPY_SAVE_RECOVERY_DIR` overrides the location and
uses the same retention policy. Older completed packages are pruned at startup
and during saves; an inaccessible completed package is left for a later cleanup
attempt.

### How file saves protect existing songs

On Windows, **Disk → Save Files to Floppy...** is also available for ordinary
loaded files. It prepares pending edits, conversions, final filenames, and the applicable piano
catalog without constructing a disk image. Unrelated files and folders remain
on the floppy. APS starts monitoring the inserted disk before it reads the
filenames for the overwrite confirmation. Changing disks during that prompt
or the save stops the operation. If two directory entries share a DOS name,
including names that differ only in case, APS stops the file save. Give the
recordings distinct names in a separate image before trying again.

In Image/Floppy Mode, APS prepares an image, checks the floppy's names and sizes
against the opened session, reads its actual allocation unit, and saves a
persistent recovery package on the computer. Original-file backups are enabled
by default under **Settings → Floppy Settings**. Checking original file contents
and verifying copied files are independent options, both off by default.
If another disk was inserted or the files changed, read that target again before
saving. To save an image's songs to another disk, use an empty, formatted disk;
replacing an existing disk image remains a separate, explicitly selected write.

Changed songs are prepared locally before any original song is replaced.
Immediately before removing a file, APS opens it exclusively, checks its
size and compares its contents with the backup or original-content check
when available. It removes that same file through the open handle. If
another program is editing the file, close it and review the floppy before
retrying. With both original-file options off, APS cannot detect same-size
edits made before it opens the file for removal.
Backups and temporary save copies never consume floppy space. Files being
replaced or deleted are removed after preparation, then replacements are copied
directly to their final names; `PIANODIR.FIL` is published last. Final filenames
and sizes are checked. When copied-file verification is enabled, file contents
are also compared. Full-image writes have a separate physical readback option.

For existing files, APS reads the mounted Windows attributes and records them in
the recovery manifest as `windows_attributes`. Before publishing any song, it
temporarily clears Read-only on every file scheduled for replacement or deletion.
If this preparation fails, no songs have been published. Replacements receive
their predecessor's attributes, including Read-only, Hidden, and System.
Unrelated files retain their attributes. This uses the Windows
[file attribute API](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-setfileattributesw).

On failure or cancellation, APS attempts to restore temporarily changed
attributes only when the volume identity and expected file size still match,
and the expected content hash matches when available. It does not roll back published song bytes. If attribute restoration
is unsafe or fails, `attributes_pending` in the manifest records the filenames,
original flags, and expected hashes, and the failure dialog lists those files.
Keep the recovery package until both the song contents and attributes have been
checked on the intended disk.

Space checks count the final file set, including space and directory entries
reclaimed from replaced or deleted files. APS counts free root-directory
slots when Windows permits reading the FAT metadata; this counts volume labels
and long-filename entries as occupied. If raw metadata access is denied, APS
records that the directory capacity could not be checked and continues through
filesystem I/O without requesting administrator access. If either checked
capacity is insufficient, APS stops before changing the floppy. Use **Save As Image** to retain the
prepared disk, then deliberately choose an image write to backed-up or spare media.
APS does not automatically switch write methods after a denied raw write.

A failed or cancelled copy can leave a partial song set or an incomplete final
file on the floppy. APS keeps the local recovery package and identifies the
failed phase and completed changes. It does not automatically restore files
onto possibly removed or substituted media. Original files are recoverable
from the package only when backups were enabled. Do not treat a failed save as
a usable disk.

## Windows raw writes and verification

Raw writes run in a separate helper, including administrator retries. Cancel is
forwarded while the helper is running. A five-minute operation deadline and a
three-second cancellation grace period bound the helper's work; blocked native
calls trigger helper termination. APS waits for Windows to confirm process exit
before allowing another write or releasing the image. A malfunctioning driver can
still delay termination while Windows cancels pending I/O; this OS limitation is
why APS does not simply abandon an active writer. See Microsoft's
[process termination semantics](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-terminateprocess).

Flush error 21 (device not ready) fails the write. Unsupported flushing (error 1)
requires successful physical readback before APS reports success. USB formatting
always reads the target back; a full format compares the complete physical image,
including empty filesystem data, with the prepared image. Capacity fallback probes
use aligned, complete sectors with read deadlines.

Bug reports include the build commit and whether its checkout contained changes,
independent statistics-query and directory results, failure phase, Windows API/error,
staged file/byte counts, and whether mutation was attempted. They include recovery
paths and metadata, not the backed-up disk bytes. These automated checks still
need validation on the affected Windows drive and actual floppy media.

## Maintainer verification

Automated tests cover responsive drive detection, its timeout and cancellation,
tool discovery, command timeout/cancellation, a simulated read stalled at 25%,
and resource retention during shutdown. A real Windows executable and the
affected disks still need validation; these tests cannot determine the physical
condition or format of a disk.
