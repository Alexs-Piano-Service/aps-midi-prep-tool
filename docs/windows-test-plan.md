# Windows IMG/HFE release acceptance

Test the exact packaged EXE on clean Windows 10 and Windows 11 machines or VMs.
No Python, Git, mtools, MSYS2, or other development tools should be installed.
The automated source tests in `tests/windows` do not establish that the release
EXE includes all of its dependencies. This manual pass remains a release gate.

## Get the test kit

Download `windows-test-kit` from the successful GitHub Actions **CI** run for
the commit being tested. Extract the ZIP. Download and extract/install the
Windows application release separately. Keep its entire distribution together.
For a one-folder release, selecting just the EXE without `_internal` is invalid.
Test the installed build and the single-file build separately if both ship.

From Windows PowerShell in the extracted kit:

```powershell
.\Start-ManualTest.ps1 -AppExe 'C:\APS\APS MIDI Prep Tool.exe' -RequireCleanMachine -Launch
```

If the downloaded script is blocked, review it and use `Unblock-File` on that
script. If local policy disables scripts, invoke just this reviewed script with
`powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Start-ManualTest.ps1`
followed by the same arguments. No machine-wide execution-policy change is needed. The script checks
fixture SHA-256 hashes, copies the fixtures into a new results folder, records
the EXE hash and signature status, and launches it with a Windows-only PATH.
It restores the shell's PATH after the app exits. Run every test against the
copies under `results-...\work`, and save outputs in the results folder.

`-RequireCleanMachine` rejects external image tools found on PATH. Python and
Git paths are recorded for review (a Windows Python Store alias is not itself
a Python installation). Also confirm manually that MSYS2, Python, Git, and
development environments are absent; PATH inspection alone cannot
prove a clean installation. Omitting the switch allows a development-machine
smoke check, which must be recorded as such. Without `-Launch`, only fixture
and environment preflight runs. Neither mode marks any manual case as passed.

Record Windows edition/build, app version, release URL/tag, package type,
tester, date, and hardware in `results.csv` notes. `environment.json` captures
the executable's path, hash, signature status, and available commands.

## Cases

