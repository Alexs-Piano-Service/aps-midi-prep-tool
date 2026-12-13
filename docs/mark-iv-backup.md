# Back up and prepare a Mark IV music library

[All user guides](README.md) · [Getting started](getting-started.md)

Use **Utilities → Back Up Mark IV Music...** to back up a Disklavier Mark IV
music drive or prepare playback files from an existing APS Mark IV backup.
By default, APS prepares one folder per album for USB playback, with matching
MIDI and MP3 files together. Enable **Archival Mode (keep all files)** to retain
the full archive layout and choose paired MIDI + MP3 or encoded WAV playback
output. APS can use separately stored MIDI and accompaniment,
including Smart PianoSoft songs, as well as recoverable Yamaha-encoded audio.
Pairing runs automatically during playback preparation for both drives and
existing APS backups; no separate pairing step is needed.

USB playback mode includes prepared songs, converts supported legacy E-SEQ
performances to MIDI, and excludes diagnostics and other original assets.
Archival Mode copies and verifies the originals from a drive into named album
folders and optionally converts E-SEQ songs. Preparing an existing backup reads
its verified originals and writes separate playback output, without copying the
entire archive again. Both modes leave the source unchanged.

## Before you start

- For a music drive or a copy of its data partition, select the folder
  containing **`songs/`**, rather than `songs/` itself.
- For an existing APS backup, select its **`MarkIV-Backup-...`** folder
  containing **`manifest.json`**. Keep its album folders and
  **`_metadata/original/`** together so the saved catalog can identify
  separately stored performances and accompaniment.
- Use an offline data volume or a stable copy while scanning and backing up.
  APS does not connect to a running piano database.
- Choose a destination outside the source. For a mounted music drive, use a
  separate destination filesystem with room for the backup and playback files.

Mounted-drive discovery is available on Linux and Windows. APS does not mount
partitions or install filesystem drivers; the operating system must already
be able to read the source. A copied data folder works on either platform.
APS opens source files only for reading. A read-only mount can also enforce
that at the operating-system level.

## Choose and scan the source

1. Open **Utilities → Back Up Mark IV Music...**.
2. Under **Music drive or backup folder**, choose a drive or use **Browse...**
   to select a data folder or existing backup. **Refresh drives** updates the
   list of mounted drives.
3. Choose **Scan music**. Review the album names, collection, file counts, and
   sizes. Select an album to see its track list, file types, sizes, and available
   album information in **Details**. Check **View report...** for scan warnings
   or errors before continuing.

Double-click an album to open a larger view with track metadata, source and
backup paths, and supporting files. Drag the divider above **Details** to
resize it relative to the album list. Selecting an album shows its details;
the operation uses the scanned library.

## Choose USB playback or Archival Mode

**Archival Mode (keep all files)** is off by default. APS remembers this choice.
When **Preparing for** is **ENSPIRE / DKC-900**, Archival Mode is off and disabled;
this target always uses the USB playback layout. The saved archival preference
is retained for other targets.

| Mode | Folder layout and contents |
| --- | --- |
| **USB playback** (Archival Mode off) | One folder per album directly inside a new `MarkIV-Prepared-...` output folder. Matching MIDI + MP3, standalone MIDI, and converted E-SEQ performances share the album folder. There are no collection or format wrapper folders. Diagnostics from `songs/diag`, unprepared originals, and supporting archive assets are excluded. |
| **Archival Mode** | Keeps verified originals and the existing collection/album structure, with separate playback trees such as **Paired MIDI and MP3**, **Encoded WAV**, and **MIDI**. A drive backup retains supporting files and diagnostics too. An existing archive remains intact at its source location. |

USB playback mode selects **Paired MIDI + MP3** and converts supported E-SEQ
songs automatically. The playback-format and conversion controls are disabled
in this mode. In Archival Mode, these controls become available and restore
their archive choices.

Some drives mirror the same factory albums under both Demo and PianoSoft.
USB preparation consolidates these only when the complete verified file sets
and playback metadata match. One playback folder is written, and the manifest
retains both source locations and checksums. Albums with different songs,
accompaniment, or playback settings stay separate. Archival Mode retains both
copies.

## Choose the playback format and start

