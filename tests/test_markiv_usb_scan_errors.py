"""Only scan failures with known diagnostic provenance are omitted from USB work."""

import builtins
import errno
import io
import json
from pathlib import Path, PureWindowsPath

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


def test_windows_scan_error_uses_portable_path(monkeypatch):
    root = PureWindowsPath(r'D:\Mark IV')
    folder = root / 'songs/user/2'

    def inaccessible(path, *, followlinks, onerror):
        onerror(PermissionError(errno.EACCES, 'Access denied', str(folder)))
        return ()

    monkeypatch.setattr(library, 'Path', PureWindowsPath)
    monkeypatch.setattr(library.os, 'walk', inaccessible)
    errors, sources = [], {}
    assert list(library._walk(root, errors, None, error_sources=sources)) == []

    assert errors == ['Could not scan D:/Mark IV/songs/user/2: Access denied']
    assert sources == {errors[0]: 'songs/user/2'}


def test_legacy_windows_scan_error_retains_original_message_and_portable_source():
    message = r'Could not scan D:\Mark IV\songs\user\2: Access denied'
    manifest = {'source': r'D:\Mark IV', 'errors': [message]}
    assert library._archived_scan_errors(manifest) == ([message], {message: 'songs/user/2'})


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

    assert all(relative in message for message, relative in plan.scan_error_sources.items())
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