| # | Action | Required result |
| --- | --- | --- |
| 1 | Launch the packaged EXE; inspect File, Disk, and Utilities menus. | Normal window, no missing DLL/tool prompt or unexpected console. Image commands available. |
| 2 | Load `work\songs` (three distinct titles), select a 720 KB Disklavier destination, save `test720.img`, and reopen it. | Exactly three songs with correct titles/order; IMG is 737,280 bytes; free space and catalog are reasonable. |
| 3 | Rename a song, edit a title, delete a second song, and add another if supported. Use ordinary Save, exit APS completely, restart the same EXE, and reopen. | Changes persist; no duplicates, catalog damage, or missing unrelated songs. |
| 4 | Open `work\images\mixed720.img`, change only SONG1.FIL's title, and use ordinary Save. Exit and reopen. | SONG1/SONG2 and PIANODIR.FIL remain valid. NOTES.TXT, EXTRA.DAT, PSONG.MNG, and PDISK.MNG remain byte-for-byte intact. Compare extracted sidecars with `work\mixed-source` using `Get-FileHash`. The MNG fixtures are deliberately opaque preservation data, not valid catalogs. |
| 5 | From the mixed image use clean E-SEQ Save As Image/export to `clean720.img`, then reopen it. | Only intended E-SEQ songs and PIANODIR.FIL remain. The original mixed image retains its unrelated files. |
| 6 | Load the three MIDI songs, select Nalbantov/HFE output, and build `DSKA0000.HFE` in the results folder. | Nonzero HFE created with no dependency prompt. Do not overwrite the supplied fixture. |
| 7 | Open the generated HFE and the supplied `work\images\DSKA0000.HFE`. | Generated image has the three source songs; supplied image has two E-SEQ songs and sidecars. Correct titles, playback order, and 720 KB/DD capacity. |
| 8 | Edit a title in the generated HFE; delete or replace a song if supported. Save as `DSKA0001.HFE`, exit, restart, and reopen. | Edits persist; all intended songs remain readable. |
| 9 | Export `test720.img` as `from-img.HFE` and reopen. | Same intended songs, bytes, titles, and order. |
| 10 | Export the generated HFE as `from-hfe.img` and reopen. | Same intended songs, bytes, titles, order, and 720 KB capacity. |
| 11 | In MIDI mode, create IMG and HFE with `work\capacity\NEARFULL.MID`, then try `TOOBIG.MID`. Set the emulator builder's safety margin to zero for this boundary check. Also try adding beyond capacity to a single existing disk. | Near-full succeeds. A single oversized song fails clearly and preserves existing output. Multi-image builders may legitimately split a set: verify every image instead of expecting failure. E-SEQ conversion can remove padding, so use MIDI mode for these fixtures. |
| 12 | Build from `work\filename-cases`. Try output set names CON, AUX, NUL, COM1, LPT1, CON.mid, and AUX.mid. | Exactly the long-name MIDI, Test Song.mid, and valid NOEXTENSION are selected; backups, temps, and dot files are excluded. Output folder names are usable. Windows normally aliases Test Song.mid/test song.mid and cannot create ordinary CON.mid/AUX.mid input files: test these as requested output names, not separate host files. |
| 13 | Open `work\images\damaged-boot.img` and `truncated.img`; use available recovery/reconstruction, extracting to a new Recovered folder. Reopen reconstructed output if offered. | No hang. Boot-damaged fixture has intact songs/catalog/FAT and should recover; severely truncated data may fail with useful diagnostics. No silent claim that unread data is valid; damaged sources remain unchanged. |
| 14 | Start a sufficiently large IMG/HFE build, cancel during work, and repeat during recovery where supported. | Prompt return, unchanged sources/existing outputs, no persistent mformat/mcopy/gw descendants. Incomplete output is removed or clearly identified. |
| 15 | Close APS during disk activity using disposable images. Repeat a normal close after completion. | Safe wait/cancel/explanation; helper processes terminate; no recurring `_MEI...` cleanup warning. A Task Manager force-kill is a separate crash test and cannot require normal cleanup guarantees. |
| 16 | Make a disposable output unavailable or hold it open in another application; save, then release the lock and retry. | Failure is reported, existing source/output remains intact, and retry works. |
| 17 | If hardware is available, read a known-good 720 KB floppy and reopen IMG/HFE copies. Cancel a marginal-disk recovery and retain partial capture/diagnostics. | Usable good capture; bounded stalls/cancellation; unread sectors reported. Mark N/A with hardware reason when unavailable. Never write to original disks. |
| 18 | After restarting, repeat create/open/edit IMG, create/open HFE, both conversions, damaged-image recovery, and cancellation. Run `where.exe mformat` (also mcopy, mdir, mdel, mren) outside APS. | All workflows still work; tools are still absent from the machine PATH. |
| 19 | Select a test song and export MP3 using the built-in piano renderer. Play the exported MP3 in a separate audio player. | Nonempty playable audio with the expected notes; no LAME or development-tool installation required. If the package advertises bundled SoundFonts, repeat with that renderer. |
| 20 | As a standard user, use a disposable labeled FAT12 floppy with a full root directory and free data clusters. Replace an 8.3 file with a long filename needing three entries; then test a same-name replacement. Repeat with three separated free entries and with a long-name original being replaced. Run with original-file backups both enabled and disabled. | Insufficient directory capacity stops before attributes or files change; same-name replacement succeeds without elevation. Separated free entries and reclaimed LFN entries remain usable. Diagnostics report `method: windows_filesystem_metadata`; retain results from native Windows and the physical drive. Mark N/A with hardware reason if unavailable. |
| 21 | On a disposable FAT12/16 volume, replace a long-named file with its existing DOS short alias. Repeat after deleting/recreating the fixture to populate Windows' filename-tunneling cache, and with optional backups and content checks disabled. The native regression below automates this case in a temporary directory. | Save rejects the alias before any file or attribute change, even when the long-name owner is scheduled for deletion. Originals remain intact. Replacement using the same visible filename remains supported. |

## Font and spacing checks

Compare the main window with the Linux reference at the same font-size setting.
At a 12-point desktop body font, action headings remain 18 points, the mode
banner remains 14 points, and the options panels retain their original padding
and 40-unit minimum rows. Headings use the desktop UI font family. With a
smaller Windows body font, headings and spacing should shrink proportionally.