| Playback format | Result |
| --- | --- |
| **Paired MIDI + MP3 (ENSPIRE USB)** | Piano performance and clean accompaniment with matching filenames in one album folder. |
| **Encoded WAV (music + piano control)** | Music and Yamaha control audio in one stereo WAV. The format tooltip describes the route for the selected **Preparing for** target. |

1. Select an **Output destination** outside the source. For a mounted music
   drive, use a separate destination filesystem.
2. Leave **Archival Mode** off for USB playback, or enable it to retain the
   complete archive layout. In Archival Mode, choose **Playback format**;
   its default follows **Preparing for** whenever the utility opens.
3. In Archival Mode, optionally select **Also convert legacy E-SEQ files to
   MIDI**. This archive choice is off by default and is remembered. All originals
   are retained, including E-SEQ files that have MIDI copies. USB playback mode
   always converts supported E-SEQ songs and leaves their originals at the source.
4. Choose **Prepare playback files** for USB playback or an existing backup.
   In Archival Mode with a drive/data folder, choose **Back up music** instead.
   Progress covers verification and playback
   preparation, plus copying when making a new archive. Check the result and
   **View report...** for unavailable companions or other failures. Use
   **Open output folder** to view the files.

Progress names the current stage, album, and song. **Song X of Y in this stage**
counts across the songs in that stage, including failed or skipped attempts.
Accompaniment searches show a separate recording count for the current song;
that count is not the number of songs exported. Copying and source verification
use file counts, since those stages also include supporting files.

In Archival Mode, drive backups create a new, uniquely named `MarkIV-Backup-...`
folder in the destination. Its album folders contain original-format music
with unchanged file contents, including audio and supporting assets. Portable
filenames and suffixes handle names that would otherwise collide.

USB playback mode creates **`MarkIV-Prepared-...`** for either source type.
Preparing an existing backup also uses this name in Archival Mode. The new
folder contains playback output, E-SEQ-to-MIDI copies when enabled, and a
manifest recording the verified source files. It does not duplicate or modify
the original archive. Every operation creates a separate output folder and
preserves earlier results.

Turn off **Settings → Save Options → Add Random Suffixes to Output Names**
to keep the backup folder's timestamp without a random suffix. If that name
already exists, APS adds `(2)`, `(3)`, and so on, preserving previous backups.

Archival Mode retains protected PianoSoft packages and supporting assets as
originals. USB playback mode omits them. Neither mode unlocks protected packages.
Source files are always unchanged.
The archive is a music backup; it does not restore a piano or create a bootable
drive clone.

## Check the result or verify it later

APS checks archived originals with SHA-256 checksums, fingerprints of their file
contents. USB preparation records the verified sources without copying a second
archive. When preparing an existing backup, it verifies the source files
against the archive's recorded checksums. Generated playback files and Yamaha
catalogs receive their own checksums.
`manifest.json` records original and destination paths, recovered metadata,
checksums, pairing evidence, timing validation, generated files, and any errors.
`README.txt` summarizes the files actually included, with separate song and
playback-file counts. Incomplete results list each reported problem by album
and song where available; cancelled results explain that preparation stopped.
These owner-facing notes omit local source locations. A successful file check
does not mean every song could be prepared; the README keeps that distinction
visible even when all included files verify correctly.

To check an existing backup:

1. Open **Utilities → Back Up Mark IV Music...** and choose **Verify backup...**.
2. Select the `MarkIV-Backup-...` or `MarkIV-Prepared-...` folder containing
   `manifest.json`.
3. Review the result and **View report...** for missing, changed, or incomplete
   files.

Verification checks retained originals, converted MIDI files, both files of
each generated MIDI/MP3 pair, encoded WAVs, and generated `PDISK.MNG` and
`PSONG.MNG` files against the manifest. It checks recorded completion status,
file sizes and checksums. Verification and reopening both check for duplicate
file identities, conflicting destinations and incorrect totals. Each completed
performance must have all its recorded outputs, including both matching files
for a MIDI/MP3 pair. For older backups where an E-SEQ copy was intentionally removed,
verification checks its recorded MIDI replacement. A prepared export can be
verified without
the original archive: verification checks its output files, while the manifest
retains the checksums and locations of the source files verified during preparation.
Checksums confirm file integrity; audition converted songs to assess their
playback on your player.

