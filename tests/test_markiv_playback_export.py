"""Both Mark IV playback formats preserve sources and use complete pairs."""

import io
import json
from pathlib import Path
import threading
import wave

import mido
import numpy as np
import pytest

from aps_midi_prep_tool_app.audio_preparation import ENCODED_WAV, MIDI_MP3
from aps_midi_prep_tool_app.audio_tools import find_lame_command
from aps_midi_prep_tool_app.disklavier_audio import encode_disklavier_wav, read_midi_events
from aps_midi_prep_tool_app.disklavier_audio_decode import decode_disklavier_audio
from aps_midi_prep_tool_app.eseq_converter import convert_midi_bytes_to_eseq_bytes
from aps_midi_prep_tool_app.markiv_backup import backup
from aps_midi_prep_tool_app.markiv_backup.library import scan_library
from aps_midi_prep_tool_app.smart_pianosoft import parse_smart_pianosoft_song_catalog


def _native_source(tmp_path, *, eseq=False, encoded=False):
    source = tmp_path / 'source'
    album = source / 'songs/user/1'
    album.mkdir(parents=True)
    midi = mido.MidiFile(type=0, ticks_per_beat=1000)
    midi.tracks.append(mido.MidiTrack([
        mido.MetaMessage('set_tempo', tempo=1000000),
        mido.Message('note_on', note=60, velocity=70, time=500),
        mido.Message('note_off', note=60, time=1000),
        mido.MetaMessage('end_of_track', time=1500),
    ]))
    data = io.BytesIO()
    midi.save(file=data)
    path = album / ('Song.FIL' if eseq else 'Song.mid')
    path.write_bytes(convert_midi_bytes_to_eseq_bytes(data.getvalue()) if eseq else data.getvalue())
    frames = np.arange(3 * 44100)
    pcm = np.column_stack((np.sin(frames * 2 * np.pi * 220 / 44100) * 6000,
                           np.sin(frames * 2 * np.pi * 330 / 44100) * 4000)).astype('<i2')
    audio = album / 'Song.wav'
    with wave.open(str(audio), 'wb') as stream:
        stream.setparams((2, 2, 44100, len(pcm), 'NONE', 'not compressed'))
        stream.writeframes(pcm.tobytes())
    if encoded:
        ready = tmp_path / 'encoded.wav'
        encode_disklavier_wav([(0.2, b'\x90\x43\x40'), (1.2, b'\x80\x43\x00')], audio, ready)
        audio.write_bytes(ready.read_bytes())
    return source


def _require_lame(output):
    if output == MIDI_MP3 and not find_lame_command():
        pytest.skip('LAME is required for real paired export')


def _manifest(result):
    return json.loads((result.folder / 'manifest.json').read_text())


@pytest.mark.parametrize('output', [MIDI_MP3, ENCODED_WAV])
@pytest.mark.parametrize('archive', [False, True])
def test_native_pair_exports_both_formats_from_drive_or_existing_archive(tmp_path, output, archive):
    _require_lame(output)
    source = _native_source(tmp_path)
    if archive:
        source = backup.run_backup(scan_library(source), tmp_path / 'archives').folder
    originals = {path: path.read_bytes() for path in source.rglob('*') if path.is_file()}
    result = backup.run_backup(scan_library(source), tmp_path / 'output', audio_output=output)
    assert (result.status, result.decoded, result.audio_skipped) == ('complete', 1, 0), result.errors
    manifest = _manifest(result)
    assert manifest['options']['audio_output'] == output
    derivatives = manifest['derivatives']
    assert [row['kind'] for row in derivatives] == (['MIDI', 'MP3'] if output == MIDI_MP3 else ['WAV'])
    if output == MIDI_MP3:
        midi = result.folder / derivatives[0]['destination']
        assert midi.with_suffix('.mp3') == result.folder / derivatives[1]['destination']
        events = read_midi_events(midi)
        note = next((t, data) for t, data in events if data[0] == 0x90)
        assert note == (0.5, b'\x90\x3c\x46')
    else:
        decoded = decode_disklavier_audio(result.folder / derivatives[0]['destination'], tmp_path / 'decoded.wav')
        note = next(event for event in decoded.events if event.data[0] == 0x90)
        assert note.time_seconds == pytest.approx(1.0, abs=1/3150)
        assert note.data == b'\x90\x3c\x46'
    assert backup.verify_backup(result.folder) == []
    assert all(path.read_bytes() == content for path, content in originals.items())
    if archive:
        assert result.copied == 0
        assert result.folder.name.startswith('MarkIV-Prepared-')
        assert all(row['status'] == 'referenced' for row in manifest['files'])
        assert not (result.folder / 'User').exists()


