"""USB playback consolidates proven Demo/PianoSoft mirrors, never titles alone."""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import threading

import pytest

from aps_midi_prep_tool_app.audio_tools import find_lame_command
from aps_midi_prep_tool_app.eseq_converter import convert_midi_bytes_to_eseq_bytes
from aps_midi_prep_tool_app.markiv_backup import backup, playback
from aps_midi_prep_tool_app.markiv_backup.deduplication import find_mirrored_albums
from aps_midi_prep_tool_app.markiv_backup.library import CancelledError, scan_library
from aps_midi_prep_tool_app.markiv_backup.metadata import MetadataCatalog
from aps_midi_prep_tool_app.smart_pianosoft import (
    build_smart_pianosoft_song_catalog, build_smart_pianosoft_song_record,
    parse_smart_pianosoft_song_catalog, update_smart_pianosoft_disk_title,
)
from test_markiv_usb_export import _audio, _midi, _snapshot, _write


def _record(source, payload=b'MIDI', *, kind='MIDI', **metadata):
    return {'source': source, 'original_source': source, 'destination': source,
            'kind': kind, 'size': len(payload), 'sha256': hashlib.sha256(payload).hexdigest(),
            'status': 'referenced', 'metadata': {'title': 'Song', 'track_number': 1, **metadata}}


@pytest.fixture
def mirror():
    albums = [{'name': 'Same Album', 'source': f'songs/{collection}/1',
               'destination': f'{collection}/Same Album', 'metadata': {}}
              for collection in ('demo', 'pianosoft')]
    records = [_record(f'songs/{collection}/1/SONG.MID', category=collection,
                       length=index, metadata_source='Database' if index else 'Sidecar')
               for index, collection in enumerate(('demo', 'pianosoft'))]
    records += [_record('songs/demo/1/PDISK.MNG', b'disk catalog', kind='Album asset'),
                _record('songs/demo/1/PSONG.MNG', b'song catalog', kind='Album asset')]
    return albums, records


def test_verified_media_mirror_prefers_demo_catalogs_and_retains_input_records(mirror):
    albums, records = mirror
    before = deepcopy(mirror)
    assert find_mirrored_albums(albums, records) == [{
        'album': 'pianosoft/Same Album', 'canonical_album': 'demo/Same Album',
        'sources': {'songs/pianosoft/1/SONG.MID': 'songs/demo/1/SONG.MID'},
    }]
    assert mirror == before


@pytest.mark.parametrize('difference', [
    'bytes', 'size', 'kind', 'title', 'order', 'type', 'companion', 'cd', 'source_title',
    'extra_support', 'missing_song', 'failed', 'pending', 'missing_hash',
    'case_ambiguity', 'album_name', 'album_id', 'album_metadata', 'ambiguous_album',
    'unique_alias_catalog', 'changed_catalog',
])
def test_unproven_or_distinct_albums_are_never_consolidated(mirror, difference):
    albums, records = mirror
    duplicate = records[1]
    if difference == 'bytes':
        duplicate['sha256'] = hashlib.sha256(b'EDIT').hexdigest()
    elif difference in {'size', 'kind'}:
        duplicate[difference] = 7 if difference == 'size' else 'E-SEQ'
    elif difference in {'title', 'order', 'type', 'companion', 'cd', 'source_title'}:
        field, value = {'title': ('title', 'Edited song'), 'order': ('track_number', 2),
                        'type': ('type', 'SPS'), 'companion': ('add_file', 'EXTRA.WAV'),
                        'cd': ('cd_id', 'different disc'),
                        'source_title': ('metadata_source', 'Original filename')}[difference]
        duplicate['metadata'][field] = value
    elif difference == 'extra_support':
        records.append(_record('songs/pianosoft/1/UNKNOWN.BIN', b'unique support', kind='Album asset'))
    elif difference == 'missing_song':
        records.append(_record('songs/demo/1/SECOND.MID', b'second performance'))
    elif difference in {'failed', 'pending'}:
        duplicate['status'] = difference
    elif difference == 'missing_hash':
        duplicate.pop('sha256')
    elif difference == 'case_ambiguity':
        records.append(_record('songs/pianosoft/1/song.mid'))
    elif difference == 'album_name':
        albums[1]['name'] = 'Other Album'
    elif difference == 'album_id':
        albums[1]['source'] = 'songs/pianosoft/2'
        duplicate['original_source'] = 'songs/pianosoft/2/SONG.MID'
    elif difference == 'album_metadata':
        albums[1]['metadata']['subtitle'] = 'Edited album description'
    elif difference == 'ambiguous_album':
        albums.append(deepcopy(albums[1]))
    elif difference == 'unique_alias_catalog':
        records.pop()  # Only PianoSoft now has PSONG.MNG.
        records.append(_record('songs/pianosoft/1/PSONG.MNG', b'song catalog', kind='Album asset'))
    elif difference == 'changed_catalog':
        records.append(_record('songs/pianosoft/1/PSONG.MNG', b'edited song catalog', kind='Album asset'))
    assert find_mirrored_albums(albums, records) == []


