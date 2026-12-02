"""Unavailable source files and catalogs do not prevent unrelated playback exports."""

import hashlib
import io
import json
from pathlib import Path

import mido
import pytest

from aps_midi_prep_tool_app.audio_preparation import MIDI_MP3
from aps_midi_prep_tool_app.markiv_backup import backup
from aps_midi_prep_tool_app.markiv_backup.library import CancelledError, scan_library
from aps_midi_prep_tool_app.smart_pianosoft import update_smart_pianosoft_disk_title


def _midi(note):
    midi = mido.MidiFile(type=0)
    midi.tracks.append(mido.MidiTrack([
        mido.Message('note_on', note=note, velocity=70),
        mido.Message('note_off', note=note, time=480),
    ]))
    stream = io.BytesIO()
    midi.save(file=stream)
    return stream.getvalue()


def _write(root, relative, payload):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def _plan(tmp_path, *, archive=False, catalogs=False):
    source = tmp_path / 'source'
    _write(source, 'songs/user/1/First.mid', _midi(60))
    _write(source, 'songs/user/2/Second.mid', _midi(67))
    if catalogs:
        for album in (1, 2):
            _write(source, f'songs/user/{album}/PDISK.MNG',
                   update_smart_pianosoft_disk_title(b'', f'Album {album}'))
    if archive:
        result = backup.run_backup(scan_library(source), tmp_path / 'archives')
        assert result.status == 'complete', result.errors
        source = result.folder
    return scan_library(source)


def _manifest(result):
    return json.loads((result.folder / backup.MANIFEST).read_text())


def _prepared_songs(result):
    return [record for record in _manifest(result)['derivatives']
            if record['kind'] == 'MIDI' and record['status'] == 'verified']


@pytest.mark.parametrize('archive', (False, True))
@pytest.mark.parametrize('archival_mode', (False, True))
@pytest.mark.parametrize('failure', ('missing', 'symlink'))
def test_unavailable_source_is_reported_and_other_song_is_prepared(
        tmp_path, archive, archival_mode, failure):
    plan = _plan(tmp_path, archive=archive)
    first = next(item for item in plan.files if (item.original_source or item.source)
                 == 'songs/user/1/First.mid')
    second = next(item for item in plan.files if (item.original_source or item.source)
                  == 'songs/user/2/Second.mid')
    unavailable = plan.source / first.source
    unavailable.unlink()
    outside = _write(tmp_path, 'outside.mid', _midi(99))
    if failure == 'symlink':
        try:
            unavailable.symlink_to(outside)
        except OSError as exc:
            pytest.skip(f'Symbolic links are unavailable: {exc}')
    source_bytes = (plan.source / second.source).read_bytes()

    result = backup.run_backup(plan, tmp_path / 'output', archival_mode=archival_mode,
                               audio_output=MIDI_MP3)

    assert result.status == 'incomplete'
    assert result.verified == len(plan.files) - 1
    manifest = _manifest(result)
    failed, = [record for record in manifest['files'] if record['status'] == 'failed']
    assert failed['source'] == first.source
    assert failed['original_source'] == first.original_source
    assert any(first.source in error for error in result.errors)
    prepared, = _prepared_songs(result)
    assert prepared['source'] == second.source
    assert (result.folder / prepared['destination']).read_bytes() == source_bytes
    assert (plan.source / second.source).read_bytes() == source_bytes
    assert outside.read_bytes() == _midi(99)
    assert unavailable.is_symlink() if failure == 'symlink' else not unavailable.exists()
    assert (result.folder / '.incomplete').exists()


def test_unsafe_source_path_is_refused_without_stopping_other_songs(tmp_path):
    plan = _plan(tmp_path)
    first = next(item for item in plan.files if item.source.endswith('First.mid'))
    first.source = '../outside.mid'
    outside = _write(tmp_path, 'outside.mid', _midi(99))

    result = backup.run_backup(plan, tmp_path / 'output', archival_mode=False)

    assert result.status == 'incomplete'
    assert any('Unsafe relative path: ../outside.mid' in error for error in result.errors)
    assert len(_prepared_songs(result)) == 1
    assert outside.read_bytes() == _midi(99)