def test_preparation_uses_verified_copies_after_drive_disappears(tmp_path):
    source = _native_source(tmp_path)
    plan = scan_library(source)
    disconnected = tmp_path / 'disconnected'

    def progress(event):
        if event['event'] == 'progress' and event.get('completed') == len(plan.files) and source.exists():
            source.rename(disconnected)

    result = backup.run_backup(plan, tmp_path / 'output', audio_output=ENCODED_WAV, progress=progress)
    assert not source.exists()
    assert result.status == 'complete' and result.decoded == 1, result.errors
    assert backup.verify_backup(result.folder) == []


def test_eseq_pair_is_prepared_before_optional_original_retirement(tmp_path):
    source = _native_source(tmp_path, eseq=True)
    result = backup.run_backup(scan_library(source), tmp_path / 'output',
                               audio_output=ENCODED_WAV, convert_eseq=True, keep_originals=False)
    assert (result.status, result.converted, result.decoded) == ('complete', 1, 1), result.errors
    manifest = _manifest(result)
    assert next(row for row in manifest['files'] if row['kind'] == 'E-SEQ')['status'] == 'replaced'
    assert backup.verify_backup(result.folder) == []


def test_known_pair_uses_its_midi_while_cleaning_embedded_audio_control(tmp_path):
    _require_lame(MIDI_MP3)
    result = backup.run_backup(scan_library(_native_source(tmp_path, encoded=True)),
                               tmp_path / 'output', audio_output=MIDI_MP3)
    assert result.status == 'complete' and result.decoded == 1, result.errors
    midi_row = next(row for row in _manifest(result)['derivatives'] if row['kind'] == 'MIDI')
    notes = [data[1] for _, data in read_midi_events(result.folder / midi_row['destination'])
             if data[0] == 0x90]
    assert notes == [60]  # Embedded track plays 67; the cataloged MIDI is selected.


@pytest.mark.parametrize('missing', ['MIDI', 'WAV'])
@pytest.mark.parametrize('association', ['same_stem', 'add_file'])
def test_damaged_archive_never_substitutes_the_remaining_half_of_a_pair(tmp_path, missing, association):
    _require_lame(MIDI_MP3)
    source = _native_source(tmp_path, encoded=True)
    album = source / 'songs/user/1'
    (album / 'Good.mid').write_bytes((album / 'Song.mid').read_bytes())
    if association == 'add_file':
        (album / 'Song.wav').rename(album / 'Accompaniment.wav')
    plan = scan_library(source)
    if association == 'add_file':
        song = next(item for item in plan.files if item.source.endswith('/Song.mid'))
        song.metadata['add_file'] = 'Accompaniment.wav'
    archive = backup.run_backup(plan, tmp_path / 'archives')
    assert archive.status == 'complete'
    damaged = next(item for item in plan.files if item.kind == missing and not item.source.endswith('/Good.mid'))
    (archive.folder / damaged.destination).unlink()
    recovered = scan_library(archive.folder)
    assert set(recovered.scan_error_sources.values()) == {damaged.source}
    assert all(item.original_source != damaged.source for item in recovered.files)

    result = backup.run_backup(recovered, tmp_path / 'usb', archival_mode=False, generate_yamaha_catalogs=True)
    manifest = _manifest(result)
    assert result.status == 'incomplete'
    assert result.decoded == 1
    midi, = [row for row in manifest['derivatives'] if row['kind'] == 'MIDI']
    assert midi['source'].endswith('/Good.mid')
    assert not any(row['kind'] == 'MP3' for row in manifest['derivatives'])
    issue, = manifest['playback_issues']
    assert issue['code'] == ('missing_midi' if missing == 'MIDI' else 'missing_audio')
    assert issue['midi_source'] == 'songs/user/1/Song.mid'
    assert issue['audio_source'] == 'songs/user/1/' + ('Song.wav' if association == 'same_stem' else 'Accompaniment.wav')
    catalog, = result.folder.rglob('PSONG.MNG')
    song, = parse_smart_pianosoft_song_catalog(catalog.read_bytes())
    assert song.filename == Path(midi['destination']).name


