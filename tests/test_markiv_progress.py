"""Mark IV progress identifies songs independently of accompaniment candidates."""

from pathlib import PurePosixPath

import pytest

from aps_midi_prep_tool_app.audio_tools import find_lame_command
from aps_midi_prep_tool_app.eseq_converter import convert_midi_bytes_to_eseq_bytes
from aps_midi_prep_tool_app.markiv_backup import backup, playback
from aps_midi_prep_tool_app.markiv_backup.library import Album, BackupPlan, PlannedFile, scan_library
from aps_midi_prep_tool_app.markiv_backup.progress import ProgressContext
from aps_midi_prep_tool_app.smart_pianosoft_sync import FingerprintMismatch
from test_markiv_playback import _audio as _plan_audio, _invalid_key_mode, _midi as _plan_midi, _plan
from test_markiv_usb_export import _audio, _midi, _write


def test_context_uses_album_destination_and_longest_prefix_for_archived_sources(tmp_path):
    plan = BackupPlan(tmp_path, [], [
        Album('Repeated title', 'User', 1, 0, 'User/Repeated title', 'songs/user/1'),
        Album('Repeated title', 'PianoSoft', 1, 0, 'PianoSoft/Repeated title', 'songs/pianosoft/2'),
        Album('Nested album', 'User', 1, 0, 'User/Repeated title/Nested', 'songs/user/3'),
    ], [], 0)
    context = ProgressContext(plan)
    for destination, expected in [
        ('User/Repeated title/song.mid', 'Repeated title'),
        ('PianoSoft/Repeated title/song.mid', 'Repeated title'),
        ('User/Repeated title/Nested/song.mid', 'Nested album'),
        ('User/Repeated title extended/song.mid', ''),
    ]:
        item = PlannedFile('Archive/renamed.mid', destination, 0, 'MIDI',
                           {'title': '  Catalog song title  '}, original_source='songs/user/1/original.mid')
        event = context.song(item, 'solo', 2, 4, 1)
        assert event['album_name'] == expected
        assert event['song_name'] == 'Catalog song title'
        assert event['file_name'] == 'original.mid'
    item.metadata['title'] = '   '
    assert context.song(item, 'solo', 2, 4, 1)['song_name'] == 'original.mid'


def test_matching_counts_midi_songs_across_albums_separately_from_audio_checks(tmp_path, monkeypatch):
    midis = [_plan_midi(tmp_path, f'songs/user/{number}/Song.mid', cd_track=3,
                        title=f'Song {number}') for number in (1, 2)]
    recordings = [_plan_audio(tmp_path, f'songs/audio/{number}/Recording.wav') for number in (1, 2, 3)]
    plan = _plan(tmp_path, *midis, *recordings)
    plan.albums = [Album(f'Album {number}', 'User', 1, 0, f'songs/user/{number}') for number in (1, 2)]
    events = []

    def mismatch(*_args, **_kwargs):
        raise FingerprintMismatch('Different recording')

    monkeypatch.setattr(playback, '_synchronize_candidate', mismatch)
    resolution = playback.resolve_playback_pairs(plan, progress=events.append)

    assert len(resolution.issues) == 2
    starts = [event for event in events if 'candidate_index' not in event]
    assert [(event['song_index'], event['songs_completed']) for event in starts] == [(1, 0), (2, 1), (2, 2)]
    assert all(event['song_total'] == 2 and event['phase'] == 'matching' for event in events)
    for number in (1, 2):
        checks = [event for event in events if event['song_index'] == number and 'candidate_index' in event]
        assert [event['candidate_index'] for event in checks] == [1, 2, 3, 3]
        assert all(event['candidate_total'] == 3 and event['songs_completed'] == number - 1 for event in checks)
        assert all(event['album_name'] == f'Album {number}' and event['song_name'] == f'Song {number}'
                   for event in checks)