## If an operation stops or a drive does not respond

Drive discovery has a ten-second limit. Cancel or close the utility if a drive
does not respond; **Refresh drives** starts a fresh discovery attempt.
Cancelling an active backup waits for orderly file cleanup and retains its
partial result.

If copying, playback preparation, conversion, or catalog generation fails, APS
reports an incomplete result and keeps files that finished successfully. **Cancel** also
keeps completed files. Review **View report...** and the manifest for failures or
unfinished work; an `.incomplete` marker identifies an unfinished result.
Verification continues to report that incomplete status. Starting another
operation creates a new folder.

When you prepare music from an incomplete archive, the new README reports the
source archive's status separately. An album that the original scan could not
read still counts as missing, even if every available song prepares successfully.
USB preparation excludes scan errors known to affect only diagnostics. To
recover missing music, restore access to the original drive and scan it again.

An unreadable MIDI song or unsupported key-signature metadata is reported with
its source path and skipped, while other songs continue. The result remains
incomplete so the skipped songs are visible in **View report...** and the
manifest. APS does not guess a replacement key or modify the source MIDI.
Missing or unreadable source files and catalogs are also reported individually
without preventing other songs from being prepared.

Keep `manifest.json` and `manifest.journal.jsonl` together if a journal remains
after interruption. **Verify backup...** uses both to check the saved progress;
it still reports an unfinished result as incomplete.

## How files and metadata are handled

### Album names and original metadata

Album and song names come from available Mark IV catalog information, folder
indexes, and song metadata. When names cannot be recovered, APS uses the
original folder or filename. Warnings identify missing or unreadable metadata.
In Archival Mode, folder catalogs, including `PIANODIR.FIL`, `PDISK.MNG`, and
`PSONG.MNG`, remain unchanged in the archived album folders. Database evidence
and catalog schemas are retained under `_metadata/original/`. USB playback
mode uses this information to prepare songs and any supported playback catalogs,
without copying original catalog files or the `_metadata/` archive tree.

Valid `PIANODIR.FIL` files supply E-SEQ album titles, song titles, and playback
order. APS reads song titles and order from both current and older
`PSONG.MNG` catalogs. Available Mark IV database labels take precedence over
folder metadata. Existing archives keep the metadata recorded in their
manifests. To recover missing titles from the source catalogs, scan the
original library again.

APS reads the saved catalog directly. Catalog decoding supports the inspected
Mark IV PostgreSQL 7.3 format. Other catalog layouts use available folder indexes
and filenames.

### MIDI conversion

USB playback mode converts supported E-SEQ performances automatically and puts
their verified `.mid` files in the same album folders as the other prepared
songs. It does not copy the E-SEQ originals to the USB output.

In Archival Mode, conversion is optional. A drive backup converts its newly
copied, verified E-SEQ files; preparation from an existing backup reads its
verified files in place. Each successful conversion creates a verified `.mid`
file in the new output folder, while all originals are retained. The source
drive or archive stays unchanged in both modes.

In Archival Mode, when **Preparing for** selects a compatible Yamaha MIDI
target—DSR1, Mark II XG, Mark III, or Mark IV / PRO—the converted
files go into **Yamaha MIDI**, with collection and album subfolders. A numbered
folder variant is used if necessary. Each playback folder receives `PDISK.MNG`
for its album title and `PSONG.MNG` for song titles and order. Titles recovered
from `PIANODIR.FIL` are carried into these MIDI catalogs. Available compatible
MNG templates retain their other record fields; the archived catalogs remain
unchanged. When preparing an existing backup, APS matches these records using
the original drive filenames, even if the backup renamed the archived files.

ENSPIRE / DKC-900 and E3 / DKC-850 playback output uses descriptive filenames
and omits `PDISK.MNG` and `PSONG.MNG`, even when those catalogs exist in the
source. Their metadata still supplies album and song names. Converted MIDI
stays directly in the prepared USB album folder alongside its other songs.

Cataloged MIDI files use unique DOS 8.3 names, such as `SONG.mid` and
`SONG~2.mid`, and the song catalog names the actual output files. This playback
tree in Archival Mode contains the converted songs; existing MIDI originals
remain in the archive. For other archival preparation profiles, converted MIDI
files use the archive’s album organization, and filename collisions receive numbered suffixes. When
preparing an existing backup, these copies are written under the new
`MarkIV-Prepared-...` folder.