On Windows, check 100%, 150%, and 200% display scaling with both an empty list
and the test songs loaded. Try Large, Regular, Small, and Compact under
Settings → Font Size, then return to Regular. Repeat in System, Light, and Dark
appearance. Button labels, checkboxes, menus, table rows, and the mode banner
must remain readable without clipping or overlapping. Returning to Regular
must restore the original proportions without making the window's text
progressively larger or smaller. Record screenshots and the display scale,
desktop font, and app font-size setting in the release evidence.

`tests/test_ui_font_scaling.py` checks font proportions, text fit, and layout
round trips. Running Windows Python under Wine is a useful additional check,
but does not replace this native Windows display-scaling pass.

## Release decision

Complete every row in `results.csv` with PASS, FAIL, or an explained N/A. Leave
unexecuted cases as NOT RUN. Retain the environment record, outputs, screenshots
of failures, and recovery diagnostics with the release evidence. Passing CI or
preflight alone does not satisfy clean-machine acceptance.

Block release for missing bundled tools/DLLs; dependency installation required
on the test PC; unreadable generated IMG/HFE; ordinary Save losing sidecars;
persistent helper processes; failed saves corrupting originals; false success
on overflow; round-trip song loss; or recurring temporary-file cleanup errors.

## Developer automation

On a Windows development machine, install `requirements-test.txt`, native mtools,
the Greaseweazle CLI, and MSYS2's `mingw-w64-ucrt-x86_64-lame` package. Stage
the encoder from your MSYS2 installation, then run from the repository root:

```powershell
./scripts/stage_windows_lame.ps1 -SourceDirectory C:/msys64/ucrt64/bin -Destination "$env:TEMP/aps-lame"
$env:APS_WINDOWS_LAME_DIR = "$env:TEMP/aps-lame"
python -m pytest -q tests/windows --windows-require-tools --junitxml=test-results/windows.xml
python -m pytest -q --ignore=tests/windows
python -m scripts.build_windows_test_kit --output dist/windows-test-kit
```

The native filename-tunneling regression needs a writable folder on a disposable
FAT12/16 volume. It creates an isolated temporary directory and uses actual FAT
aliases, attributes, and tunneling behavior. Local image preparation and media
monitoring are supplied by test fixtures. Run it with:

```powershell
$env:APS_WINDOWS_FAT_TEST_ROOT = "A:\"
python -m pytest -q tests/windows/test_alias_tunneling.py
```

Without `APS_WINDOWS_FAT_TEST_ROOT`, this hardware-dependent test is skipped.

Optionally set `APS_WINDOWS_MTOOLS_DIR` to the directory holding all five EXEs
and their DLLs, and `APS_WINDOWS_GW_DIR` to an extracted standalone Greaseweazle
release folder containing `gw.exe` and its runtime. mtools is copied into a
temporary bundle layout and removed from PATH during tests. With GW_DIR set,
the complete Greaseweazle folder is copied too. Otherwise HFE integration uses
the absolute path of an installed CLI. CI downloads the official standalone
Greaseweazle 1.23 Windows archive, checks its pinned SHA-256, and uses GW_DIR.
CI and release builds install LAME through MSYS2 and stage its EXE, runtime DLLs,
and documentation with the same script. The audio test copies that bundle to a
path containing spaces and an accented character, removes MSYS2 from PATH, and
uses the application's export function to encode a real WAV file as MP3. The
release packages the tested directory at `bin` inside the frozen application.
These tests exercise source code, not a frozen APS executable.

The signed packaging workflow additionally runs `scripts/test_windows_package.ps1`
against the final signed EXE. It exercises the UI, IMG creation/reopening, an
HFE round trip, and built-in piano MP3 rendering with a restricted PATH and a
process deadline. Its report includes the executable hash. Retain actual
clean-machine evidence for each distributed package as described in
[release process](release-process.md); this hosted-runner check does not replace it.