@pytest.mark.parametrize('archive', (False, True))
def test_export_phases_count_song_attempts_and_name_albums_across_failures(tmp_path, archive, monkeypatch):
    if not find_lame_command():
        pytest.skip('LAME is required for the real paired export')
    source = tmp_path / 'source'
    bad_solo = _write(source, 'songs/user/1/Bad solo.mid', _midi())
    _invalid_key_mode(bad_solo)
    _write(source, 'songs/user/2/Good solo.mid', _midi(62))
    _write(source, 'songs/user/1/Pair.mid', _midi(64))
    _audio(source / 'songs/user/1/Pair.wav')
    _audio(source / 'songs/user/2/Ordinary.wav')
    for number, name in ((1, 'Bad legacy'), (2, 'Good legacy')):
        _write(source, f'songs/user/{number}/{name}.FIL', convert_midi_bytes_to_eseq_bytes(_midi(66)))
    if archive:
        archived = backup.run_backup(scan_library(source), tmp_path / 'archive')
        assert archived.status == 'complete'
        source = archived.folder
    plan = scan_library(source)
    albums = {album.destination: album.name for album in plan.albums}
    expected_albums = {
        PurePosixPath(item.original_source or item.source).name: next(
            name for destination, name in albums.items()
            if PurePosixPath(item.destination).is_relative_to(destination))
        for item in plan.files
    }
    convert = backup.convert_eseq_bytes_to_midi_bytes

    def fail_one_legacy(data, *, filename, **kwargs):
        if 'Bad legacy' in filename:
            raise ValueError('Unsupported legacy data')
        return convert(data, filename=filename, **kwargs)

    monkeypatch.setattr(backup, 'convert_eseq_bytes_to_midi_bytes', fail_one_legacy)
    events = []
    result = backup.run_backup(plan, tmp_path / 'prepared', archival_mode=False, progress=events.append)

    assert (result.status, result.decoded, result.converted, result.audio_skipped) == ('incomplete', 2, 1, 1)
    for phase, total in [('paired', 2), ('solo', 2), ('conversion', 2)]:
        phase_events = [event for event in events if event.get('phase') == phase and event['event'] != 'error']
        assert [(event['song_index'], event['songs_completed']) for event in phase_events] == [
            (1, 0), (1, 1), (2, 1), (2, 2)]
        assert all(event['song_total'] == total for event in phase_events)
        assert all(event['album_name'] == expected_albums[event['file_name']] for event in phase_events)
        assert all(event['song_name'] for event in phase_events)
    sources = [event for event in events if event.get('phase') == 'source_verify']
    assert sources[-1]['files_completed'] == sources[-1]['file_total'] == len(plan.files)
    assert all('song_total' not in event for event in sources)


@pytest.mark.parametrize('archive', (False, True))
def test_source_progress_counts_missing_inputs_as_attempted_files(tmp_path, archive):
    source = tmp_path / 'source'
    missing = _write(source, 'songs/user/1/Missing.mid', _midi())
    _write(source, 'songs/user/2/Present.mid', _midi())
    plan = scan_library(source)
    missing.unlink()
    events = []
    result = backup.run_backup(plan, tmp_path / 'prepared', archival_mode=archive, progress=events.append)
    assert result.status == 'incomplete'
    phase = 'source_copy' if archive else 'source_verify'
    sources = [event for event in events if event.get('phase') == phase and event['event'] != 'error']
    assert sources[-1]['files_completed'] == sources[-1]['file_total'] == 2
    assert sources[-1]['completed'] == 1
    assert {event['file_index'] for event in sources} == {1, 2}
    assert all(event['album_name'] and 'song_total' not in event for event in sources)


def test_decode_progress_finishes_skipped_and_failed_recordings(tmp_path):
    source = tmp_path / 'source'
    _audio(source / 'songs/audio/1/Ordinary.wav')
    _write(source, 'songs/audio/2/Broken.wav', b'Broken audio')
    events = []
    result = backup.run_backup(scan_library(source), tmp_path / 'prepared', split_audio=True,
                               progress=events.append)
    assert (result.status, result.decoded, result.audio_skipped) == ('incomplete', 0, 1)
    decoding = [event for event in events if event.get('phase') == 'decode']
    assert {event['song_index'] for event in decoding} == {1, 2}
    assert all(event['song_total'] == 2 and event['album_name'] for event in decoding)
    assert decoding[-1]['songs_completed'] == 2
