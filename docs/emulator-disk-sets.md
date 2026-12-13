# Build a floppy-emulator disk set

[All user guides](README.md) · [Getting started](getting-started.md)

Use **Utilities → Build Emulator Disk Set...** to turn MIDI or Yamaha E-SEQ
songs into numbered IMG or HFE disk images. The source songs are left unchanged.

Before starting, choose your piano and emulator in
[Preparing for...](preparation-profiles.md). That sets the song format, disk
capacity, and image-format defaults. The builder reads songs from a folder on
disk, so save any pending edits in the main song list first.

## Create a set

1. Open **Utilities → Build Emulator Disk Set...** and choose the folder
   containing your songs.
2. Choose **One album per folder** to keep albums separate, or **Fill disks
   automatically** to combine songs across folders.
3. Choose an output folder and check the song format (MIDI or Yamaha E-SEQ),
   image format (IMG or HFE), and disk capacity. An active preparation profile
   locks the required song format; image format and capacity remain editable.
4. Optionally enable **Include Song Lists** to create a text list for the whole
   set. Expand **Naming and capacity options** to change the filename prefix,
   starting disk number, or free-space reserve. For E-SEQ output, you can also
   set a shared album title.
5. Choose **Build Disk Set** to prepare a preview. Review the proposed disks,
   songs, title sources, and musical changes. Exclude albums, change album order,
   or correct album/song titles as needed.
6. Choose **Update Preview** after edits, then **Build Reviewed Output** to
   write the reviewed set. The app asks before replacing existing output files.
7. Copy the resulting images to your emulator USB stick, keeping its existing
   setup files. Follow the emulator manufacturer's instructions and test the
   images on your player.

New installations start at `DSKA0000.hfe` unless a preparation profile supplies
different defaults. The app remembers your numbering and format choices; check
the filename example in the dialog before building. To append to an existing
set, choose its next unused disk number under **Naming and capacity options**.

## Preview and verify the output

Preview uses the actual conversion and packing results, including catalog space
and the free-space reserve. Editing the collection rebuilds the proposal; the
build button stays disabled until the updated proposal is shown. Every final
IMG/HFE is reopened and its song and catalog contents are checked against the
prepared output. This verifies delivered contents, not physical piano playback.

## Rebuild an existing set

APS records the files belonging to each build in a small hidden manifest beside
the images. Keep this file in the working output folder. Rebuilding with the
same prefix and starting number identifies obsolete disks, an old song list,
or images in the previous format. The replacement prompt explicitly lists files
to remove. Declining leaves the previous set intact; a failed build attempts to
restore replacements and removals together.

Only unchanged files recorded as belonging to that set can be retired. Edited
obsolete files and overlapping recorded sets stop the rebuild. Files created before
ownership records were introduced, or files whose manifest was removed, are
left in place; review these older output folders before copying a set to USB.
Changing the prefix or starting number creates a separate set.

## Choose image format and capacity