Eligible E-SEQ tracks show a conversion note in the album details when
conversion is enabled. The note follows the output mode; ordinary MIDI,
audio, and protected packages do not receive an E-SEQ conversion note.

### Free-space checks

In Archival Mode, before copying, APS checks free space for originals, the
manifest, and optional MIDI copies. Its conservative conversion allowance is
eight times the eligible E-SEQ byte count plus at least 64 KiB per song for
metadata and allocation. APS rechecks space before converting each song and
before writing its actual MIDI output. If another program fills
the destination meanwhile, failed conversions retain their verified originals.

Playback preparation also reserves space for output and temporary PCM audio.
USB playback mode and preparation from an existing backup do not reserve space
for a second archive copy.
MP3 files can expand considerably while decoding. Audio staging and
publication recovery copies stay on the destination drive. PCM staging files
are removed when each song finishes or stops; recovery copies are retained
when rollback needs them.

### How piano and accompaniment are matched

A Mark IV library can store an ordinary stereo CD recording separately from its
piano performance. The WAV does not need an encoded control channel for those
songs to be prepared. APS uses the original catalog identities retained in the
backup to find these associations, even when the files are in different album
folders.

Existing same-name MIDI/audio companions and explicit catalog companions retain
their shared timeline. Smart PianoSoft associations use recorded MIDI/audio
paths or an exact catalog CD identity and the CD track reference inside the
MIDI. Album names, song titles, and displayed track order are not used to guess
a match. Both embedded audio fingerprints must pass before APS applies the
alignment to the performance.

A saved synchronization link can identify a different CD pressing from the
piano album's original CD identity. APS follows that link's recorded CD identity
and audio filename, then validates both fingerprints against the selected audio.
When that edition is unavailable or the saved associations disagree, a complete
CD track layout can identify alternate pressings to check. Every track boundary
must agree within one second, and exactly one candidate recording must pass both
fingerprints. The manifest records the candidates and validation results.

If the catalog association is missing, APS detects Smart PianoSoft fingerprints
inside the MIDI and checks the recovered library's WAV/MP3 recordings
automatically. Exactly one recording must match both fingerprints before APS
pairs it and aligns the performance. This search can take longer for a large
library; progress and cancellation remain available in the same backup window.
The manifest records the selected recording, candidates, and fingerprint results.
An unresolved or ambiguous Smart PianoSoft song appears in the existing report
and is kept out of the piano-only playback output. Ordinary MIDI without these
fingerprints still needs its original filename or catalog association to be
paired with audio.

Saved synchronization records, including `sps_offset`, are retained in the
report as evidence. APS verifies the timing again against the audio instead of
assuming those stored values have a universal meaning. Missing performances,
missing accompaniment, conflicting associations, and failed fingerprint checks
are reported. APS does not create a substitute performance for those songs.

### Encoded audio and skipped files

APS also examines WAV/MP3 files for Yamaha's phase-encoded piano control signal.
It checks both channels, validates the recovered MIDI stream, and separates the
music from the control channel. Swapped channels are detected automatically.
Short idle fragments at track boundaries are accepted only when their samples
match the idle waveform. Isolated PCM glitches are accepted only when independent
measurements confirm the same control symbols; APS does not guess replacement
MIDI bytes. These checks are recorded with the decoding results.
Recovered music is mono because one channel of the original was used for
control data. Ordinary paired recordings retain stereo accompaniment when
exported as MIDI + MP3; new encoded WAVs mix the music to mono to leave a channel
for piano control.

An audio file with neither a valid control stream nor an available associated
MIDI performance is skipped. Its original remains at the source and is retained
in a new backup when Archival Mode is enabled. A skipped
ordinary WAV is therefore not evidence that its corresponding piano recording
was lost; check the pairing report for a separately stored or missing MIDI.

