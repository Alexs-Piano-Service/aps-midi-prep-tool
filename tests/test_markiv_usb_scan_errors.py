"""Only scan failures with known diagnostic provenance are omitted from USB work."""

import errno
import io
import json
from pathlib import Path

import mido
import pytest

from aps_midi_prep_tool_app.markiv_backup import backup, library


def _source(tmp_path, music_failure):
    source = tmp_path / 'source'
    midi = mido.MidiFile(type=0)
    midi.tracks.append(mido.MidiTrack([
        mido.Message('note_on', note=60, velocity=75),
        mido.Message('note_off', note=60, time=480),
    ]))
    payload = io.BytesIO()
    midi.save(file=payload)
    names = ['songs/user/1/Good.mid', 'songs/DiAg/1/Diagnostic.mid']
    if music_failure:
        names.append('songs/user/2/Unavailable.mid')
    for name in names:
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload.getvalue())
    return source, names[1:]


def _assert_scan_error_policy(plan, tmp_path, music_failure):
    assert len(plan.scan_errors) == 1 + int(music_failure)
    assert set(plan.scan_error_sources) == set(plan.scan_errors)
    diagnostic = {message for message, source in plan.scan_error_sources.items()
                  if source.casefold().startswith('songs/diag/')}
    retained = set(plan.scan_errors) - diagnostic
    assert len(diagnostic) == 1 and len(retained) == int(music_failure)

    archival = backup.run_backup(plan, tmp_path / 'archival-output')
    assert archival.status == 'incomplete'
    assert set(plan.scan_errors).issubset(archival.errors)

    result = backup.run_backup(plan, tmp_path / 'usb-output', archival_mode=False)
    assert result.status == ('incomplete' if music_failure else 'complete'), result.errors
    assert not diagnostic.intersection(result.errors)
    assert not diagnostic.intersection(result.warnings)
    assert retained.issubset(result.errors)
    assert not music_failure or (result.folder / '.incomplete').exists()
    manifest = json.loads((result.folder / 'manifest.json').read_text())
    assert manifest['errors'] == result.errors
    midis = [row for row in manifest['derivatives']
             if row['kind'] == 'MIDI' and row['status'] == 'verified']
    assert len(midis) == 1
    assert len(Path(midis[0]['destination']).parts) == 2
    assert (result.folder / midis[0]['destination']).is_file()
    if not music_failure:
        assert backup.verify_backup(result.folder) == []


@pytest.mark.parametrize('music_failure', (False, True))
@pytest.mark.parametrize('failure', ('directory', 'file'))
def test_raw_diagnostic_scan_failures_are_excluded_by_original_path(
        tmp_path, monkeypatch, music_failure, failure):
    source, unavailable = _source(tmp_path, music_failure)
    paths = {source / relative for relative in unavailable}
    with monkeypatch.context() as patch:
        if failure == 'directory':
            denied = {path.parent for path in paths}
            scandir = library.os.scandir

            def inaccessible(path):
                if Path(path) in denied:
                    raise PermissionError(errno.EACCES, 'Synthetic access denied', str(path))
                return scandir(path)

            patch.setattr(library.os, 'scandir', inaccessible)
        else:
            lstat = Path.lstat

            def inaccessible(path, *args, **kwargs):
                if path in paths:
                    raise PermissionError(errno.EACCES, 'Synthetic access denied', str(path))
                return lstat(path, *args, **kwargs)

            patch.setattr(Path, 'lstat', inaccessible)
        plan = library.scan_library(source)

    _assert_scan_error_policy(plan, tmp_path, music_failure)


@pytest.mark.parametrize('music_failure', (False, True))
@pytest.mark.parametrize('failure', ('missing', 'unreadable'))
def test_archive_diagnostic_failures_keep_original_identity_after_renaming(
        tmp_path, monkeypatch, music_failure, failure):
    source, unavailable = _source(tmp_path, music_failure)
    archive = backup.run_backup(library.scan_library(source), tmp_path / 'archives')
    assert archive.status == 'complete', archive.errors
    manifest = json.loads((archive.folder / 'manifest.json').read_text())
    paths = {archive.folder / row['destination'] for row in manifest['files']
             if row['source'] in unavailable}
    assert paths and all('songs' not in path.relative_to(archive.folder).parts for path in paths)
    with monkeypatch.context() as patch:
        if failure == 'missing':
            for path in paths:
                path.unlink()
        else:
            stat = Path.stat

            def inaccessible(path, *args, **kwargs):
                if path in paths:
                    raise PermissionError(errno.EACCES, 'Synthetic archive access denied', str(path))
                return stat(path, *args, **kwargs)

            patch.setattr(Path, 'stat', inaccessible)
        plan = library.scan_library(archive.folder)

    assert set(plan.scan_error_sources.values()) == set(unavailable)
    _assert_scan_error_policy(plan, tmp_path, music_failure)


def test_usb_does_not_suppress_unattributed_errors_that_mention_diagnostics(tmp_path):
    source, _ = _source(tmp_path, False)
    plan = library.scan_library(source)
    error = 'Scan failed near songs/diag; the source directory could not be enumerated'
    plan.scan_errors.append(error)

    result = backup.run_backup(plan, tmp_path / 'output', archival_mode=False)

    assert result.status == 'incomplete'
    assert error in result.errors
    assert (result.folder / '.incomplete').exists()
