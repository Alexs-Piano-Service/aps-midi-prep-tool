"""USB preparation delivers complete albums without changing archival inputs."""

import hashlib
import io
import json
import os
from pathlib import Path
import threading
import wave

import mido
import numpy as np
import pytest

from aps_midi_prep_tool_app.audio_preparation import ENCODED_WAV, MIDI_MP3
from aps_midi_prep_tool_app.audio_tools import decode_mp3, find_lame_command
from aps_midi_prep_tool_app.eseq_converter import convert_midi_bytes_to_eseq_bytes
from aps_midi_prep_tool_app.markiv_backup import backup
from aps_midi_prep_tool_app.markiv_backup.library import scan_library
from aps_midi_prep_tool_app.smart_pianosoft import (
    build_smart_pianosoft_song_catalog, build_smart_pianosoft_song_record,
    parse_smart_pianosoft_disk_title, parse_smart_pianosoft_song_catalog,
    update_smart_pianosoft_disk_title,
)


def _midi(note=60):
    midi = mido.MidiFile(type=0, ticks_per_beat=1000)
    midi.tracks.append(mido.MidiTrack([
        mido.MetaMessage('set_tempo', tempo=1000000),
        mido.Message('note_on', note=note, velocity=75, time=125),
        mido.Message('note_off', note=note, time=250),
        mido.MetaMessage('end_of_track', time=625),
    ]))
    stream = io.BytesIO()
    midi.save(file=stream)
    return stream.getvalue()