An unreadable, ambiguous, or damaged control stream is reported. Lossy MP3
encoding can destroy control symbols even when the music sounds normal, so not
every encoded MP3 can be recovered. Encoded audio must be 44.1 kHz, 16-bit stereo
PCM WAV, or MP3 that decodes to that format. Ordinary paired accompaniment can
be 44.1 kHz, 16-bit mono or stereo PCM WAV, or suitable MP3. LAME is required to
read MP3 or create MIDI/MP3 output. APS checks for it before starting an operation
that needs it; install or restore LAME if that check fails.

Paired export preserves every complete audio frame declared by the WAV header.
An incomplete final frame does not cause a false truncation error; bytes outside
the declared audio are not added to the music. If complete frames are missing,
preparation fails and reports the truncated file. The original WAV is unchanged.

When a standalone encoded WAV supplies the piano performance and encoded WAV
output is selected, APS validates and copies its original bytes. MIDI/MP3 output
uses the recovered performance and clean music on their existing shared timeline.
No Smart PianoSoft fingerprint matching is needed for that standalone control
stream. When a separate MIDI performance is associated with the audio, that
MIDI supplies the performance and APS removes embedded control audio from the
playback copy. The MIDI must play at least one note and release every played
note. If it contains only controller messages or ends with active notes, APS
reports the song as incomplete and preserves the original audio. Extra MIDI
chunks between tracks are skipped during playback inspection and retained in
archival and standalone MIDI copies.

### Where playback files go

USB playback mode places each album directly inside `MarkIV-Prepared-...`.
Matching MIDI/MP3 pairs, standalone MIDI performances, and converted E-SEQ songs
share that album folder. No **Paired MIDI and MP3**, **MIDI**, **Yamaha MIDI**,
or collection wrapper folders are created. Duplicate album names receive unique
suffixes, so albums from different collections are kept separate. Diagnostics
under `songs/diag` are excluded from this playback output.

Archival Mode keeps the collection and album organization under **Paired MIDI
and MP3** or **Encoded WAV**. A numbered folder variant is used when necessary.
Each MIDI/MP3 pair has matching filenames, such as `01 - Song.mid` and
`01 - Song.mp3`. Duplicate names receive the same suffix on both files.

In Archival Mode, standalone MIDI performances are copied byte for byte into a
separate **MIDI** tree with the same album organization, for either playback
format. USB playback mode puts these copies alongside the album's other prepared
songs. These copies are checksum-verified and included in the prepared-song
count. Catalog wrappers and MIDI files containing no played notes are omitted.

If an archived pair is missing its MIDI or audio file, APS reports the
incomplete pair. It skips standalone export of the remaining file, including
any different performance embedded in the audio. Both outputs must pass
verification before the pair appears in a Yamaha playback catalog.

Older Yamaha MIDI profiles use DOS 8.3 names and album/song catalogs beside
paired output and standalone MIDI. ENSPIRE / DKC-900 and E3 / DKC-850 use
descriptive names without MNG catalogs. Keep each MIDI/MP3 pair together when
copying its album folder to a USB stick. Keep the source backup separately.

The manifest records pairing evidence, alignment checks, decoder measurements
where applicable, and checksums for the generated files. The result counts
prepared songs and skipped audio files. A preparation failure marks the result
incomplete while retaining completed output. Cancellation removes incomplete
public pairs and retains any recovery copies identified in the report.

Paired export omits live MIDI clock, transport, and active-sensing messages,
and records their count. Musical events retain their timing or receive the
validated Smart PianoSoft alignment. Unsupported system messages produce an
error before a pair is saved. File validation does not establish physical piano
compatibility or acoustic timing; check playback on the intended instrument.

### Saved progress after interruption

During a backup or playback preparation, durable per-file updates are stored in
`manifest.journal.jsonl`, with periodic compact snapshots. This avoids rewriting
the entire library manifest for every song. An orderly finish consolidates the
manifest and removes the journal. After interruption, **Verify backup...**
replays saved progress. A partial trailing journal record from an interrupted
write is ignored.

## Preset these choices for a deployment

Source, destination, last backup folder, Archival Mode, and the archive conversion
choice can be preset for deployments using the [startup configuration](startup-configuration.md).
Set `markiv_backup_archival_mode` to `true` for Archival Mode or `false` for USB
playback (the default). ENSPIRE / DKC-900 always uses USB playback mode. The
archival playback-format default follows the current **Preparing for** profile
each time the dialog opens; a manual format choice applies to that dialog session.