@pytest.mark.parametrize('source', ['songs/demo/1/MISSING.MID', 'songs/pianosoft/1/MISSING.MID', None])
def test_scan_errors_prevent_incomplete_inventory_from_looking_identical(mirror, source):
    albums, records = mirror
    assert find_mirrored_albums(albums, records, scan_errors=['Could not read input'],
                                scan_error_sources={'Could not read input': source} if source else {}) == []


@pytest.mark.parametrize('field', ['midi_path', 'wave_path', 'cdtoc'])
def test_sync_link_involvement_keeps_album_receiver_context_separate(mirror, field):
    albums, records = mirror
    value = '/home/songs/pianosoft/1/SONG.MID'
    if field == 'cdtoc':
        value = 'recorded-disc'
        records[0]['metadata']['cd_id'] = records[1]['metadata']['cd_id'] = value
    assert find_mirrored_albums(albums, records, sync_links=[{field: value}]) == []


def test_malformed_sync_reference_declines_deduplication_without_aborting_export(mirror):
    assert find_mirrored_albums(*mirror, sync_links=[{'midi_path': 'songs/demo/1/bad\x00.mid'}]) == []


@pytest.mark.parametrize('malformed', ['source_identity', 'duplicate_source', 'disc_identity'])
def test_ambiguous_record_identity_is_not_used_as_duplicate_evidence(mirror, malformed):
    albums, records = mirror
    if malformed == 'source_identity':
        records[1]['original_source'] = 'songs/pianosoft/1/bad\x00.mid'
    elif malformed == 'duplicate_source':
        records[1]['source'] = records[0]['source']
    else:
        records[0]['metadata']['cd_id'] = records[1]['metadata']['cd_id'] = ['ambiguous disc']
    assert find_mirrored_albums(albums, records) == []


def test_archived_source_identities_and_shared_catalog_provenance(mirror):
    albums, records = mirror
    records.append(_record('songs/pianosoft/1/PSONG.MNG', b'song catalog', kind='Album asset'))
    for album in albums:
        album['metadata']['original_source'] = album['source']
        album['source'] = album['destination']
    for record in records:
        record['source'] = 'Archive/' + record['source']
    alias, = find_mirrored_albums(albums, records)
    assert alias['sources'] == {
        'Archive/songs/pianosoft/1/SONG.MID': 'Archive/songs/demo/1/SONG.MID',
        'Archive/songs/pianosoft/1/PSONG.MNG': 'Archive/songs/demo/1/PSONG.MNG',
    }


def test_duplicate_comparison_remains_cancellable(mirror):
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(CancelledError):
        find_mirrored_albums(*mirror, cancel=cancel)


def _mirrored_source(tmp_path, monkeypatch):
    source = tmp_path / 'source'
    demo = source / 'songs/demo/1'
    _write(source, 'songs/demo/1/SOLO.MID', _midi(60))
    _write(source, 'songs/demo/1/PAIR.MID', _midi(64))
    _audio(demo / 'PAIR.WAV')
    _write(source, 'songs/demo/1/LEGACY.FIL', convert_midi_bytes_to_eseq_bytes(_midi(67)))
    _write(source, 'songs/demo/1/notes.txt', b'Matching supporting asset')
    for path in demo.iterdir():
        _write(source, 'songs/pianosoft/1/' + path.name, path.read_bytes())
    catalog = MetadataCatalog()
    titles = {'SOLO': 'Solo performance', 'PAIR': 'Accompanied performance', 'LEGACY': 'Legacy performance'}
    for collection in ('demo', 'pianosoft'):
        prefix = f'songs/{collection}/1'
        catalog.albums[prefix] = {'title': 'Mirrored Album', 'metadata_source': 'postgresql-7.3'}
        for path in (source / prefix).iterdir():
            if path.stem in titles:
                catalog.tracks[prefix + '/' + path.name] = {
                    'title': titles[path.stem], 'track_number': list(titles).index(path.stem) + 1,
                    'metadata_source': 'postgresql-7.3',
                }
    _write(source, 'songs/demo/1/PDISK.MNG', update_smart_pianosoft_disk_title(b'', 'Mirrored Album'))
    _write(source, 'songs/demo/1/PSONG.MNG', build_smart_pianosoft_song_catalog(b'', [
        build_smart_pianosoft_song_record(name, titles[Path(name).stem])
        for name in ('SOLO.MID', 'PAIR.MID', 'LEGACY.FIL')
    ]))
    monkeypatch.setattr('aps_midi_prep_tool_app.markiv_backup.metadata.load_metadata', lambda _source: catalog)
    return source