@pytest.mark.parametrize('split', [False, True], ids=['usb-playback', 'archive-decode'])
def test_catalog_excludes_verified_midi_half_of_failed_mp3_pair(tmp_path, monkeypatch, split):
    _require_lame(MIDI_MP3)
    from aps_midi_prep_tool_app import paired_audio

    source = _native_source(tmp_path, encoded=True)
    album = source / 'songs/user/1'
    (album / 'Other.wav').write_bytes((album / 'Song.wav').read_bytes())
    export = paired_audio.export_midi_mp3
    removed = []

    def lose_mp3(*args, **kwargs):
        output = export(*args, **kwargs)
        if not removed:
            removed.append(Path(str(args[2]) + '.mp3'))
            removed[0].unlink()
        return output

    monkeypatch.setattr(paired_audio, 'export_midi_mp3', lose_mp3)
    result = backup.run_backup(scan_library(source), tmp_path / 'prepared', archival_mode=split,
                               split_audio=split, generate_yamaha_catalogs=True)
    assert result.status == 'incomplete' and result.decoded == 1
    rows = _manifest(result)['derivatives']
    assert [row['status'] for row in rows if row['kind'] == 'MIDI'] == ['verified', 'verified']
    assert [row['status'] for row in rows if row['kind'] == 'MP3'] == ['failed', 'verified']
    catalog, = result.folder.rglob('PSONG.MNG')
    song, = parse_smart_pianosoft_song_catalog(catalog.read_bytes())
    assert (catalog.parent / song.filename).with_suffix('.mp3').is_file()
    assert 'Prepared songs: 1' in (result.folder / 'README.txt').read_text()


def test_existing_encoded_wav_keeps_identical_bytes_for_encoded_output(tmp_path):
    source = _native_source(tmp_path, encoded=True)
    (source / 'songs/user/1/Song.mid').unlink()
    original = (source / 'songs/user/1/Song.wav').read_bytes()
    result = backup.run_backup(scan_library(source), tmp_path / 'output', audio_output=ENCODED_WAV)
    assert result.status == 'complete' and result.decoded == 1, result.errors
    row = _manifest(result)['derivatives'][0]
    assert (result.folder / row['destination']).read_bytes() == original


def test_archive_checksum_corruption_prevents_playback_publication(tmp_path):
    source = _native_source(tmp_path)
    archive = backup.run_backup(scan_library(source), tmp_path / 'archives')
    plan = scan_library(archive.folder)
    audio = next(item for item in plan.files if item.kind == 'WAV')
    path = archive.folder / audio.source
    data = bytearray(path.read_bytes())
    data[-20] ^= 1
    path.write_bytes(data)
    result = backup.run_backup(plan, tmp_path / 'output', audio_output=ENCODED_WAV)
    assert result.status == 'incomplete' and result.decoded == 0
    assert any('SHA-256 checksum' in error for error in result.errors)
    assert not _manifest(result)['derivatives']


