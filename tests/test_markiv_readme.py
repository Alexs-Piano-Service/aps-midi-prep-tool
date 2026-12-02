"""Collection notes distinguish verified input from successfully prepared songs."""

import pytest

from aps_midi_prep_tool_app.markiv_backup import backup
from aps_midi_prep_tool_app.markiv_backup.library import scan_library
from aps_midi_prep_tool_app.markiv_backup.readme import build_readme
from test_markiv_playback import _invalid_key_mode
from test_markiv_usb_export import _midi, _write


@pytest.mark.parametrize('archive', (False, True))
def test_readme_explains_failed_song_without_exposing_source_location(tmp_path, archive):
    source = tmp_path / 'private-customer-drive'
    _write(source, 'songs/user/1/Good.mid', _midi())
    bad = _write(source, 'songs/user/1/Broken.mid', _midi())
    _invalid_key_mode(bad)
    if archive:
        source = backup.run_backup(scan_library(source), tmp_path / 'archive').folder
    result = backup.run_backup(scan_library(source), tmp_path / 'prepared', archival_mode=False)
    text = (result.folder / 'README.txt').read_text()

    assert result.status == 'incomplete'
    assert 'Status: INCOMPLETE' in text
    assert 'PROBLEMS (1)' in text
    assert 'Broken' in text
    assert 'Invalid MIDI key-signature metadata (2 flats; mode 255)' in text
    assert 'song could not be prepared' in ' '.join(text.split())
    assert 'Prepared songs: 1' in text and 'Playback files: 1' in text
    assert 'Verified source files' not in text
    assert str(tmp_path) not in text
    assert 'private-customer-drive' not in text
    assert 'remain unchanged at' not in text
    assert 'songs/user/1' not in text


def test_readme_counts_pairs_and_conversions_once_and_labels_catalog_errors():
    source = 'songs/user/1/SONG.MID'
    error = f'{source}: Could not write catalog: disk full'
    manifest = {
        'status': 'incomplete', 'options': {'archival_mode': False},
        'albums': [{'source': 'songs/user/1', 'playback_destination': 'Holiday'}],
        'files': [{'source': source, 'metadata': {'title': 'Winter Song', 'track_number': 4}}],
        'errors': [error], 'conversion_errors': [error], 'converted': 1,
        'derivatives': [
            {'source': source, 'destination': 'Holiday/Song.mid', 'kind': 'MIDI', 'status': 'verified'},
            {'source': source, 'destination': 'Holiday/Song.mp3', 'kind': 'MP3', 'status': 'verified'},
            {'source': source, 'destination': 'Holiday/Song.wav', 'kind': 'WAV', 'status': 'verified'},
            {'source': 'legacy', 'destination': 'Holiday/Legacy.mid', 'kind': 'MIDI', 'status': 'verified'},
            {'source': 'catalog', 'destination': 'Holiday/PSONG.MNG', 'kind': 'Metadata', 'status': 'failed'},
            {'source': 'broken', 'destination': 'Holiday/Broken.mid', 'kind': 'MIDI', 'status': 'failed'},
        ],
    }
    text = build_readme(manifest)
    assert 'PROBLEMS (1)' in text and text.count('disk full') == 1
    assert 'Holiday / Track 4: Winter Song' in text
    assert 'Prepared songs: 2' in text and 'Playback files: 4' in text
    assert 'Album folders with playback files: 1' in text
    assert 'song was not prepared' not in text  # A catalog failure is not a failed song.
    assert 'Keep PDISK.MNG' not in text


@pytest.mark.parametrize('status', ('cancelled', 'incomplete'))
def test_readme_explains_unfinished_operation_without_error_details(status):
    text = build_readme({'status': status, 'options': {'archival_mode': False}})
    assert f'Status: {status.upper()}' in text
    if status == 'cancelled':
        assert 'cancelled before all work finished' in text
    else:
        assert 'No detailed error was recorded' in ' '.join(text.split())
    assert 'finished successfully' not in text