@pytest.mark.parametrize('archive', [False, True])
def test_usb_exports_mirror_once_with_demo_catalogs_and_all_original_provenance(tmp_path, monkeypatch, archive):
    if not find_lame_command():
        pytest.skip('LAME is required for the real paired USB export')
    source = _mirrored_source(tmp_path, monkeypatch)
    originals = _snapshot(source)
    selected = source
    if archive:
        original_backup = backup.run_backup(scan_library(source), tmp_path / 'archives')
        assert original_backup.status == 'complete', original_backup.errors
        selected = original_backup.folder
        original_manifest = json.loads((selected / backup.MANIFEST).read_text())
        assert 'duplicate_albums' not in original_manifest
        assert len(original_manifest['files']) == len(originals)
    selected_originals = _snapshot(selected)
    plan = scan_library(selected)
    calls = []
    prepare_pair = playback.prepare_pair

    def prepare_once(pair, *args, **kwargs):
        calls.append(pair.midi.original_source)
        return prepare_pair(pair, *args, **kwargs)

    monkeypatch.setattr(playback, 'prepare_pair', prepare_once)
    events = []
    result = backup.run_backup(plan, tmp_path / 'prepared', archival_mode=False,
                               preserve_yamaha_catalogs=True, progress=events.append)

    assert (result.status, result.decoded, result.converted, result.audio_skipped) == ('complete', 2, 1, 0)
    assert calls == ['songs/demo/1/PAIR.MID']
    manifest = json.loads((result.folder / backup.MANIFEST).read_text())
    alias, = manifest['duplicate_albums']
    albums = {album['destination']: album for album in manifest['albums']}
    canonical = albums[alias['canonical_album']]
    duplicate = albums[alias['album']]
    assert duplicate['duplicate_of'] == canonical['destination']
    assert duplicate['playback_destination'] == canonical['playback_destination']
    output = result.folder / canonical['playback_destination']
    assert [path for path in result.folder.iterdir() if path.is_dir()] == [output]
    assert {path.suffix.lower() for path in output.iterdir()} == {'.mid', '.mp3', '.mng'}
    songs = parse_smart_pianosoft_song_catalog((output / 'PSONG.MNG').read_bytes())
    assert len(songs) == 3
    assert all((output / song.filename).is_file() for song in songs)
    assert (output / 'PDISK.MNG').is_file()
    assert len(manifest['files']) == len(plan.files)
    assert [record['source'] for record in manifest['files']] == [item.source for item in plan.files]
    for record in manifest['files']:
        assert record['status'] == 'referenced' and record['sha256']
        if record['source'] in alias['sources']:
            assert record['playback_duplicate_of'] == alias['sources'][record['source']]
            assert 'playback_prepare' not in record
    assert not any(record['source'] in alias['sources'] for record in manifest['derivatives'])
    assert all(event['song_total'] == 3 for event in events if event.get('phase') == 'matching' and event['song_total'])
    assert _snapshot(source) == originals
    assert _snapshot(selected) == selected_originals
    assert backup.verify_backup(result.folder) == []


def test_archival_export_keeps_both_mirrors_and_playback_copies(tmp_path, monkeypatch):
    if not find_lame_command():
        pytest.skip('LAME is required for the real paired export')
    source = _mirrored_source(tmp_path, monkeypatch)
    originals = _snapshot(source)
    result = backup.run_backup(scan_library(source), tmp_path / 'archive', archival_mode=True,
                               audio_output='midi_mp3', convert_eseq=True, preserve_yamaha_catalogs=True)
    assert (result.status, result.decoded, result.converted) == ('complete', 4, 2)
    manifest = json.loads((result.folder / backup.MANIFEST).read_text())
    assert 'duplicate_albums' not in manifest
    assert all('playback_duplicate_of' not in record for record in manifest['files'])
    assert all((result.folder / record['destination']).read_bytes() == originals[Path(record['original_source'])]
               for record in manifest['files'])
    assert backup.verify_backup(result.folder) == []


def test_cancellation_after_deduplication_retains_durable_source_aliases(tmp_path, monkeypatch):
    if not find_lame_command():
        pytest.skip('LAME is required for paired USB preparation')
    source = _mirrored_source(tmp_path, monkeypatch)
    before = _snapshot(source)
    cancel = threading.Event()

    def stop_before_rendering(event):
        if event.get('phase') == 'matching':
            cancel.set()

    result = backup.run_backup(scan_library(source), tmp_path / 'prepared', archival_mode=False,
                               preserve_yamaha_catalogs=True, cancel=cancel, progress=stop_before_rendering)
    assert result.status == 'cancelled'
    manifest = backup._load_manifest(result.folder)
    alias, = manifest['duplicate_albums']
    assert not manifest['derivatives']
    assert all(record['status'] == 'referenced' for record in manifest['files'])
    assert {record['source']: record['playback_duplicate_of'] for record in manifest['files']
            if 'playback_duplicate_of' in record} == alias['sources']
    assert _snapshot(source) == before
