# Contributing

Thanks for helping improve APS MIDI Prep Tool.

## Ground Rules

- Test with copies. Don't risk the only copy of a disk or customer file.
- Share only files you have permission to share. Keep commercial libraries,
  proprietary firmware, copyrighted disks, and private customer files out of uploads.
- Make bugs reproducible. Use original or public-domain samples, or arrange a
  private exchange first.
- Check the target drive before formatting or writing: both can destroy its data.
- Mention third-party names only to explain compatibility or preservation,
  without implying endorsement or affiliation.

## Scope of the 0.9.x (Ankylosaurus) branch

Keep 0.9.x changes to bug fixes, reliability, regression tests, and polish.
Major new features are out of scope as we work toward 1.0, which has no release
date yet.

This checkout is **0.9.2, unreleased**. The latest release is 0.9.1, published
December 4, 2026 (UTC). See [release status and requirements](docs/release-process.md)
before preparing a release.

## Development Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install 'PySide6>=6.6,<6.12' certifi mido numpy
python3 aps_midi_prep_tool.py
```

Image, floppy, and audio workflows may also need `mtools`, the Greaseweazle CLI,
FluidSynth with a redistributable SoundFont, and LAME.

## Before Submitting Changes

Install the test dependencies, then run the release checks:

```bash
python -m pip install -r requirements-test.txt
make release-check
```

This runs the full test suite and checks release metadata and translations.
For floppy, image, E-SEQ, or MIDI conversion changes, also try representative
files and describe what you tested. Use copies.

Qt tests share an application and cleanup code in `tests/conftest.py`. Closing
a widget only hides it; `processEvents()` alone won't finish queued
`deleteLater()` calls outside Qt's main loop. Teardown deletes leftover windows
and flushes deferred deletions, preserving widgets from longer-lived fixtures.
Fixtures must still stop their own workers and release other resources.

Tests that use widgets also trigger Python wrapper-cycle collection at the next
test boundary, after pytest releases fixture values. This includes hidden and
already-deleted widgets. Pure Python tests skip that collection. Use
`@pytest.mark.qt_gc` when a QObject-only test needs it.

To profile tests without changing their coverage, record setup, execution, and
teardown totals by test file:

```bash
python -m pytest -q tests --durations=20 --timing-report=test-results/timings.json
```

CI uploads timings with its logs and JUnit results. Both platforms run the full
serial suite, including cumulative Qt lifetime checks. Each job has a 120-minute
timeout to allow for slower runners and native tool tests.

### E-SEQ conversion playback checks

Run the developer-only audio tests to verify that converted MIDI makes sound:

```bash
python -m pytest -q tests/audio --audio-require-tools
```

These tests convert original Disklavier FIL, Q11, and Clavinova MDA test phrases,
then render the MIDI with FluidSynth. They check volume and pitch across notes,
rests, tempo changes, and startup or intentional mutes. A deliberately silent
conversion must fail. The fixtures contain no customer music or commercial library.

Install FluidSynth and a General MIDI piano SoundFont (on Debian/Ubuntu,
`sudo apt-get install fluidsynth timgm6mb-soundfont`). To use other installations,
set `APS_TEST_FLUIDSYNTH` to the executable and `APS_TEST_SOUNDFONT` to the
SoundFont file. Tests render offline into pytest's temporary directory, without
speakers or a MIDI device. They are developer tools, separate from the app.

The ordinary suite skips these checks when tools are missing; the command above
fails instead. Linux CI installs the tools and sets `APS_REQUIRE_AUDIO_TESTS=1`.
These tests cover the supplied phrases; other files and physical pianos still
need playback checks.

## CI and release tags

Local and signed Windows builds use `build/build_windows_main.ps1`. It requires
all five mtools executables
(`mformat`, `mcopy`, `mdir`, `mdel`, `mren`) on PATH or in the bundled mtools
folder. PyInstaller bundles their DLLs. Use the MSYS2 action's `msys2-location`
to find mtools; don't assume `C:\msys64`. Run `python scripts/check_mtools.py`
before testing.

HFE support is required. `scripts/stage_windows_hfe_tool.ps1` downloads a pinned
Greaseweazle archive, verifies its SHA-256, and records the extracted files.
The build checks that record and bundles the library, DLLs, and licenses.
Local builds stage these automatically unless you set `APS_WINDOWS_GW_DIR` or
`-GreaseweazleDirectory`. A lone `gw.exe` or incomplete or modified files fail the build.

LAME uses the complete runtime and documentation staged by
`scripts/stage_windows_lame.ps1`, including mpg123 for LAME 4. Staging and builds
verify the encoder starts with MSYS2 removed from PATH, so missing runtime DLLs
fail before packaging. Set `APS_WINDOWS_LAME_DIR` or `-LameDirectory`
to that stage; otherwise the build stages the MSYS2 installation containing
`-LameExe` or the `lame.exe` found on PATH. `-BundleLame $false` is only for
special-purpose development builds, which cannot pass release acceptance.
`-OneFile -Name APSMIDIPrepTool` selects the signed workflow's EXE layout;
the default local layout remains a folder named `APS MIDI Prep Tool`.

**CI** runs the full suite on Linux and Windows for every branch push and pull
request. Both jobs install mtools and Greaseweazle to test real images. Linux
also installs Qt Multimedia dependencies, including `libpulse0`. Require both
**Tests (ubuntu-latest)** and **Tests (windows-latest)** in branch protection.

In `Alexs-Piano-Service/aps-midi-prep-tool`, passing push CI on `main` starts
**Release Windows (Signed)** for the same commit. Windows CI and signing use
the same [setup action](.github/actions/setup-windows/action.yml) and install
both test and build requirements. The release gate verifies both CI jobs before
packaging.

For automatic builds, signing compares its checkout, runner image, Python,
installed packages, and native tool executables with the SHA-256 digest of
`windows-environment.json` from the triggering run. A match lets signing reuse
the full regression result and repeat just the timing-sensitive Qt and MIDI
worker tests. A mismatch, missing evidence, or a manual build runs the full
Windows regression suite again. Every build runs the native Windows tests
against its own staged tools before packaging.

The `APSMIDIPrepTool-windows-signed` artifact contains the signed EXE,
installer, and manual test kit. The workflow tests the EXE's window, IMG
creation and reopening, HFE round trip, and built-in piano MP3 rendering
with development tools removed from PATH.
`windows-package-smoke` records the hash and results. Clean Windows 10 and 11
acceptance is still required. Signing uses the public repository's Azure setup
and is skipped for other repositories and PRs.

`packaging/release.json` defines the version, status, date, and required package
filenames. Keep it in sync with the app, README, changelog, and AppStream.
Preserve published tags and assets, including 0.9.0 and 0.9.1.

Before tagging, complete [release acceptance](docs/release-process.md), then:

1. Set `status: ready` and the actual UTC release date in the manifest.
2. Change the README label to `Current version` and date the changelog entry.
3. Set AppStream to a stable release with the same date. Remove candidate and
   planned-change wording from the README and AppStream description.
4. Commit these changes together, push, and wait for both CI jobs to pass.

Replace `vNEXT_VERSION` below with the accepted version. The tagging helper
checks version consistency and rejects unreleased metadata or missing, failed,
or skipped CI:

```bash
python scripts/tag_release.py vNEXT_VERSION --repo OWNER/REPOSITORY
git push RELEASE_REMOTE vNEXT_VERSION
```

The helper creates a local annotated tag and records its CI URL. It does not
push. Packaging validates the same metadata, including tags supplied directly
to the workflow. Use `GH_TOKEN` or `GITHUB_TOKEN` for private Actions access.

Stage packages in a **draft** and publish only after all uploads pass acceptance.
The Windows workflow's optional `release_tag` stages the signed EXE, installer,
and test kit during a manual run; publication does not trigger it. Build and
stage any required portable ZIP or Linux AppImage separately. Set exact filenames
in the manifest before tagging. You can stage accepted artifacts without rebuilding:

```bash
python scripts/release_assets.py stage vNEXT_VERSION --repo OWNER/REPOSITORY --files dist/PACKAGE
python scripts/release_assets.py publish vNEXT_VERSION --repo OWNER/REPOSITORY --acceptance dist/release-acceptance.json
```

Use this `publish` command for future releases. It checks the remote tag, CI
commit, required assets, and clean-machine results against each package's SHA-256.
See [release evidence](docs/release-process.md) for the record format and
[Windows acceptance](docs/windows-test-plan.md) for the tests.

Staging and the legacy signing workflow refuse to modify published releases.
Administrators can bypass these helpers through GitHub, so restrict release/tag
permissions if needed. Don't bypass the checks to publish a release.

The gate uses GitHub [workflow run](https://docs.github.com/en/rest/actions/workflow-runs#list-workflow-runs-for-a-workflow)
and [workflow job](https://docs.github.com/en/rest/actions/workflow-jobs#list-jobs-for-a-workflow-run)
APIs to check commit identity and both test results.

## Documentation

For Windows IMG/HFE changes, follow the [Windows test plan](docs/windows-test-plan.md)
for native tests and package acceptance. CI provides a portable fixture kit and
JUnit results. Testers need the packaged EXE and Windows PowerShell on a clean
machine. Use `--windows-require-tools` so missing tools fail the release run.

Keep `README.md` user-focused, keep `CHANGELOG.md` updated, and update
`aps_midi_prep_tool_app/eseq_reference.md` when E-SEQ behavior changes.

## License

By contributing, you agree to license your work under the Apache License, Version 2.0.
