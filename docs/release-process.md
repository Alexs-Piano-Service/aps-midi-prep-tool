# Release packages and acceptance evidence

Keep the app version, `packaging/release.json`, README, changelog, and AppStream
in sync. An `unreleased` version has no publication date; `development_date`
dates its AppStream snapshot. On release day, set `status: ready` and `date` to
the actual UTC release date. Tagging and packaging check these values.

This checkout is **0.9.2 (Ankylosaurus), unreleased**, with a development snapshot
dated `2026-12-04`.

The latest published release is
[0.9.1 (Ankylosaurus)](https://github.com/Alexs-Piano-Service/aps-midi-prep-tool/releases/tag/v0.9.1),
published on December 3, 2026 in America/New_York (December 4 at 03:42:43 UTC).
The changelog and stable AppStream entry use `2026-12-04`. The previous
[0.9.0 (Ankylosaurus)](https://github.com/Alexs-Piano-Service/aps-midi-prep-tool/releases/tag/v0.9.0)
was published on November 26, 2026 in America/New_York (November 27 UTC).
Its Windows packages omitted NumPy; 0.9.1 includes it, along with reliability improvements.
Preserve the published `v0.9.0` and `v0.9.1` tags and assets. Metadata corrections
don't prove that a package passed acceptance.

The [0.9.x branch scope](../CONTRIBUTING.md#scope-of-the-09x-ankylosaurus-branch)
covers fixes and polish ahead of 1.0. In the examples, replace `vNEXT_VERSION`
with the version you're preparing. Source tests and Wine checks alone aren't
enough to publish.

Before tagging, follow the [metadata checklist](../CONTRIBUTING.md#ci-and-release-tags).
Remove candidate and planned-change wording; the validator rejects a released
README that still describes planned changes. After publication, update the
[download page](https://www.alexanderpeppe.com/aps-midi-prep-tool/): its badge,
version, date, and release-notes link must match GitHub. Start the next development
cycle with a version bump and an unreleased changelog section. Never move a
published tag to fix documentation.

## Historical release metadata

[v0.8.9](https://github.com/Alexs-Piano-Service/aps-midi-prep-tool/releases/tag/v0.8.9)
was published on October 19, 2026 at 00:07:29 UTC. Its current three assets are:

- `APS-MIDI-Prep-Tool-Setup-0.8.9.exe` — Windows installer.
- `APSMIDIPrepTool.exe` — standalone Windows executable.
- `APSMidiPrepTool-0.8.9-x86_64.AppImage` — Linux AppImage.

The 0.8.9 changelog and AppStream entries use its publication date. Its tag still
contains the original development metadata; don't move it or republish the
release. These corrections don't establish clean-machine acceptance or make
the tagged revision pass the release gate. No portable ZIP or Windows test kit
was published or required for 0.8.9.

## Build and test packages

Choose packages and exact filenames in the validated commit before tagging.
Always include the standalone EXE: Windows self-updates need it, even when an
installer or ZIP is available. Use `APSMIDIPrepTool.exe` to support v0.8.7, whose
updater doesn't recognize `APS.MIDI.Prep.Tool.exe`. Upload only one supported
standalone filename; multiple candidates are rejected as ambiguous. Test updates
from old clients as described below, even when the filename matches.

The signed Windows workflow saves `APSMIDIPrepTool.exe`, an installer, and a test
kit as CI artifacts, and stages them when given a release tag. The installer
uses the tested EXE as `APS MIDI Prep Tool.exe`, with the same dependencies.
After signing, the installed EXE must have the same hash and pass the same smoke
checks. The runner needs Inno Setup 6 (`ISCC.exe`).

Build portable ZIPs and Linux AppImages separately if the manifest requires them.
Stage every required package; the test kit can be optional. Failed builds or
acceptance tests leave the draft private.

Reuse accepted artifacts from the validated commit when available. Test the final
signed or archived files: rebuilding or signing changes their hashes and requires
another acceptance run.

- On clean Windows 10 and 11 machines, test every installer, portable package,
  and standalone EXE. Follow the full Windows test plan, including MP3 rendering,
  and keep results and environment records.
- On clean Linux without development tools, test AppImage launch, IMG creation
  and reopening, an HFE round trip, MP3 rendering, and refusal to overwrite an
  image changed outside the app.

The Linux build runs `--aps-package-smoke` from the finished AppImage before
writing its checksum. The `image_source_changes` case modifies an open disposable
IMG externally, checks that saving leaves it untouched, then tests saving to a
new file and saving after reload. This checks the packaged binary as well as
the source. Results and the AppImage's SHA-256 go under
`build/appimage/acceptance-VERSION-*/`. Failure stops checksum creation. These
local tests don't replace clean-machine acceptance or mark a version released.

Package checks cover `ui`, `img`, `disk_loading`, `image_source_changes`, `hfe`,
`mp3`, and `smart_pianosoft`. The disk-loading test requires consent and compares
songs and catalog bytes using a synthetic protected device. Physical floppies
still need separate testing.

The UI test checks that Smart PianoSoft is available. Its workflow test uses an
original synthetic recording and MIDI fingerprints to check song-list input,
source preservation, synchronization, and encoded WAV channels. It needs no CD
drive or commercial music. The old `--include-smart-pianosoft` and Windows
`-IncludeSmartPianoSoft` flags still work, but the test now always runs. Linux
builds include the CD reader (`BUNDLE_CDDA=1`); development builds can set
`BUNDLE_CDDA=0` to omit it. Physical Disklavier playback still needs
[hardware testing](playback-and-audio.md#smart-pianosoft-beta).

To rebuild offline with dependencies already installed:

```bash
PIP_NO_INDEX=1 GREASEWEAZLE_REQUIREMENT=greaseweazle==1.23 ./scripts/build_appimage.sh
```

This requires all build dependencies and appimagetool to be installed already.
Keep source and artifact verification separate: the local 0.8.7 AppImage was
built before the source-change safeguard landed. Until an installed package
passes that case, reopen images after external edits or repairs, or recover
pending edits with **Save As Image** to a new filename.

The signed EXE also runs an automated smoke check after packaging. Run that
check locally on Windows with:

```powershell
./scripts/test_windows_package.ps1 -ExecutablePath dist/APSMIDIPrepTool.exe -OutputDirectory C:/Temp/aps-package-smoke
```

The build checks NumPy's native FFT in PyInstaller's Python interpreter and
bundles its runtime. Listing NumPy as a dependency alone isn't enough.

Test the installer itself with `scripts/test_windows_installer.ps1`, passing
`-InstallerPath`, `-StandalonePath`, `-OutputDirectory`, and `-ExpectedVersion`.
It installs into a disposable folder, verifies the installed payload hash, and
runs all seven checks from that folder. Keep native standard-user tests from
Program Files and the known-good protected Yamaha floppy in the acceptance
record; Wine and synthetic fixtures do not establish either result.

The standalone runner removes development tools from PATH, enforces a timeout,
and records the EXE hash. A pass on a developer machine or CI runner still needs
clean-machine testing.

## Record acceptance and publish

Save acceptance results outside tracked source, such as
`dist/release-acceptance.json`. Record the **uploaded package's** SHA-256; for an
extracted ZIP, use the ZIP's hash. Also keep the EXE hash in the linked Windows
environment record. Add one record per package/platform, including extra EXE,
ZIP, or AppImage uploads. Test kits need no separate acceptance.

Fill in this template with actual results:

```json
{
  "tag": "vNEXT_VERSION",
  "commit": "FULL_VALIDATED_COMMIT_SHA",
  "packages": [
    {
      "asset": "APSMIDIPrepTool.exe",
      "sha256": "SHA256_OF_UPLOADED_EXE",
      "platform": "windows-11",
      "clean_machine": true,
      "tester": "Tester name",
      "evidence": "Location of retained results.csv, environment.json, and outputs",
      "checks": {
        "launch": "PASS",
        "img_create_reopen": "PASS",
        "hfe_roundtrip": "PASS",
        "mp3_render": "PASS"
      }
    }
  ]
}
```

Repeat for `windows-10` and each Windows package; use `linux` for the AppImage.
Enter PASS only after running the checks, and keep the supporting results.
The helper checks identities, completeness, and hashes; testers are responsible
for accurate evidence.

Stage with `scripts/release_assets.py stage`, then use `publish` as shown in
[CONTRIBUTING](../CONTRIBUTING.md#ci-and-release-tags). Future releases must use
this gate. It rejects missing uploads, incomplete metadata, wrong tags or commits,
missing CI, and absent or mismatched clean-machine evidence. Staging updates a
draft without silently replacing assets. Edit release notes before publishing.

The helpers use GitHub's documented [draft release commands](https://cli.github.com/manual/gh_release_create)
and [explicit publication command](https://cli.github.com/manual/gh_release_edit).
Direct publication through GitHub can bypass these checks; repository access
controls remain the boundary for who can publish.

## Self-update publication and acceptance

Build with `build/build_windows_main.ps1 -OneFile -Name APSMIDIPrepTool` or
`scripts/build_appimage.sh`. Both embed `build-info.json` beside the Python
modules, with `package_kind` (`windows-onefile` or `linux-appimage`) and
`architecture` (`x86_64` or `aarch64`). Windows folder builds use `windows-onedir`
and need manual updates, as do source builds and unsupported packages.

An updater-enabled build without these markers can qualify if runtime checks
identify a supported standalone EXE or AppImage. A filename alone isn't enough;
never copy another build's marker. The legacy `write_build_info.py DESTINATION`
command writes only source identity; the build scripts pass a package kind to
include the full identity.

Use the Trusted Signing workflow for Windows. The installed and replacement
EXEs must have valid Authenticode signatures from the same publisher. Changing
publishers requires a manual transition; don't bypass the check. Publish the
exact tested files under the stable
`vVERSION` tag in `Alexs-Piano-Service/aps-midi-prep-tool`, with a GitHub asset
SHA-256 digest. AppImages use the digest from the official release over HTTPS;
this repository does not provide detached AppImage signatures. See the
[updater trust contract](self-updates.md#verification-and-trust).

Once the stable release is public and all required assets are available, set
`latest_version` in `https://www.alexanderpeppe.com/aps-midi-prep-tool-data/update.json`
to that version without `v`. Match its download and release-notes links to the
release. This is a separate website update; builds and tests don't publish it.
The feed announces a version, not an arbitrary executable URL. Drafts,
prereleases, and releases with missing assets can't install automatically.

Before announcing the first updater release or a packaging change, test an update
from the previous supported signed EXE or AppImage on a removable drive:

- Rename a copy and check that it restarts at the same path and filename.
- Check that startup JSON and music files are byte-for-byte unchanged,
  preferences survive, and the previous executable remains available.
- Test cancelled and failed downloads, invalid hashes, invalid or mismatched
  Windows signers, insufficient space or permissions, unsaved edits, active disk
  work, and recovery from replacement or restart failures.

Keep native Windows 10/11 and Linux results with the acceptance record. Copies
that predate updater support need one manual replacement first.

For v0.8.7, use the released signed EXE. Test its original filename and a renamed
copy in a USB folder with spaces. Record old and new hashes, the downloaded asset
name, restart path, and displayed version. Rebuilding old source or testing only
the new updater doesn't verify updates from the released app.

Run several successful updates in a row. Each must leave one current `.previous`
recovery copy and no completed `.aps-update-*` directory. Record any older backups
before testing; those may remain.

Cancel a download and try read-only, full, and disconnected disposable drives.
The app and adjacent customer files must stay intact. If the drive is unavailable,
recovery must be clearly reported and retained. Successful-update cleanup must
keep failed or unfinished update directories. Never simulate drive failures on
customer media. Record evidence before marking these native checks complete.
