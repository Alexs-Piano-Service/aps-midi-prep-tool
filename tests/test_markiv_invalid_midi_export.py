"""A malformed MIDI must not abort an otherwise playable Mark IV library."""

import json

import mido
import pytest

from aps_midi_prep_tool_app.audio_tools import decode_mp3, find_lame_command
from aps_midi_prep_tool_app.disklavier_audio import encode_disklavier_wav
from aps_midi_prep_tool_app.eseq_converter import convert_midi_bytes_to_eseq_bytes
from aps_midi_prep_tool_app.markiv_backup import backup
from aps_midi_prep_tool_app.markiv_backup.library import scan_library
from test_markiv_playback import _invalid_key_mode
from test_markiv_usb_export import _audio, _midi, _snapshot, _write


@pytest.mark.parametrize('archive', (False, True))
@pytest.mark.parametrize('shared_companion', (False, True))
def test_invalid_key_modes_leave_other_pairs_solos_and_legacy_songs_exportable(tmp_path, archive, shared_companion):
    if not find_lame_command():
        pytest.skip('LAME is required for the real MIDI/MP3 export')
    source = tmp_path / 'source'
    album = 'songs/user/1/'
    bad_pair = _write(source, album + 'Broken pair.mid', _midi(90))
    bad_solo = _write(source, album + 'Broken solo.mid', _midi(92))
    _invalid_key_mode(bad_pair)
    _invalid_key_mode(bad_solo)
    _write(source, album + 'Good pair.mid', _midi(60))
    _audio(source / album / 'Good pair.wav')
    _write(source, album + 'Good solo.mid', _midi(64))
    _write(source, album + 'Good legacy.FIL', convert_midi_bytes_to_eseq_bytes(_midi(67)))
    # This audio contains a different piano performance. It must not replace
    # its malformed same-stem MIDI through the standalone encoded-audio path.
    bad_audio = source / album / 'Broken pair.wav'
    encode_disklavier_wav([(0.125, b'\x90\x5b\x4b'), (0.375, b'\x80\x5b\x00')],
                         source / album / 'Good pair.wav', bad_audio)
    source_before = _snapshot(source)
    selected = source
    if archive:
        archived = backup.run_backup(scan_library(source), tmp_path / 'archives')
        assert archived.status == 'complete', archived.errors
        selected = archived.folder
    selected_before = _snapshot(selected)

    plan = scan_library(selected)
    if shared_companion:
        next(item for item in plan.files if item.original_source == album + 'Broken pair.mid').metadata[
            'add_file'] = 'Good pair.wav'
    result = backup.run_backup(plan, tmp_path / 'prepared', archival_mode=False)

    assert (result.status, result.decoded, result.converted) == ('incomplete', 2, 1)
    manifest = json.loads((result.folder / backup.MANIFEST).read_text())
    assert len(result.errors) == 2
    assert all('2 flats and mode 255' in error for error in result.errors)
    for original in (album + 'Broken pair.mid', album + 'Broken solo.mid'):
        record = next(row for row in manifest['files'] if row['original_source'] == original)
        assert record['playback_prepare']['status'] == 'failed'
        assert any(record['source'] in error or original in error for error in result.errors)
    issue, = manifest['playback_issues']
    assert issue['code'] == 'invalid_midi' and issue['midi_source'] == album + 'Broken pair.mid'
    derivatives = manifest['derivatives']
    assert len(derivatives) == 4 and all(row['status'] == 'verified' for row in derivatives)
    assert all('Broken' not in row['destination'] for row in derivatives)
    notes = []
    for row in derivatives:
        if row['kind'] == 'MIDI':
            midi = mido.MidiFile(result.folder / row['destination'])
            notes.extend(message.note for track in midi.tracks for message in track
                         if message.type == 'note_on' and message.velocity)
    assert sorted(notes) == [60, 64, 67]
    mp3, = [result.folder / row['destination'] for row in derivatives if row['kind'] == 'MP3']
    assert mp3.with_suffix('.mid').is_file()
    decode_mp3(mp3, tmp_path / 'decoded.wav')
    assert (tmp_path / 'decoded.wav').stat().st_size > 44
    assert _snapshot(source) == source_before
    assert _snapshot(selected) == selected_before
    selected.rename(tmp_path / 'source-disconnected')
    assert backup.verify_backup(result.folder) == ['Backup is not complete (status: incomplete)']