def _write(root, relative, payload):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def _audio(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    frames = np.arange(44100)
    pcm = (np.sin(frames * 2 * np.pi * 220 / 44100) * 6000).astype('<i2')
    with wave.open(str(path), 'wb') as stream:
        stream.setparams((2, 2, 44100, len(pcm), 'NONE', 'not compressed'))
        stream.writeframes(np.column_stack((pcm, pcm)).tobytes())


def _snapshot(root):
    return {path.relative_to(root): path.read_bytes() for path in root.rglob('*') if path.is_file()}


def _manifest(result):
    return json.loads((result.folder / backup.MANIFEST).read_text())


def _notes(path):
    return [message.note for track in mido.MidiFile(path).tracks for message in track
            if message.type == 'note_on' and message.velocity]


def _input(source, tmp_path, archive):
    if archive:
        result = backup.run_backup(scan_library(source), tmp_path / 'archives')
        assert result.status == 'complete', result.errors
        return result.folder
    return source


def _playback_paths(result):
    return [Path(row['destination']) for row in _manifest(result)['derivatives']
            if row['kind'] in {'MIDI', 'MP3'} and row['status'] == 'verified']


def _assert_flat_albums(result, count):
    paths = _playback_paths(result)
    assert paths and all(len(path.parts) == 2 for path in paths)
    albums = {path.parent for path in paths}
    assert len(albums) == count
    assert len({str(album).casefold() for album in albums}) == count
    assert {path.relative_to(result.folder) for path in result.folder.iterdir()
            if path.is_dir()} == albums
    assert len({path.as_posix().casefold() for path in paths}) == len(paths)
    return paths


@pytest.mark.parametrize('archive', (False, True))
@pytest.mark.parametrize('archival_output', (False, True))
@pytest.mark.parametrize('midi_name,eseq_name', [('Solo.FIL', 'Legacy.mid'), ('Solo.wav', 'Legacy.mp3')])
def test_mismatched_performance_extensions_use_one_preparation_path(
        tmp_path, archive, archival_output, midi_name, eseq_name):
    source = tmp_path / 'source'
    solo = _midi(60)
    midi_source = f'songs/user/1/{midi_name}'
    eseq_source = f'songs/user/1/{eseq_name}'
    _write(source, midi_source, solo)
    _write(source, eseq_source, convert_midi_bytes_to_eseq_bytes(_midi(67)))
    selected = _input(source, tmp_path, archive)
    if archive:
        # Earlier APS archives recorded the kind from the filename.
        path = selected / backup.MANIFEST
        old = json.loads(path.read_text())
        for row in old['files']:
            row['kind'] = {'.FIL': 'E-SEQ', '.mid': 'MIDI', '.wav': 'WAV', '.mp3': 'MP3'}[
                Path(row['source']).suffix]
        path.write_text(json.dumps(old))
    before = _snapshot(selected)

    plan = scan_library(selected)
    assert {item.original_source: (item.kind, item.convertible_eseq) for item in plan.files} == {
        midi_source: ('MIDI', False), eseq_source: ('E-SEQ', True),
    }
    result = backup.run_backup(plan, tmp_path / 'output', archival_mode=archival_output,
                               convert_eseq=True, audio_output=MIDI_MP3)

    assert (result.status, result.decoded, result.converted) == ('complete', 1, 1), result.errors
    manifest = _manifest(result)
    assert len(manifest['derivatives']) == 2
    by_source = {row['source']: row for row in manifest['derivatives']}
    for item in plan.files:
        derivative = by_source[item.source]
        output = result.folder / derivative['destination']
        assert derivative['status'] == 'verified' and output.suffix == '.mid'
        if item.kind == 'MIDI':
            assert output.read_bytes() == solo
        else:
            assert _notes(output) == [67]
    assert _snapshot(selected) == before
    assert backup.verify_backup(result.folder) == []


@pytest.mark.parametrize('archive', (False, True))
def test_midi_with_audio_extension_still_pairs_with_companion(tmp_path, archive):
    if not find_lame_command():
        pytest.skip('LAME is required for real paired USB export')
    source = tmp_path / 'source'
    _write(source, 'songs/user/1/Song.mp3', _midi(64))
    _audio(source / 'songs/user/1/Song.wav')
    selected = _input(source, tmp_path, archive)

    result = backup.run_backup(scan_library(selected), tmp_path / 'usb', archival_mode=False)

    assert (result.status, result.decoded, result.converted) == ('complete', 1, 0), result.errors
    paths = _assert_flat_albums(result, 1)
    midi, = [path for path in paths if path.suffix == '.mid']
    assert _notes(result.folder / midi) == [64]
    assert set(paths) == {midi, midi.with_suffix('.mp3')}
    assert backup.verify_backup(result.folder) == []


def test_misnamed_truncated_performances_each_report_one_preparation_failure(tmp_path):
    source = tmp_path / 'source'
    _write(source, 'songs/user/1/Truncated.FIL', _midi()[:12])
    _write(source, 'songs/user/1/Broken.mid', convert_midi_bytes_to_eseq_bytes(_midi())[:15])
    _write(source, 'songs/user/1/Good.mid', _midi(64))
    result = backup.run_backup(scan_library(source), tmp_path / 'usb', archival_mode=False)

    assert result.status == 'incomplete' and len(result.errors) == 2
    assert any('Truncated.FIL' in error and 'Standalone MIDI' in error for error in result.errors)
    assert any('Broken.mid' in error and 'E-SEQ conversion' in error for error in result.errors)
    good, = _playback_paths(result)
    assert (result.folder / good).read_bytes() == _midi(64)
    assert backup.verify_backup(result.folder)


@pytest.mark.parametrize('archive', (False, True))
def test_root_imports_keep_separate_album_identity_through_backup_and_usb_export(tmp_path, archive):
    source = tmp_path / 'source'
    originals = {'Imported.mid': _midi(60), 'songs/user/1/Example.mid': _midi(67)}
    for name, payload in originals.items():
        _write(source, name, payload)
    before = _snapshot(source)
    selected = _input(source, tmp_path, archive)
    archived = _snapshot(selected)
    if archive:
        assert backup.verify_backup(selected) == []

    plan = scan_library(selected)

    assert plan.scan_errors == []
    albums = {album.metadata.get('original_source') or album.source: album for album in plan.albums}
    assert set(albums) == {'.', 'songs/user/1'}
    assert albums['.'].category == 'Imports'
    assert albums['songs/user/1'].category == 'User'
    for identity, name in (('.', 'Imported.mid'), ('songs/user/1', 'songs/user/1/Example.mid')):
        assert albums[identity].file_count == 1
        assert albums[identity].total_bytes == len(originals[name])
    assert {item.original_source for item in plan.files} == set(originals)

    result = backup.run_backup(plan, tmp_path / 'usb', archival_mode=False)

    assert result.status == 'complete', result.errors
    paths = _assert_flat_albums(result, 2)
    assert len(paths) == 2
    by_note = {tuple(_notes(result.folder / path)): path for path in paths}
    assert set(by_note) == {(60,), (67,)}
    assert by_note[(60,)].parent != by_note[(67,)].parent
    assert {(result.folder / path).read_bytes() for path in paths} == set(originals.values())
    assert backup.verify_backup(result.folder) == []
    assert _snapshot(source) == before
    assert _snapshot(selected) == archived


@pytest.mark.parametrize('archive', (False, True))
def test_usb_forces_playback_conversion_and_excludes_diagnostics_and_originals(tmp_path, archive):
    source = tmp_path / 'source'
    solo = _midi(60)
    _write(source, 'songs/user/1/Solo.mid', solo)
    _write(source, 'songs/user/1/Legacy.FIL', convert_midi_bytes_to_eseq_bytes(_midi(67)))
    _write(source, 'songs/user/1/notes.txt', b'Archive-only album asset')
    _write(source, 'songs/tool/catalog.bin', b'Original metadata evidence')
    _write(source, 'songs/diag/1/Diagnostic.mid', _midi(90))
    # Diagnostic audio must be omitted before requiring or invoking LAME.
    _write(source, 'songs/diag/1/Diagnostic.wav', b'Not playback audio')
    _write(source, 'songs/DiAg/2/Mixed-case diagnostic.mid', _midi(91))
    original_source = _snapshot(source)
    selected = _input(source, tmp_path, archive)
    original_input = _snapshot(selected)

    result = backup.run_backup(scan_library(selected), tmp_path / 'output',
                               archival_mode=False, convert_eseq=False,
                               audio_output=ENCODED_WAV, keep_originals=False)

    assert result.status == 'complete', result.errors
    assert result.folder.name.startswith('MarkIV-Prepared-')
    assert result.copied == 0 and result.converted == 1
    manifest = _manifest(result)
    assert manifest['options']['archival_mode'] is False
    assert manifest['options']['audio_output'] == MIDI_MP3
    assert manifest['options']['convert_eseq'] is True
    paths = _assert_flat_albums(result, 1)
    assert len(paths) == 2
    assert sorted(note for path in paths for note in _notes(result.folder / path)) == [60, 67]
    assert any((result.folder / path).read_bytes() == solo for path in paths)
    assert all(not (row.get('original_source') or row['source']).casefold().startswith('songs/diag/')
               for row in manifest['files'])
    assert not list(result.folder.rglob('*.FIL'))
    assert not list(result.folder.rglob('notes.txt'))
    assert not (result.folder / '_metadata').exists()
    assert _snapshot(source) == original_source
    assert _snapshot(selected) == original_input
    assert backup.verify_backup(result.folder) == []
    selected.rename(tmp_path / 'disconnected-input')
    assert backup.verify_backup(result.folder) == []
    output = result.folder / paths[0]
    damaged = bytearray(output.read_bytes())
    damaged[-1] ^= 1
    output.write_bytes(damaged)
    assert any('checksum' in error.lower() for error in backup.verify_backup(result.folder))


@pytest.mark.parametrize('archive', (False, True))
def test_usb_shares_album_and_collision_names_across_solo_pair_and_eseq(tmp_path, archive):
    if not find_lame_command():
        pytest.skip('LAME is required for real paired USB export')
    source = tmp_path / 'source'
    _write(source, 'songs/user/1/solo/song.mid', _midi(60))
    _write(source, 'songs/user/1/paired/SONG.mid', _midi(64))
    _audio(source / 'songs/user/1/paired/SONG.wav')
    _write(source, 'songs/user/1/legacy/Song.FIL', convert_midi_bytes_to_eseq_bytes(_midi(67)))
    selected = _input(source, tmp_path, archive)
    before = _snapshot(selected)

    result = backup.run_backup(scan_library(selected), tmp_path / 'output', archival_mode=False)

    assert result.status == 'complete', result.errors
    paths = _assert_flat_albums(result, 1)
    midis = [path for path in paths if path.suffix.lower() == '.mid']
    mp3, = [path for path in paths if path.suffix.lower() == '.mp3']
    assert len(midis) == 3 and result.converted == 1
    by_note = {tuple(_notes(result.folder / path)): path for path in midis}
    assert set(by_note) == {(60,), (64,), (67,)}
    assert by_note[(64,)].with_suffix('.mp3') == mp3
    assert (result.folder / by_note[(60,)]).read_bytes() == _midi(60)
    decoded = tmp_path / 'decoded.wav'
    decode_mp3(result.folder / mp3, decoded)
    with wave.open(str(decoded), 'rb') as stream:
        pcm = np.frombuffer(stream.readframes(stream.getnframes()), dtype='<i2')
    assert np.sqrt(np.mean(pcm.astype(float) ** 2)) > 1000
    assert _snapshot(selected) == before
    assert backup.verify_backup(result.folder) == []
    selected.rename(tmp_path / 'disconnected-input')
    assert backup.verify_backup(result.folder) == []


@pytest.mark.parametrize('archive', (False, True))
def test_usb_preserves_catalog_order_and_titles_without_database(tmp_path, archive):
    source = tmp_path / 'source'
    _write(source, 'songs/user/1/A.MID', _midi(60))
    _write(source, 'songs/user/1/B.MID', _midi(67))
    # APS writes an eight-line header. The catalog order differs from disk order.
    _write(source, 'songs/user/1/PSONG.MNG', build_smart_pianosoft_song_catalog(b'', [
        build_smart_pianosoft_song_record('B.MID', 'First Waltz'),
        build_smart_pianosoft_song_record('A.MID', 'Second Waltz'),
    ]))
    selected = _input(source, tmp_path, archive)

    result = backup.run_backup(scan_library(selected), tmp_path / 'output',
                               archival_mode=False, preserve_yamaha_catalogs=True)

    assert result.status == 'complete', result.errors
    catalog, = result.folder.rglob('PSONG.MNG')
    songs = parse_smart_pianosoft_song_catalog(catalog.read_bytes())
    assert [(song.title, _notes(catalog.parent / song.filename)) for song in songs] == [
        ('First Waltz', [67]), ('Second Waltz', [60]),
    ]
    assert backup.verify_backup(result.folder) == []


@pytest.mark.parametrize('archive', (False, True))
def test_usb_merges_nested_catalogs_without_crossing_same_name_song_records(tmp_path, archive):
    if not find_lame_command():
        pytest.skip('LAME is required for real cataloged USB export')
    source = tmp_path / 'source'
    _write(source, 'songs/user/1/PDISK.MNG',
           update_smart_pianosoft_disk_title(b'', 'Shared USB album'))
    expected = {}
    for subfolder, filename, title, note, opaque in (
        ('solo', 'Song.mid', 'Same long title - Solo', 60, b'SOLO'),
        ('paired', 'Song.mid', 'Same long title - Pair', 64, b'PAIR'),
        ('legacy', 'Song.FIL', 'Same long title - Legacy', 67, b'ESEQ'),
    ):
        album = f'songs/user/1/{subfolder}'
        payload = _midi(note)
        if filename.endswith('.FIL'):
            payload = convert_midi_bytes_to_eseq_bytes(payload)
        _write(source, f'{album}/{filename}', payload)
        record = bytearray(build_smart_pianosoft_song_record(filename, title))
        record[0x90:0x94] = opaque
        # Mark IV uses one long fourth header line, followed by fixed records.
        template = (b'PSONG   MNG   \r\nMAX000        \r\nFILE000       \r\n'
                    + b' ' * 78 + b'\r\n')
        _write(source, f'{album}/PSONG.MNG',
               build_smart_pianosoft_song_catalog(template, [bytes(record)]))
        _write(source, f'{album}/PDISK.MNG',
               update_smart_pianosoft_disk_title(b'', f'Nested {subfolder} album'))
        expected[title] = (note, opaque)
    _audio(source / 'songs/user/1/paired/Song.wav')
    selected = _input(source, tmp_path, archive)
    before = _snapshot(selected)

    result = backup.run_backup(scan_library(selected), tmp_path / 'output',
                               archival_mode=False, preserve_yamaha_catalogs=True)

    assert result.status == 'complete', result.errors
    paths = _assert_flat_albums(result, 1)
    assert len(paths) == 4
    assert all(len(path.stem) <= 8 for path in paths)
    parent = result.folder / paths[0].parent
    catalogs = [row for row in _manifest(result)['derivatives'] if row['kind'] == 'Yamaha catalog']
    assert {Path(row['destination']).name for row in catalogs} == {'PDISK.MNG', 'PSONG.MNG'}
    assert len(catalogs) == 2 and all(row['status'] == 'verified' for row in catalogs)
    assert parse_smart_pianosoft_disk_title((parent / 'PDISK.MNG').read_bytes()) == 'Shared USB album'
    songs = parse_smart_pianosoft_song_catalog((parent / 'PSONG.MNG').read_bytes())
    assert len(songs) == 3 and {song.title for song in songs} == set(expected)
    assert {song.filename for song in songs} == {path.name for path in paths if path.suffix == '.mid'}
    for song in songs:
        note, opaque = expected[song.title]
        assert _notes(parent / song.filename) == [note]
        assert song.raw_record[0x90:0x94] == opaque
        if note == 64:
            assert (parent / song.filename).with_suffix('.mp3').is_file()
    assert _snapshot(selected) == before
    assert backup.verify_backup(result.folder) == []


def test_usb_keeps_retired_eseq_archive_replacements_in_their_original_album(tmp_path):
    source = tmp_path / 'source'
    _write(source, 'songs/user/1/Solo.mid', _midi(60))
    _write(source, 'songs/user/1/Legacy.FIL', convert_midi_bytes_to_eseq_bytes(_midi(67)))
    records = []
    expected = {'Solo source title': (60, b'SOLO'), 'Legacy source title': (67, b'ESEQ')}
    for filename, title in (('Solo.mid', 'Solo source title'), ('Legacy.FIL', 'Legacy source title')):
        record = bytearray(build_smart_pianosoft_song_record(filename, title))
        record[0x90:0x94] = expected[title][1]
        records.append(bytes(record))
    template = (b'PSONG   MNG   \r\nMAX000        \r\nFILE000       \r\n'
                + b' ' * 78 + b'\r\n')
    _write(source, 'songs/user/1/PSONG.MNG', build_smart_pianosoft_song_catalog(template, records))
    _write(source, 'songs/user/1/PDISK.MNG',
           update_smart_pianosoft_disk_title(b'', 'Original album'))
    archive = backup.run_backup(scan_library(source), tmp_path / 'archives',
                                convert_eseq=True, keep_originals=False,
                                generate_yamaha_catalogs=True)
    assert archive.status == 'complete', archive.errors
    plan = scan_library(archive.folder)
    assert len({Path(item.source).parent for item in plan.files}) == 2
    before = _snapshot(archive.folder)

    result = backup.run_backup(plan, tmp_path / 'output', archival_mode=False,
                               preserve_yamaha_catalogs=True)

    assert result.status == 'complete', result.errors
    paths = _assert_flat_albums(result, 1)
    assert len(paths) == 2
    assert sorted(note for path in paths for note in _notes(result.folder / path)) == [60, 67]
    parent = result.folder / paths[0].parent
    songs = parse_smart_pianosoft_song_catalog((parent / 'PSONG.MNG').read_bytes())
    assert len(songs) == 2 and {song.title for song in songs} == set(expected)
    for song in songs:
        note, opaque = expected[song.title]
        assert _notes(parent / song.filename) == [note]
        assert song.raw_record[0x90:0x94] == opaque
    assert parse_smart_pianosoft_disk_title((parent / 'PDISK.MNG').read_bytes()) == 'Original album'
    assert _snapshot(archive.folder) == before
    assert backup.verify_backup(result.folder) == []


def test_usb_failed_eseq_pair_does_not_fall_back_to_unaccompanied_midi(tmp_path, monkeypatch):
    if not find_lame_command():
        pytest.skip('LAME is required for paired USB preparation')
    source = tmp_path / 'source'
    _write(source, 'songs/user/1/Song.FIL', convert_midi_bytes_to_eseq_bytes(_midi(64)))
    _audio(source / 'songs/user/1/Song.wav')
    before = _snapshot(source)
    attempts = []

    def fail_export(events, audio_path, output_stem, **kwargs):
        attempts.append(Path(output_stem))
        raise OSError('Injected paired export failure')

    monkeypatch.setattr('aps_midi_prep_tool_app.paired_audio.export_midi_mp3', fail_export)
    result = backup.run_backup(scan_library(source), tmp_path / 'output', archival_mode=False)

    assert len(attempts) == 1
    assert result.status == 'incomplete' and result.converted == 0
    assert any('Injected paired export failure' in error for error in result.errors)
    assert not _playback_paths(result)
    assert not list(result.folder.rglob('*.mid'))
    assert not list(result.folder.rglob('*.mp3'))
    assert not list(result.folder.rglob('*.partial'))
    assert _snapshot(source) == before


def test_usb_assigns_unique_album_names_across_categories_and_unique_output_roots(tmp_path):
    source = tmp_path / 'source'
    for category, title, note in (('user', 'Shared Album', 60), ('demo', 'shared album', 64)):
        _write(source, f'songs/{category}/1/Song.mid', _midi(note))
        _write(source, f'songs/{category}/1/PDISK.MNG',
               update_smart_pianosoft_disk_title(b'', title))
    plan = scan_library(source)
    assert {album.name for album in plan.albums} == {'Shared Album', 'shared album'}
    first = backup.run_backup(plan, tmp_path / 'output', archival_mode=False, random_suffixes=False)
    assert first.status == 'complete', first.errors
    paths = _assert_flat_albums(first, 2)
    assert sorted(note for path in paths for note in _notes(first.folder / path)) == [60, 64]
    contents = _snapshot(first.folder)
    second = backup.run_backup(plan, tmp_path / 'output', archival_mode=False, random_suffixes=False)
    assert second.status == 'complete', second.errors
    assert first.folder != second.folder
    assert first.folder.name.startswith('MarkIV-Prepared-')
    assert second.folder.name.startswith('MarkIV-Prepared-')
    _assert_flat_albums(second, 2)
    assert _snapshot(first.folder) == contents
    assert backup.verify_backup(first.folder) == backup.verify_backup(second.folder) == []


@pytest.mark.parametrize('archive', (False, True))
def test_usb_rejects_source_changed_since_scan_without_publishing_it(tmp_path, archive):
    source = tmp_path / 'source'
    _write(source, 'songs/user/1/Song.mid', _midi(60))
    selected = _input(source, tmp_path, archive)
    plan = scan_library(selected)
    item, = [item for item in plan.files if item.kind == 'MIDI']
    original = selected / item.source
    modified = _midi(64)
    assert len(modified) == item.size
    original.write_bytes(modified)
    # Make the scan-generation change deterministic even on coarse filesystems.
    os.utime(original, ns=(item.mtime_ns + 2_000_000_000, item.mtime_ns + 2_000_000_000))

    result = backup.run_backup(plan, tmp_path / 'output', archival_mode=False)

    assert result.status == 'incomplete'
    assert result.errors
    assert not _playback_paths(result)
    assert (result.folder / '.incomplete').exists()
    assert original.read_bytes() == modified
    assert backup.verify_backup(result.folder)


@pytest.mark.parametrize('eseq', (False, True))
def test_usb_rechecks_sources_changed_after_verification_before_preparation(tmp_path, eseq):
    source = tmp_path / 'source'
    payload = convert_midi_bytes_to_eseq_bytes(_midi(60)) if eseq else _midi(60)
    modified = convert_midi_bytes_to_eseq_bytes(_midi(64)) if eseq else _midi(64)
    original = _write(source, f'songs/user/1/Song.{"FIL" if eseq else "mid"}', payload)
    changed = False

    def progress(event):
        nonlocal changed
        if event['event'] == 'audio_prepare' and not changed:
            original.write_bytes(modified)
            changed = True

    result = backup.run_backup(scan_library(source), tmp_path / 'output',
                               archival_mode=False, progress=progress)

    assert changed and result.status == 'incomplete'
    assert any('checksum' in error.lower() for error in result.errors)
    assert not _playback_paths(result)
    assert original.read_bytes() == modified


def test_usb_cancellation_keeps_completed_song_and_records_incomplete_run(tmp_path):
    source = tmp_path / 'source'
    _write(source, 'songs/user/1/First.mid', _midi(60))
    _write(source, 'songs/user/1/Second.mid', _midi(64))
    before = _snapshot(source)
    cancel = threading.Event()

    def progress(event):
        if event.get('phase') == 'solo' and event.get('songs_completed') == 1:
            cancel.set()

    result = backup.run_backup(scan_library(source), tmp_path / 'output',
                               archival_mode=False, progress=progress, cancel=cancel)

    assert result.status == 'cancelled'
    manifest = _manifest(result)
    assert manifest['status'] == 'cancelled'
    assert (result.folder / '.incomplete').exists()
    derivative, = [row for row in manifest['derivatives'] if row['status'] == 'verified']
    output = result.folder / derivative['destination']
    assert _notes(output) == [60]
    assert hashlib.sha256(output.read_bytes()).hexdigest() == derivative['sha256']
    _assert_flat_albums(result, 1)
    assert not list(result.folder.rglob('*.partial'))
    assert not list(result.folder.rglob('.playback-*'))
    assert _snapshot(source) == before
    assert any('not complete' in error for error in backup.verify_backup(result.folder))