@pytest.mark.parametrize('music_failure', (False, True))
@pytest.mark.parametrize('link_kind', ('outside', 'inside', 'missing', 'loop', 'parent'))
def test_archive_with_unsafe_diagnostic_files_can_prepare_intact_music(
        tmp_path, monkeypatch, music_failure, link_kind):
    source, unavailable = _source(tmp_path, music_failure)
    archive = backup.run_backup(library.scan_library(source), tmp_path / 'archives')
    assert archive.status == 'complete', archive.errors
    manifest = json.loads((archive.folder / 'manifest.json').read_text())
    bad_files = [archive.folder / row['destination'] for row in manifest['files']
                 if row['source'] in unavailable]
    blocked_reads = set()
    for number, path in enumerate(bad_files):
        payload = path.read_bytes()
        path.unlink()
        target = tmp_path / f'external-{number}.mid'
        link = path
        if link_kind == 'parent':
            link = path.parent
            link.rmdir()
            target = tmp_path / f'external-{number}'
            target.mkdir()
            (target / path.name).write_bytes(payload)
            blocked_reads.add(target / path.name)
        elif link_kind == 'inside':
            target = archive.folder / f'unlisted-{number}.mid'
            target.write_bytes(payload)
        elif link_kind == 'outside':
            target.write_bytes(payload)
        elif link_kind == 'loop':
            target = path
        try:
            link.symlink_to(target, target_is_directory=link_kind == 'parent')
        except (OSError, NotImplementedError):
            pytest.skip('Creating symbolic links is not available')
        blocked_reads.update((path, target))

    open_path = Path.open
    open_builtin = builtins.open
    open_fd = library.os.open

    def guarded_open(path, *args, **kwargs):
        assert path not in blocked_reads, f'Unsafe archive file was opened: {path}'
        return open_path(path, *args, **kwargs)

    def guarded_builtin(path, *args, **kwargs):
        assert isinstance(path, int) or Path(path) not in blocked_reads
        return open_builtin(path, *args, **kwargs)

    def guarded_fd(path, *args, **kwargs):
        assert Path(path) not in blocked_reads
        return open_fd(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', guarded_open)
    monkeypatch.setattr(builtins, 'open', guarded_builtin)
    monkeypatch.setattr(library.os, 'open', guarded_fd)
    plan = library.scan_library(archive.folder)
    assert set(plan.scan_error_sources.values()) == set(unavailable)
    assert all(item.original_source not in unavailable for item in plan.files)
    _assert_scan_error_policy(plan, tmp_path, music_failure)


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('music_failure', [False, True])
def test_source_inventory_gaps_survive_archive_reopening(tmp_path, monkeypatch, legacy, music_failure):
    source, names = _source(tmp_path, music_failure)
    denied = {(source / name).parent for name in names}
    scandir = library.os.scandir

    def inaccessible(path):
        if Path(path) in denied:
            raise PermissionError(errno.EACCES, 'Synthetic access denied', str(path))
        return scandir(path)

    with monkeypatch.context() as patch:
        patch.setattr(library.os, 'scandir', inaccessible)
        original = library.scan_library(source)
    archive = backup.run_backup(original, tmp_path / 'archives')
    assert archive.status == 'incomplete'
    if legacy:
        path = archive.folder / 'manifest.json'
        manifest = json.loads(path.read_text())
        del manifest['scan_errors'], manifest['scan_error_sources']
        path.write_text(json.dumps(manifest))

    reopened = library.scan_library(archive.folder)
    assert reopened.scan_errors == original.scan_errors
    assert reopened.scan_error_sources == original.scan_error_sources
    result = backup.run_backup(reopened, tmp_path / 'usb', archival_mode=False)
    assert result.status == ('incomplete' if music_failure else 'complete')
    assert result.decoded == 1
    readme = (result.folder / 'README.txt').read_text()
    assert 'SOURCE ARCHIVE INCOMPLETE' in readme
    assert 'songs/DiAg' not in readme
    assert str(source) not in readme
    if music_failure:
        assert 'songs/user/2' in readme and 'Status: INCOMPLETE' in readme
        assert any('songs/user/2' in error for error in result.errors)
        assert backup.verify_backup(result.folder)
    else:
        assert not result.errors and not backup.verify_backup(result.folder)


@pytest.mark.parametrize('damage', ['duplicate', 'source', 'case', 'file_count', 'album_bytes',
                                     'total_bytes', 'copied', 'verified', 'converted', 'decoded', 'audio_skipped'])
def test_verify_and_reopen_agree_on_original_identities_and_counts(tmp_path, damage):
    source, _ = _source(tmp_path, False)
    archive = backup.run_backup(library.scan_library(source), tmp_path / 'archives')
    assert archive.status == 'complete' and not backup.verify_backup(archive.folder)
    path = archive.folder / 'manifest.json'
    manifest = json.loads(path.read_text())
    first, second = manifest['files']
    if damage == 'duplicate':
        (archive.folder / second['destination']).unlink()
        manifest['files'][1] = first.copy()
    elif damage == 'source':
        second['source'] = first['source']
    elif damage == 'case':
        second['destination'] = first['destination'].swapcase()
    elif damage in ('file_count', 'album_bytes'):
        manifest['albums'][0]['file_count' if damage == 'file_count' else 'total_bytes'] += 1
    else:
        manifest[damage] += 1
    path.write_text(json.dumps(manifest))
    assert backup.verify_backup(archive.folder)
    with pytest.raises(ValueError):
        library.scan_library(archive.folder)


def test_legacy_conversion_error_does_not_become_a_missing_album(tmp_path):
    source, _ = _source(tmp_path, False)
    archive = backup.run_backup(library.scan_library(source), tmp_path / 'archives')
    path = archive.folder / 'manifest.json'
    manifest = json.loads(path.read_text())
    del manifest['scan_errors'], manifest['scan_error_sources']
    failure = 'Old.FIL: E-SEQ conversion failed'
    manifest.update(status='incomplete', errors=[failure], conversion_errors=[failure])
    path.write_text(json.dumps(manifest))

    plan = library.scan_library(archive.folder)
    assert not plan.scan_errors and plan.source_archive_incomplete
    result = backup.run_backup(plan, tmp_path / 'usb', archival_mode=False)
    assert result.status == 'complete' and not result.errors
    assert 'SOURCE ARCHIVE INCOMPLETE' in (result.folder / 'README.txt').read_text()


def test_usb_verification_checks_recorded_playback_album(tmp_path):
    source, _ = _source(tmp_path, False)
    usb = backup.run_backup(library.scan_library(source), tmp_path / 'usb', archival_mode=False)
    assert not backup.verify_backup(usb.folder)
    path = usb.folder / 'manifest.json'
    manifest = json.loads(path.read_text())
    manifest['albums'][0]['playback_destination'] = 'Another album'
    path.write_text(json.dumps(manifest))
    assert any('playback destination' in error for error in backup.verify_backup(usb.folder))