@pytest.mark.parametrize('root', ('/media/private-user/Customer Drive', r'C:\Users\Private User\Drive',
                                  r'\\private-host\Customer Drive'))
def test_readme_removes_local_paths_from_errors_and_warnings(root):
    source = 'songs/user/1/Song.mid'
    text = build_readme({
        'source': root, 'status': 'incomplete', 'options': {'source_backup': True},
        'files': [{'source': source, 'metadata': {'album': 'Holiday', 'title': 'Winter Song'}}],
        'errors': [f'{root}/{source}: Permission denied',
                   "Write failed: [Errno 28] No space left: '/private/output folder/part.mid'",
                   r"Read failed: [Errno 5] I/O error: 'C:\Users\Someone Else\part.mid'"],
        'warnings': [f"Could not read '{root}/unlisted.mid': Permission denied"],
    })
    assert root not in text and source not in text
    assert 'Private User' not in text and 'private-user' not in text
    assert '/private/output' not in text and 'Someone Else' not in text
    assert 'Permission denied' in text and 'No space left' in text
    assert 'Holiday / Winter Song' in text


def test_readme_explains_missing_fingerprints_with_song_title():
    text = build_readme({
        'status': 'incomplete', 'options': {'archival_mode': False},
        'albums': [{'source': 'songs/pianosoft/121', 'playback_destination': 'Rachmaninov'}],
        'files': [{'source': 'songs/pianosoft/121/LULLABY.MID',
                   'metadata': {'title': 'Lullaby', 'track_number': 42}}],
        'errors': ['songs/pianosoft/121/LULLABY.MID: Could not validate the MIDI playback '
                   'metadata: This MIDI lacks the two Smart PianoSoft CD fingerprints.'],
    })
    assert 'Rachmaninov / Track 42: Lullaby' in text
    assert 'Missing the two required Smart PianoSoft CD fingerprints' in text
    assert 'song was not prepared' in text
    assert max(map(len, text.splitlines())) <= 78


@pytest.mark.parametrize('status', ('failed', 'cancelled'))
def test_readme_does_not_count_verified_half_of_unfinished_pair_as_prepared(status):
    text = build_readme({
        'status': 'incomplete', 'options': {'archival_mode': False},
        'files': [{'source': 'Song.mid', 'playback_prepare': {'status': status}}],
        'derivatives': [
            {'source': 'Song.mid', 'destination': 'Album/Song.mid', 'kind': 'MIDI', 'status': 'verified'},
            {'source': 'Song.mid', 'destination': 'Album/Song.mp3', 'kind': 'MP3', 'status': status},
        ],
    })
    assert 'Prepared songs: 0' in text and 'Playback files: 1' in text
    assert 'belong to unfinished songs' in text


def test_conversion_only_archive_does_not_direct_owner_to_nonexistent_playback_folders():
    text = build_readme({
        'status': 'complete', 'converted': 1,
        'derivatives': [{'source': 'Legacy.FIL', 'destination': 'User/Album/Legacy.mid',
                         'conversion': 'E-SEQ to MIDI', 'kind': 'MIDI', 'status': 'verified'}],
    })
    assert 'Prepared songs: 1' in text
    assert 'Standalone MIDI songs are in MIDI' not in text
    assert 'Paired MIDI and MP3 or Encoded WAV' not in text


def test_complete_archive_readme_reports_retained_files_without_source_path(tmp_path):
    source = tmp_path / 'source'
    _write(source, 'songs/user/1/Song.mid', _midi())
    result = backup.run_backup(scan_library(source), tmp_path / 'archive')
    text = (result.folder / 'README.txt').read_text()
    assert 'Status: COMPLETE' in text
    assert 'No preparation errors were reported' in text
    assert 'Retained original-format files: 1' in text
    assert 'PROBLEMS' not in text
    assert str(source) not in text
