# Recover songs from floppies and disk images

[All user guides](README.md) · [Getting started](getting-started.md)

## Open a disk and export its songs

1. For an irreplaceable physical floppy, first choose **Disk → Create Image from
   Floppy...** to keep an image copy. If the operating system offers to format
   the disk, cancel that prompt.
2. Choose **Open Image** for an image file, or **Disk → Read Floppy...** to load
   songs from a physical disk. If a drive is missing, connect it, insert a disk,
   and choose **Refresh**. If a selected drive disappears, select a drive again
   before continuing.
3. Review the songs. Choose **Save As** to export them to a new folder, or
   **File → Save As ZIP...** to create an archive.
4. Open the exported songs and check playback before relying on the recovered
   copies.

APS opens common IMG/BIN raw images and HFE images. The song list shows titles,
playback order, album information, and remaining disk space.

If Greaseweazle reports unreadable sectors while opening or recovering an
image, APS warns you even when sector maps are hidden. Keep the original and
choose **Save As Image** with a different filename. APS blocks overwriting the
original in this session. The expected Yamaha copy-protection sector alone
does not trigger this restriction. A verified copy can still contain damaged
music because verification compares it with the data APS could read.

If APS reports that the image was saved but the working copy could not be
refreshed, reopen the saved image and review the edits before continuing.

**Image changes outside APS:** the Linux 0.8.7 AppImage predates the source-change
safeguard. Saving an image that another tool changed while it was open can
silently replace those newer contents, including added files or repairs. Until
you have a rebuilt package verified against this case, reopen the image after
outside changes. To keep pending edits, use **Save As Image** with a new filename
first; do not select the original image as the destination. That copy contains
the session's edits and does not merge newer external changes.

Ordinary **Save** preserves unrelated files in an E-SEQ image, including notes,
MIDI files, and management catalogs present when opened, unless you explicitly
delete them. If two folders each contain a `SONG.FIL` and a `PIANODIR.FIL`,
editing one song updates only its folder's catalog. APS checks the filenames
and file contents against the requested changes before saving the image.
**Save As** and **Save As Image** still prepare a clean E-SEQ delivery set.

[![A Yamaha E-SEQ floppy image with editable song titles](images/aps-midi-prep-tool-yamaha-eseq-floppy-image-editor.png)](images/aps-midi-prep-tool-yamaha-eseq-floppy-image-editor.png)

Recovery tools can retry difficult disks. Greaseweazle hardware also supports
SCP archives, which capture the disk's magnetic signals for preservation.
Recovery cannot guarantee that damaged recordings will play correctly.

## Progress and cancellation

While a disk operation runs, its status identifies the operation, elapsed time,
and last reported stage. If no new progress arrives for ten seconds, the status
also shows how long it has been waiting. **Cancel** requests a stop and keeps
the progress window visible while the current read or helper process stops and
temporary files are cleaned up. The controls become available when cleanup
finishes. A finished disk read does not leave a MIDI-processing lock behind.

On Linux, file-level and recovery reads access disk sectors directly. This
keeps an unreadable or protected boot sector from causing readable neighbouring
FAT sectors to fail through Linux's page cache. The drive may still spend
several seconds rejecting a difficult sector before APS can continue.

Protected Yamaha or Smart PianoSoft media may pause for a personal-use
agreement. **Agree** continues reading and **Cancel** stops the operation.
**Never show this again** is checked by default and remembers only an agreement.

When saving an original Greaseweazle capture, a blank or protected Yamaha boot
sector is preserved. HFE verification compares every decoded sector with the
capture and does not require a valid FAT12 boot sector. This allows a protected
Smart PianoSoft capture to be saved even when its boot sector needed repair in
the separate working image used to display the songs.

## When exact floppy imaging fails

If APS obtains no readable sectors, it cannot determine the disk's format.
A USB drive reporting 737,280 bytes does not prove it can read 720 KB (2DD)
media. Check that the drive explicitly supports 720 KB disks; some USB floppy
drives only support 1.44 MB (2HD) disks. If possible, try a known-good 720 KB
disk or a drive known to read 720 KB disks. This is a possible compatibility
issue, not a confirmed diagnosis. Do not format the original disk.

Readable sectors with an unrecognized format are a different case: APS can
read the media but may not support its filesystem. Recovery reports the number
of sectors actually read separately from failed and unattempted sectors.

An unreadable or protected sector can prevent **Create Image from Floppy...**
from copying every sector even when **Read Floppy...** can read the songs.
The failure dialog offers **Create Logical Recovery**. Cancel leaves the failed
capture unpublished; choosing recovery opens **Save Logical Recovery Image**
with a separate `-logical-recovery.img` filename.

The logical image uses readable filesystem information and song clusters,
reconstructs supported Yamaha metadata where possible, and records omitted,
unreadable, or zero-filled ranges. Keep its adjacent `.recovery-….json` report.
If directory sectors cannot be read, recovery scans the disk for songs before
saving the image. Recovered songs may receive generated filenames when their
original directory entries are lost.
The result is a reconstructed working image. Exact sector preservation and
archival capture are not claimed. Check the report and recovered songs before
relying on the copy; the physical source is only read.

## Repair a Yamaha image or make its files visible

A boot sector is the part of a disk image that describes its layout. Use
**Disk → Repair Yamaha Boot Sector...** when an otherwise supported Yamaha
image needs this repair or its files are hidden in an emulator disk browser.
This utility changes the selected image **in place**. Backups are optional and
off by default for all formats, including HFE.

1. Choose **Image file**, then **Browse...** for an IMG, IMA, BIN, VFD, or HFE
   file. Choose **Entire folder** instead to process a directory, optionally
   including subfolders.