@pytest.mark.parametrize('archive', (False, True))
@pytest.mark.parametrize('archival_mode', (False, True))
@pytest.mark.parametrize('failure', ('missing', 'changed', 'unreadable'))
def test_catalog_read_failure_is_reported_and_all_songs_are_prepared(
        tmp_path, monkeypatch, archive, archival_mode, failure):
    plan = _plan(tmp_path, archive=archive, catalogs=True)
    catalog = next(item for item in plan.files if (item.original_source or item.source)
                   == 'songs/user/1/PDISK.MNG')
    bad_path = plan.source / catalog.source
    original = bad_path.read_bytes()
    read = backup._read_conversion_source
    attempts = []
    copied_parts = Path(catalog.destination).parts

    def fail_one_catalog(path, checksum, cancel=None):
        if (path == bad_path or (archival_mode and not archive
                                 and path.parts[-len(copied_parts):] == copied_parts)):
            attempts.append(path)
            if failure == 'missing':
                path.unlink()
            elif failure == 'changed':
                path.write_bytes(update_smart_pianosoft_disk_title(b'', 'Changed album'))
            else:
                raise PermissionError('Catalog is no longer readable')
        return read(path, checksum, cancel)

    monkeypatch.setattr(backup, '_read_conversion_source', fail_one_catalog)
    result = backup.run_backup(plan, tmp_path / 'output', archival_mode=archival_mode,
                               audio_output=MIDI_MP3, preserve_yamaha_catalogs=True)

    assert result.status == 'incomplete'
    assert result.verified == len(plan.files) - 1
    # A failed template is not reused during catalog creation.
    assert attempts == [result.folder / catalog.destination
                        if archival_mode and not archive else bad_path]
    assert len(_prepared_songs(result)) == 2
    manifest = _manifest(result)
    failed, = [record for record in manifest['files'] if record['status'] == 'failed']
    assert failed['source'] == catalog.source
    assert failed['original_source'] == catalog.original_source
    assert failed['sha256'] == hashlib.sha256(original).hexdigest()
    assert any(catalog.source in error and 'source catalog' in error for error in result.errors)
    prepared_catalogs = [record for record in manifest['derivatives']
                         if record['kind'] == 'Yamaha catalog' and record['status'] == 'verified']
    assert prepared_catalogs
    assert all(record['original'] != catalog.destination for record in prepared_catalogs)
    for prepared in _prepared_songs(result):
        assert (result.folder / prepared['destination']).read_bytes() == (
            plan.source / prepared['source']).read_bytes()
    changed_path, = attempts
    if archival_mode and not archive:
        assert bad_path.read_bytes() == original
    if failure == 'missing':
        assert not changed_path.exists()
    elif failure == 'changed':
        assert changed_path.read_bytes() == update_smart_pianosoft_disk_title(b'', 'Changed album')
    else:
        assert changed_path.read_bytes() == original


@pytest.mark.parametrize('failure', ('cancel', 'unexpected', 'journal'))
def test_catalog_isolation_preserves_cancellation_and_fatal_failures(
        tmp_path, monkeypatch, failure):
    plan = _plan(tmp_path, catalogs=True)
    read = backup._read_conversion_source
    append = backup._ManifestJournal.append

    def fail_catalog(path, checksum, cancel=None):
        if path.name == 'PDISK.MNG':
            if failure == 'cancel':
                raise CancelledError('Cancelled by user')
            if failure == 'unexpected':
                raise RuntimeError('Unexpected catalog failure')
            raise PermissionError('Catalog is no longer readable')
        return read(path, checksum, cancel)

    def fail_journal(journal, collection, index, record):
        if failure == 'journal' and collection == 'files' and record['status'] == 'failed':
            raise OSError('Catalog failure could not be journaled')
        return append(journal, collection, index, record)

    monkeypatch.setattr(backup, '_read_conversion_source', fail_catalog)
    monkeypatch.setattr(backup._ManifestJournal, 'append', fail_journal)
    result = backup.run_backup(plan, tmp_path / 'output', archival_mode=False,
                               preserve_yamaha_catalogs=True)

    assert result.status == ('cancelled' if failure == 'cancel' else 'incomplete')
    assert not _prepared_songs(result)
    assert (result.folder / '.incomplete').exists()
    if failure == 'cancel':
        assert not result.errors
        assert all(record['status'] == 'referenced' for record in _manifest(result)['files'])
    else:
        assert any(('Unexpected catalog failure' if failure == 'unexpected'
                    else 'Catalog failure could not be journaled') in error
                   for error in result.errors)