On Windows the strict option makes missing image tools or staged LAME fail. Without it,
tool-dependent cases explicitly skip; native handle/process tests still run.
On other platforms the Windows directory skips. Existing cross-platform tests
continue to cover catalog reconstruction, retained recovery diagnostics, GUI
shutdown decisions, and conversion logic. No automated test touches a physical
drive. CI publishes the portable kit and separate JUnit results as artifacts.

## 0.9.1 (Ankylosaurus) release regression checks

Run these against both the final signed standalone EXE and the installed
application as a standard user, with the installed shortcut starting in
Program Files. Retain asset hashes and package-smoke reports.

- Stage a Type 0 conversion, replace the original MIDI with an externally
  revised performance, then Save. Repeat with backups enabled and disabled,
  and after a further staged edit and Undo. The revised notes must survive,
  the conversion must remain pending, and the conflict must identify the song.
  Title-only edits must continue to preserve the external performance.
- Inspect and preview a 25 fps / 40 ticks-per-frame SMPTE file with a
  2,000-tick note: it must last two seconds. Check the other supported frame
  rates, including a -29 / 100 ticks-per-frame event at tick 3,000, which
  should play at 1.001 seconds and seek back to tick 3,000. In a Type 1 file,
  swapping tracks containing an attack at 0.125 seconds and a release at
  0.25 seconds must preserve that note length in inspection and rendered audio.
- Cancel boot repair after a converted output is published. If another writer
  replaces or edits that output, its bytes must survive and the conflict must
  be reported. Ordinary rollback must identify retained recovery copies.
  Repeat for failed output verification using disposable fixtures.
- Check image extraction/conversion progress placement on the actual desktop,
  including a moved main window and a second display. The dialog must be owned
  by the main window and open centered on it, bounded by the available screen.
- From the normal Program Files installation, open, edit, export, capture, and
  check for updates without running APS elevated. Unwritable destinations must
  give useful guidance. The automated installer's writable temporary location
  is not evidence for this case; keep its standard-user verification flag false
  until this check is performed on native Windows.
- Cancel rendering, extraction, repair, and writing, then immediately retry or
  close. Workers must finish safely, incomplete outputs must be identified, and
  pending edits must survive. Perform a write/read-back round trip only on a
  disposable 720 KB disk or emulator image and check a representative MIDI/E-SEQ
  song on the intended player for title, order, tempo, notes, and pedals.
- Open a known-good protected Yamaha PianoSoft floppy through **Read Floppy**
  without selecting recovery. Accept the Yamaha notice and verify song count,
  titles, catalog order, and exported song/catalog hashes against the known
  source. Record the actual drive, Windows version, and consent behavior.
- Run the bundled `--aps-package-smoke` command and require `disk_loading` and
  `smart_pianosoft` to pass along with the other cases. The latter executes
  numerical fingerprint synchronization and verifies encoded WAV channels.
- Attempt an SCP save to denied and full disposable destinations. The captured
  bytes must remain available, an existing destination must stay intact, and
  selecting another folder must save without another physical read. Cancelling
  the file dialog must require explicit confirmation before discarding data.
- Start an archival SCP read from **Read Floppy**, including recovery mode.
  Saving the acquired SCP must happen before decoding. An unsupported or
  undecodable capture must remain at the verified save location. Repeat with
  an existing SCP destination and explicitly approve replacement; the new
  capture must save successfully without rereading the disk.
- Enable **Create Album Subfolder for Save As Image** and place an earlier
  capture in that album folder. For a post-read Greaseweazle image save, choose
  its absent filename in the parent folder. APS must confirm replacement of
  the final file in the album folder; declining must preserve the earlier
  capture. Repeat with an extension added automatically.
- For automatic Smart PianoSoft matching, supply one confident recording and
  a competing recording with ambiguous fingerprint matches. Preparation must
  stop without publishing playback files or marking the album complete, name
  the unresolved candidate, and allow retry with explicit pairing.
- Check partial-image, image-capture, and SCP dialogs before any successful
  save, after a successful save, and after the remembered folder becomes
  unavailable. Defaults must be absolute writable user paths: remembered
  directory, Documents, then another user directory. Failed saves must not
  update the preference.
- Open an image through **Open Image** and verify that conversion, descriptive
  filenames, and title-space cleanup match the saved **Read Floppy** preferences
  and preparation-profile locks. Drive and recovery controls must be absent.
  E3 and ENSPIRE must allow descriptive filenames; Mark IV and earlier targets
  that require short names must keep that option disabled.