2. Check **Create a backup before repairing** to keep the original as `.bak`
   (or a numbered backup if one already exists). This applies to all formats,
   including HFE. When unchecked, no backup is created. When checked, a failed
   backup stops the repair.
3. Leave **Keep current format** selected, or choose a target such as
   **HFE (Nalbantov) image** or **IMG (Gotek) raw sector image**. Changing format
   keeps both the repaired original and a converted file beside it.
4. Choose **Repair** and review the result for each image. Existing converted
   files are reported as conflicts and left untouched.

### What the repair changes

The utility recognizes protected 720 KB, 800 KB, and 1.44 MB FAT12 layouts.
It repairs the boot sector and clears hidden/system attributes on files and
folders so Nalbantov/HxC Disk Browser can display them. File contents,
read-only/archive attributes, FAT copies, and unused space are preserved.
Directories are not rebuilt. If the first sector was omitted from a raw image,
it adds one. HFE conversion requires Greaseweazle and verifies decoded logical
sector data before saving. Rebuilding HFE can change track formatting, sector
positions, and other information that a raw sector image cannot represent.
Logical verification does not establish preservation of the original tracks.
Enabling backups preserves the original container byte-for-byte,
including when repair also creates a converted sibling image.
Images with valid boot sectors still have hidden/system
flags removed; images that need neither change are left alone unless conversion
is requested. Unrecognized layouts are rejected. Pending song edits are not applied.
If the Yamaha catalog identifies an image whose file directory is also damaged,
the utility directs you to **Recover Damaged Image** and leaves the image untouched.

## Recover songs from a damaged image

Choose **Disk → Recover Damaged Image...** to recover song data into a new
editable image copy. Review the recovered songs, then use **Save As** for a
folder or **Save As Image** for an image copy. The source image is unchanged.
Recovery cannot guarantee that damaged recordings will play correctly.

Normal FAT12 image loading checks its redundant allocation tables. A sole
usable copy can supply the working image when another copy is damaged. If
viable copies disagree on allocation, APS stops with recovery guidance instead
of selecting one arbitrarily. File and directory clusters must fit within the
image's data area during the initial scan.

Electone MDR compatibility allows inferred contiguous allocation only for
root-level `MDR_??.EVT`, `.B00`, `.R00`, and `.BAK` files on supported 720 KB
and 1.44 MB MDR layouts. Listing records and read diagnostics distinguish these
inferred allocations from verified FAT chains. Other files, including MIDI and
E-SEQ songs on the same disk, must have valid chains. Bounds, cross-link, and
conflicting-mirror checks still apply.

Recovery tries each usable allocation table before carving contiguous song
data. A damaged filename can be replaced with a name such as `REC001.MID`
while preserving the order of the song's fragments. If competing chains
produce different plausible versions of the same song, APS reports the
ambiguity. A broken chain is never treated as evidence
that a file was contiguous. E-SEQ carving checks stream boundaries as well as
header lengths, which some Yamaha files undercount or saturate. Source images
remain unchanged.

Even when some filenames are readable, APS checks the allocated clusters for
complete songs hidden by a short file length or a premature directory ending.
It can extend a short entry in the recovery copy and reconnect missing songs
under generated names in the root folder. Review these songs before saving.
Clavinova MDA recovery uses the total size in its shorter header and leaves
the embedded filename intact.

When rebuilding a damaged Yamaha directory, matching catalog metadata alone
cannot identify the intended performance. If allocated song chains share that
metadata but contain different contents, or allocated PIANODIR catalogs disagree,
APS stops with an ambiguity error even when the allocation tables agree. Keep
the original image for manual recovery; APS does not automatically choose one
version or export both alternatives in this case.

**Disk → Recover Damaged Image...** also clears hidden/system attributes in the
recovered image. Both repair tools make files visible automatically, including
when processing images that were repaired previously. This visibility change
leaves the contents of the files unchanged.

## Keep a partial floppy capture

If USB-floppy recovery fails or is cancelled, **Disk → Save Partial Capture...**
keeps the recovered image together with sector coverage and diagnostics, without
reading the disk again. Unread portions are identified in the diagnostics.

For stalled image creation or a Windows `_MEI…` temporary-directory warning,
see [Windows disk troubleshooting](windows-disk-troubleshooting.md).

## Extract a collection of images

For collections of images, **Utilities → Bulk Extraction...** can keep a local
progress record. **Resume extraction job...** retries failed items first and
reuses completed outputs only after checking input and output hashes.
Progress JSON files and their lock files are removed after successful extraction.
Failed or cancelled jobs keep their progress records so you can resume them.

If APS reports that an image changed during extraction, restore the original
image before resuming. APS leaves any files from the interrupted read on
disk and uses a fresh folder for that image. If you edited an extracted
song, APS keeps the edit and gives the new copy a different filename.
It can update its own unchanged catalogs to reference that copy. An edited
catalog stays protected.

An unreadable optional catalog appears in the extraction report. APS
continues with songs it can identify. When a PIANODIR catalog is readable,
its song titles and track numbers also apply to converted MIDI filenames
for ENSPIRE and E3/DKC-850.

## Back up a Mark IV library

**Utilities → Back Up Mark IV Music...** copies a mounted Mark IV music library
or copied data folder into named album folders, verifies the originals, and can
add MIDI copies of legacy E-SEQ songs. See the [Mark IV backup guide](mark-iv-backup.md).

## Optional review invitation

After three successful physical floppy reads, APS offers an optional review
invitation. **Remind me later** waits for three more successful reads;
**Never ask again** permanently dismisses it. **Write a review** opens the
review page in your browser and dismisses future invitations. These choices
are remembered across launches.

[All user guides](README.md) · [Review, save, verify, and resume](preparation-reliability.md)