def test_encoded_export_uses_verified_snapshot_when_archive_changes_after_preparation(tmp_path, monkeypatch):
    from aps_midi_prep_tool_app import disklavier_audio

    archive = backup.run_backup(scan_library(_native_source(tmp_path)), tmp_path / 'archives')
    plan = scan_library(archive.folder)
    audio = next(item for item in plan.files if item.kind == 'WAV')
    original = archive.folder / audio.source
    with wave.open(str(original), 'rb') as reader:
        expected = np.frombuffer(reader.readframes(reader.getnframes()), dtype='<i2').reshape(-1, 2)
        expected = (expected[:, 0].astype(np.int32) + expected[:, 1].astype(np.int32)) // 2
    encode = disklavier_audio.encode_disklavier_wav
    inputs = []

    def replace_after_validation(events, music, destination, **kwargs):
        inputs.append(Path(music))
        # Simulate another application replacing the audio after alignment and
        # the last original checksum check. Export must use its verified copy.
        content = bytearray(original.read_bytes())
        content[44:] = bytes(len(content) - 44)
        original.write_bytes(content)
        return encode(events, music, destination, **kwargs)

    monkeypatch.setattr(disklavier_audio, 'encode_disklavier_wav', replace_after_validation)
    result = backup.run_backup(plan, tmp_path / 'output', audio_output=ENCODED_WAV)
    assert result.status == 'complete' and result.decoded == 1, result.errors
    row, = _manifest(result)['derivatives']
    with wave.open(str(result.folder / row['destination']), 'rb') as reader:
        exported = np.frombuffer(reader.readframes(reader.getnframes()), dtype='<i2').reshape(-1, 2)
    assert np.array_equal(exported[22050:22050 + len(expected), 0], expected)
    assert inputs and all(path != original for path in inputs)
    assert all(not path.exists() for path in inputs)


def test_alignment_and_decode_read_verified_temporary_inputs(tmp_path, monkeypatch):
    from aps_midi_prep_tool_app import disklavier_audio_decode
    from aps_midi_prep_tool_app.markiv_backup import playback

    archive = backup.run_backup(scan_library(_native_source(tmp_path)), tmp_path / 'archives')
    plan = scan_library(archive.folder)
    expected = {item.kind: (archive.folder / item.source).read_bytes() for item in plan.files}
    decode, prepare = disklavier_audio_decode.decode_disklavier_audio, playback.prepare_pair
    observed = []

    def check(path, kind):
        path = Path(path)
        observed.append(path)
        assert not path.is_relative_to(archive.folder)
        assert path.read_bytes() == expected[kind]

    def decode_snapshot(source, *args, **kwargs):
        check(source, 'WAV')
        return decode(source, *args, **kwargs)

    def prepare_snapshots(pair, midi, audio, **kwargs):
        check(midi, 'MIDI')
        check(audio, 'WAV')
        return prepare(pair, midi, audio, **kwargs)

    monkeypatch.setattr(disklavier_audio_decode, 'decode_disklavier_audio', decode_snapshot)
    monkeypatch.setattr(playback, 'prepare_pair', prepare_snapshots)
    result = backup.run_backup(plan, tmp_path / 'output', audio_output=ENCODED_WAV)
    assert result.status == 'complete' and result.decoded == 1, result.errors
    assert len(observed) == 3
    assert all(not path.exists() for path in observed)


def test_snapshot_checksum_must_match_before_audio_is_decoded(tmp_path, monkeypatch):
    from aps_midi_prep_tool_app import disklavier_audio_decode
    from aps_midi_prep_tool_app.markiv_backup import playback_export

    archive = backup.run_backup(scan_library(_native_source(tmp_path)), tmp_path / 'archives')
    plan = scan_library(archive.folder)
    snapshot = playback_export._snapshot_source

    def change_before_snapshot(source, destination, *args, **kwargs):
        if source.suffix.lower() == '.wav':
            content = bytearray(source.read_bytes())
            content[-20] ^= 1
            source.write_bytes(content)
        return snapshot(source, destination, *args, **kwargs)

    monkeypatch.setattr(playback_export, '_snapshot_source', change_before_snapshot)
    monkeypatch.setattr(disklavier_audio_decode, 'decode_disklavier_audio',
                        lambda *args, **kwargs: pytest.fail('Unverified audio reached the decoder'))
    result = backup.run_backup(plan, tmp_path / 'output', audio_output=ENCODED_WAV)
    assert result.status == 'incomplete' and result.decoded == 0
    assert any('checksum changed before playback preparation' in error for error in result.errors)
    assert not _manifest(result)['derivatives']
    assert not list(result.folder.glob('.playback-*'))