- Repeatedly open, cancel, and reopen the image browser and **Save As** folder
  picker, including switching between them. They must remain usable without a
  deleted-window error or unexpected changes to the main window's position.
- Open a disposable image containing both MIDI and E-SEQ songs with the same
  title. Enable conversion and descriptive filenames in Custom preparation,
  then export with **Save As**. Every song must have a distinct filename and
  retain its own musical content; no song may overwrite another. Repeat with
  E3 and ENSPIRE. Verify catalog-backed titles survive in the MIDI files,
  both E3 and ENSPIRE output omit MNG catalogs, and older targets' exported
  MNG records name actual files.
  Long filenames that cannot fit MNG records must not leave incompatible
  catalogs in the output; a destination containing stale catalogs must be
  rejected before any files are written.
- Read a disposable MIDI or E-SEQ floppy for ENSPIRE / DKC-900 with descriptive
  filenames enabled. Before saving, switch to Mark IV or an earlier model.
  Filenames must use the original disk stems with the required MIDI or FIL
  extension. Undo must restore the descriptive names. Repeat after explicitly
  renaming a song; that chosen name must be retained when compatible.
- With MIDI songs and valid PDISK/PSONG catalogs loaded, select **Custom**,
  enable **Create Missing Yamaha Catalogs**, and select **Name MIDI Files
  from Song Titles**. Verify the naming prompt's **Do not
  show this dialog again** choice persists only after Yes and is restored by
  **Reset Hidden Dialogs**. Catalog removal must always ask separately.
  Decline removal and check nothing changes; accept, Undo, then repeat and
  Save. Long names and catalog removal must be committed together. Save As
  must retain the source album. Repeat with an opened image and with a manual
  long filename edit, including a title edit after catalog removal is staged.
- Open folders and images with Yamaha catalogs. Verify `PDISK.MNG` and
  `PSONG.MNG` keep those filenames, show Type `DIR`, and have italic status
  titles. `PIANODIR.FIL` status titles must also be italic. Select **Custom** and
  enable missing catalog generation, edit song/album titles, and Undo: status rows must
  follow the save plan without changing the song count or creating files
  before Save.
- Start with a disposable E-SEQ album containing an album title and catalog
  number, prepare it for Mark III, convert to MIDI, and save. Both values must
  remain visible in the current APS session. Close and reopen the MIDI output;
  its album title must match `PDISK.MNG`, and `PSONG.MNG` must preserve song
  titles, order, and references to the exported files. A fresh MIDI-only reopen
  is not expected to recover the catalog number: no catalog-number field has
  been validated in `PDISK.MNG`.
- Export an image with **Save As** and **Save Prepared** into a folder with an
  existing song, catalog, and enabled metadata summary. Decline replacement
  and verify all files and pending edits remain unchanged. Approve replacement
  with backups enabled and verify the backups contain the previous bytes.
  Repeat with a full disposable destination; failed publication must preserve
  previous files or clearly identify retained recovery copies.
- Edit a song's title and filename, then drop a colliding malformed MIDI file
  and accept replacement. Failed conversion must retain the latest edits,
  conversion, row order, selection, and album information. A successful
  replacement must be reversible with one Undo action.
- Apply sustain softening to a Type 1 song with pedal presses and releases on
  different tracks sharing a port/channel, and with a press after Reset All
  Controllers. Verify every original pedal threshold transition remains at
  its original tick. Repeat cleanup with two ports sharing a channel; both
  destinations must retain their pedal events and final releases.
- Bulk-extract an image containing two album folders with separate PSONG
  catalogs and repeated song filenames. With descriptive names enabled and
  catalog generation disabled, verify each album's filenames use its own
  titles and track order.
- Merge overlapping notes with repair disabled, then repeat with remembered
  **Smart** or **Keep attacks** repair. Verify the remaining overlaps are
  repaired for both MIDI and E-SEQ, and Undo restores the previous staged
  performance.

Use read-only source floppies and disposable output destinations for these
checks. Keep Wine results labelled separately from native Windows acceptance.