Use the image format and capacity supported by both your player and emulator.
The preparation profile supplies defaults; see
[emulator presets](preparation-profiles.md#emulator-presets-and-usb-sticks) for
Nalbantov and FlashFloppy configuration notes.

HFE exports also set the interface density to match the selected disk capacity.
For example, 720 KB images use double density and 1.44 MB images use high
density, following the [HxC HFE specification](https://hxc2001.com/floppy_drive_emulator/HFE-file-format.html).
This corrects earlier exports that marked every IBM-format HFE as high density;
the correction preserves the track data and bitrate. Re-export an older image
with the correct capacity to apply the updated header.
For 2.88 MB disks, use IMG: the Greaseweazle HFE writer rejects tracks of that
size, even though the HFE specification defines an extended-density mode.

## Choose how folders become disks

Song discovery checks the contents of `.mid`, `.midi`, `.fil`, `.esq`, `.mda`, and
extensionless files. It ignores backup/temp suffixes such as `.bak`, `.orig`,
`.tmp`, and `~`, other unrecognized extensions, dot-prefixed files, and hidden
dot-prefixed subfolders. This keeps editor backups from becoming duplicate songs
while retaining extensionless Yamaha performances. Rename an intended song to
its normal extension if it was stored under a backup or recovery suffix.

APS marks newly created backup folders with an empty `.aps-backup` file.
Both layouts skip those folders during recursive scans. Select **Include APS
backup folders** for a single build to include the originals, or choose a backup
folder directly as the source. Older unmarked folders and user-created albums
named `backup` remain visible.

Both layouts follow the track order in a valid `PIANODIR.FIL` before splitting
an album across disks. Unlisted songs follow in natural filename order.
**Shuffle** overrides this order.

**One album per folder** starts a new disk for every folder containing songs.
An album that exceeds one disk's capacity continues on extra disks; different
folders never share a disk. Empty folders are skipped.

This layout always includes nested folders. Each folder's own songs form an
album, including songs directly in the selected folder. Folders use
natural number order, so `Album 2` comes before `Album 10`. Shuffle randomizes
songs within each album.

For example, with a Nalbantov or FlashFloppy HFE preset:

```text
Music/
  Album 1/    → DSKA0000.hfe
  Album 2/    → DSKA0001.hfe
```

If Album 1 needs two disks, Album 2 starts on `DSKA0002.hfe` instead. Output
numbers follow the build order; they are not copied from source folder names.

**Fill disks automatically** combines the selected songs and fills each disk
before starting the next. Turn **Include nested folders** off to use only songs
directly in the selected folder. The app remembers this setting when you switch
layouts, along with your saved layout choice.

## Include a song list

**Include Song Lists** creates one combined text file in the output folder.
It lists every image, album, and track in playback order, using song titles
where available and filenames for untitled tracks.

The list covers the whole build, including nested albums and albums split across
disks. When several folders share an image, it identifies each track's source
album. Warnings about preserved damaged MIDI files appear in the list as well
as the completion dialog.

## Keep album and song titles

Leave existing `PDISK.MNG`, `PSONG.MNG`, `PIANODIR.FIL`, and `INDEX.csv` files
with the songs they describe. The builder reads catalogs separately in each folder.

For **E-SEQ output**, the builder creates `PIANODIR.FIL` automatically. In
**One album per folder**, the album title comes from that folder's `PDISK.MNG`,
or from the folder name if no title is available. A shared album title entered
under **Naming and capacity options** overrides those album titles.

Song titles use the first available matching source:

1. The folder's `INDEX.csv`, then the collection's `INDEX.csv`.
2. The folder's `PSONG.MNG` or `PIANODIR.FIL` song catalog.
3. The title embedded in the song file.
4. The filename, if no title is available.

When names repeat, specify the output folder and filename in `INDEX.csv`.
Qualified paths and exact catalog filenames take precedence. The builder
uses fallback names only when they identify a single match.

Catalog matching supports original filenames, numbered long filenames from
extraction, older numeric extraction names such as `01 - 01.mid`, and identical
renamed copies in the same folder. Catalogs saved with either Windows (CRLF) or
Unix (LF) line endings are supported. Missing or invalid metadata falls back to
other available titles.

For **MIDI output**, images include valid `PSONG.MNG` and `PDISK.MNG` catalogs
when available in the source folders. When **Preparing for** selects a compatible
Yamaha Disklavier, missing MIDI catalogs are created too, and `PIANODIR.FIL`
provides album/song titles and order for E-SEQ conversions. This does not depend
on **Include Song Lists**. ENSPIRE / DKC-900 and E3 / DKC-850 omit MNG catalogs
from prepared output. For targets that use catalogs, the records follow
each image's actual filenames and playback order,
including shuffled songs and albums split across disks. When automatic filling
combines albums, their song catalogs are combined and the compilation's disk
title uses its image number. The song list retains the source album titles.

## Understand damaged-file warnings

Some recovered MIDI files contain filler where disk sectors could not be read.
Other files have embedded titles that cannot be safely updated. For MIDI output,
the builder can preserve the original file bytes and, when a `PSONG.MNG` catalog
is available, store the title there.

Review the completion dialog and combined song list for the affected images and
files. Preserving these files does not repair missing music, and playback may
fail. Converting to E-SEQ still requires readable MIDI data.

Related: [preparation profiles](preparation-profiles.md) and
[reviewing, saving, and verification](preparation-reliability.md).