def test_cancellation_during_encoded_wav_generation_is_not_a_failure(tmp_path, monkeypatch):
    from aps_midi_prep_tool_app import disklavier_audio

    source = _native_source(tmp_path)
    originals = {path: path.read_bytes() for path in source.rglob('*') if path.is_file()}
    encode = disklavier_audio.encode_disklavier_wav
    cancel = threading.Event()

    def cancel_while_encoding(*args, **kwargs):
        def progress(fraction):
            if fraction > 0:
                cancel.set()
        return encode(*args, progress=progress, **kwargs)

    monkeypatch.setattr(disklavier_audio, 'encode_disklavier_wav', cancel_while_encoding)
    result = backup.run_backup(scan_library(source), tmp_path / 'output',
                               audio_output=ENCODED_WAV, cancel=cancel)
    assert result.status == 'cancelled' and result.decoded == 0
    assert result.errors == []
    manifest = _manifest(result)
    preparing = [row['playback_prepare'] for row in manifest['files'] if 'playback_prepare' in row]
    assert [row['status'] for row in preparing] == ['cancelled']
    assert [row['status'] for row in manifest['derivatives']] == ['cancelled']
    assert all(not (result.folder / row['destination']).exists() for row in manifest['derivatives'])
    assert not list(result.folder.glob('.playback-*'))
    assert all(path.read_bytes() == data for path, data in originals.items())


def test_missing_encoder_fails_before_output_creation(tmp_path, monkeypatch):
    source = _native_source(tmp_path)
    monkeypatch.setattr('aps_midi_prep_tool_app.audio_tools.find_lame_command', lambda: None)
    with pytest.raises(ValueError, match='LAME'):
        backup.run_backup(scan_library(source), tmp_path / 'output', audio_output=MIDI_MP3)
    assert not (tmp_path / 'output').exists()


def test_cancellation_after_pair_publication_keeps_verified_derivatives(tmp_path, monkeypatch):
    _require_lame(MIDI_MP3)
    from aps_midi_prep_tool_app import paired_audio
    original_export = paired_audio.export_midi_mp3
    cancel = threading.Event()

    def export(*args, **kwargs):
        result = original_export(*args, **kwargs)
        cancel.set()
        return result

    monkeypatch.setattr(paired_audio, 'export_midi_mp3', export)
    result = backup.run_backup(scan_library(_native_source(tmp_path)), tmp_path / 'output',
                               audio_output=MIDI_MP3, cancel=cancel)
    assert result.status == 'cancelled' and result.decoded == 1
    assert [row['status'] for row in _manifest(result)['derivatives']] == ['verified', 'verified']
    assert all('not complete' in error for error in backup.verify_backup(result.folder))


def test_unknown_format_is_rejected_without_outputs(tmp_path):
    with pytest.raises(ValueError, match='Choose paired'):
        backup.run_backup(scan_library(_native_source(tmp_path)), tmp_path / 'output', audio_output='guess')
    assert not (tmp_path / 'output').exists()


def test_archived_presentation_audio_is_preserved_without_preparation(tmp_path, monkeypatch):
    source = tmp_path / 'source'
    asset = source / 'songs/pspg/archive/cache/1/Show.wav'
    asset.parent.mkdir(parents=True)
    asset.write_bytes(b'presentation dependency')
    original = backup.run_backup(scan_library(source), tmp_path / 'archives')
    monkeypatch.setattr('aps_midi_prep_tool_app.audio_tools.find_lame_command',
                        lambda: pytest.fail('Presentation assets do not require an encoder'))
    result = backup.run_backup(scan_library(original.folder), tmp_path / 'output', audio_output=MIDI_MP3)
    assert result.status == 'complete' and result.decoded == 0
    assert not _manifest(result)['derivatives']


def test_legacy_split_option_prepares_existing_backup(tmp_path):
    _require_lame(MIDI_MP3)
    source = _native_source(tmp_path)
    original = backup.run_backup(scan_library(source), tmp_path / 'archives')
    result = backup.run_backup(scan_library(original.folder), tmp_path / 'output', split_audio=True)
    assert result.status == 'complete' and result.decoded == 1, result.errors
    assert backup.verify_backup(result.folder) == []


@pytest.mark.parametrize('messages, reason', [
    ([b'\xb0\x07\x7f'], 'no played notes'),
    ([b'\x90\x3c\x40'], 'active notes'),
    ([b'\x90\x3c\x40', b'\x90\x3c\x40', b'\x80\x3c\x00'], 'active notes'),
    ([b'\x90\x3c\x40', b'\x81\x3c\x00', b'\xb1\x7b\x00'], 'active notes'),
])
def test_invalid_performance_cannot_replace_embedded_piano(tmp_path, messages, reason):
    source = _native_source(tmp_path, encoded=True)
    album = source / 'songs/user/1'
    midi = mido.MidiFile(type=0)
    midi.tracks.append(mido.MidiTrack(mido.Message.from_bytes(data) for data in messages))
    midi.save(album / 'Song.mid')

    result = backup.run_backup(scan_library(source), tmp_path / 'output', audio_output=ENCODED_WAV)
    assert result.status == 'incomplete' and result.decoded == 0
    assert any(reason in error for error in result.errors)
    manifest = _manifest(result)
    assert not manifest['derivatives']
    for row in manifest['files']:
        assert (result.folder / row['destination']).read_bytes() == (source / row['source']).read_bytes()


@pytest.mark.parametrize('paired', [True, False])
def test_extra_smf_chunks_are_skipped_only_during_playback(tmp_path, paired):
    source = _native_source(tmp_path)
    album = source / 'songs/user/1'
    path = album / 'Song.mid'
    midi = mido.MidiFile(path)
    midi.type = 1
    midi.tracks.insert(0, mido.MidiTrack([mido.MetaMessage('track_name', name='Conductor')]))
    midi.save(path)
    original = path.read_bytes()
    second = original.index(b'MTrk', 18)
    payload = original[:second] + b'Xtra\x00\x00\x00\x08MTrkJunk' + original[second:] + b'trailer'
    path.write_bytes(payload)
    if not paired:
        (album / 'Song.wav').unlink()
    plan = scan_library(source)
    if paired:
        next(item for item in plan.files if item.kind == 'MIDI').metadata['type'] = 'AUDIO'

    result = backup.run_backup(plan, tmp_path / 'output', audio_output=ENCODED_WAV)
    assert (result.status, result.decoded) == ('complete', 1), result.errors
    manifest = _manifest(result)
    original = next(row for row in manifest['files'] if row['kind'] == 'MIDI')
    assert (result.folder / original['destination']).read_bytes() == path.read_bytes() == payload
    derivative, = manifest['derivatives']
    playback = result.folder / derivative['destination']
    if paired:
        decoded = decode_disklavier_audio(playback, tmp_path / 'decoded.wav')
        assert any(event.data == b'\x90\x3c\x46' for event in decoded.events)
    else:
        assert playback.read_bytes() == payload
    assert backup.verify_backup(result.folder) == []


def test_verify_and_reopen_require_both_recorded_halves_of_a_pair(tmp_path):
    _require_lame(MIDI_MP3)
    result = backup.run_backup(scan_library(_native_source(tmp_path)), tmp_path / 'archive', audio_output=MIDI_MP3)
    assert result.status == 'complete' and not backup.verify_backup(result.folder)
    manifest = _manifest(result)
    midi, mp3 = manifest['derivatives']
    outcome = next(record['playback_prepare'] for record in manifest['files'] if record['kind'] == 'MIDI')
    path = result.folder / 'manifest.json'

    def rejected():
        path.write_text(json.dumps(manifest))
        assert backup.verify_backup(result.folder)
        with pytest.raises(ValueError):
            scan_library(result.folder)

    mp3['audio_source'] = midi['source']
    rejected()
    mp3['audio_source'] = midi['audio_source']
    mp3['kind'] = 'MIDI'
    rejected()
    mp3['kind'] = 'MP3'
    manifest['derivatives'].remove(mp3)
    (result.folder / mp3['destination']).unlink()
    rejected()
    outcome['destinations'].remove(mp3['destination'])
    rejected()
