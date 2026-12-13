"""Archive allocation keeps portable file and directory names distinct."""

import os
from pathlib import Path
import unicodedata

import pytest

from aps_midi_prep_tool_app.markiv_backup.backup import run_backup, verify_backup
from aps_midi_prep_tool_app.markiv_backup import library
from aps_midi_prep_tool_app.markiv_backup.library import BackupPlan, PlannedFile, scan_library
from test_markiv_backup_tags import midi, title


_LINUX_NAMES = pytest.mark.skipif(os.name == 'nt', reason='Distinct Linux source names collide on Windows')
_COLLISIONS = [
    pytest.param('notes?.txt', 'notes:.txt', id='sanitized', marks=_LINUX_NAMES),
    pytest.param('notes.txt', 'NOTES.TXT', id='case', marks=_LINUX_NAMES),
    pytest.param('caf\u00e9.txt', 'cafe\u0301.txt', id='unicode', marks=_LINUX_NAMES),
    pytest.param('\u00e9' * 75 + '-one', '\u00e9' * 75 + '-two', id='truncated'),
]


def _key(path):
    return unicodedata.normalize('NFC', Path(path).as_posix()).casefold()


def _write_source(source, originals):
    for relative, payload in originals.items():
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)


def _archive(source, target, originals):
    plan = scan_library(source)
    destinations = {item.source: Path(item.destination) for item in plan.files}
    assert set(destinations) == set(originals)
    file_keys = {_key(path) for path in destinations.values()}
    directory_keys = {_key(parent) for path in destinations.values() for parent in path.parents}
    assert len(file_keys) == len(originals)
    assert file_keys.isdisjoint(directory_keys)
    for path in destinations.values():
        for component in path.parts:
            assert not any(char in component for char in '<>:"/\\|?*')
            assert component == unicodedata.normalize('NFC', component)
            assert len(component.encode('utf-8')) <= 255
    assert destinations == {item.source: Path(item.destination) for item in scan_library(source).files}

    result = run_backup(plan, target)
    assert (result.status, result.verified, result.errors) == ('complete', len(originals), [])
    assert verify_backup(result.folder) == []
    for relative, payload in originals.items():
        assert (result.folder / destinations[relative]).read_bytes() == payload
        assert (source / relative).read_bytes() == payload
    return destinations


@pytest.mark.parametrize('file_name,directory_name', _COLLISIONS)
@pytest.mark.parametrize('album', ['songs/user/1', 'songs/tool', 'songs/pspg/archive/cache/pianosoft116'])
def test_file_directory_collisions_are_disambiguated_before_archiving(tmp_path, file_name, directory_name, album):
    source = tmp_path / 'source'
    originals = {
        f'{album}/{file_name}': b'root asset',
        f'{album}/{directory_name}/info.txt': b'nested asset',
        'songs/user/2/track.mid': midi(title('Evening'), kind=0),
        'songs/user/2/Evening.mid/info.txt': b'folder matching a MIDI title',
    }
    _write_source(source, originals)
    _archive(source, tmp_path / 'target', originals)


@pytest.mark.parametrize('first,second', _COLLISIONS)
def test_colliding_directories_keep_distinct_consistent_subtrees(tmp_path, first, second):
    source = tmp_path / 'source'
    album = 'songs/user/1'
    originals = {
        f'{album}/{name}/{child}': f'{name}/{child}'.encode('utf-8')
        for name in (first, second) for child in ('a.txt', 'b.txt', 'child/c.txt')
    }
    _write_source(source, originals)
    destinations = _archive(source, tmp_path / 'target', originals)

    roots = []
    for name in (first, second):
        root = destinations[f'{album}/{name}/a.txt'].parent
        assert destinations[f'{album}/{name}/b.txt'].parent == root
        assert destinations[f'{album}/{name}/child/c.txt'].parent.parent == root
        roots.append(root)
    assert _key(roots[0]) != _key(roots[1])


@pytest.mark.parametrize('directory_name', ['Evening.mid', 'EVENING.MID', 'Evening.wav'])
def test_midi_title_collision_keeps_audio_companions_together(tmp_path, directory_name):
    source = tmp_path / 'source'
    album = 'songs/user/1'
    originals = {
        f'{album}/recording.mid': midi(title('Evening'), kind=0),
        f'{album}/recording.wav': b'original audio asset',
        f'{album}/{directory_name}/info.txt': b'nested asset',
    }
    _write_source(source, originals)
    destinations = _archive(source, tmp_path / 'target', originals)

    song = destinations[f'{album}/recording.mid']
    audio = destinations[f'{album}/recording.wav']
    assert song.with_suffix('.wav') == audio
    assert song.stem == 'Evening (2)'
    assert _key(destinations[f'{album}/{directory_name}/info.txt'].parent) not in {_key(song), _key(audio)}


def test_repeated_titles_reuse_suffix_search_and_preserve_companions(tmp_path, monkeypatch):
    source = tmp_path / 'source'
    album = 'songs/user/1'
    originals = {f'{album}/First.mid': midi(title('Repeated (2)'), kind=0),
                 f'{album}/Repeated (3).wav/info.txt': b'existing folder'}
    count = 80
    for number in range(count):
        stem = f'{album}/Take{number:03}'
        originals[stem + '.mid'] = midi(title('Repeated' if number % 2 else 'REPEATED'), kind=0)
        originals[stem + '.wav'] = b'audio'
    _write_source(source, originals)
    key = library._path_key
    probes = 0

    def counted(path):
        nonlocal probes
        probes += 1
        return key(path)

    monkeypatch.setattr(library, '_path_key', counted)
    plan = scan_library(source)
    # Bound allocator work independently of machine speed.
    assert probes < 12 * len(originals)
    destinations = {item.source: Path(item.destination) for item in plan.files}
    for number in range(count):
        stem = f'{album}/Take{number:03}'
        song = destinations[stem + '.mid']
        assert song.with_suffix('.wav') == destinations[stem + '.wav']
        assert song.stem.casefold() == ('repeated' if number == 0 else f'repeated ({number + 3})')


@pytest.mark.parametrize('reverse', [False, True], ids=['file-first', 'directory-first'])
@pytest.mark.parametrize('file_path,child_path', [
    ('User/Album/notes.txt', 'User/Album/notes.txt/info.txt'),
    ('User/Album/notes.txt', 'USER/album/NOTES.TXT/sub/info.txt'),
    ('User/Album/caf\u00e9.txt', 'User/Album/cafe\u0301.txt/info.txt'),
    ('User', 'User/Album/info.txt'),
])
def test_preflight_rejects_file_directory_conflicts_before_creating_output(tmp_path, reverse, file_path, child_path):
    source = tmp_path / 'source'
    originals = {'one.txt': b'first file', 'two.txt': b'second file'}
    _write_source(source, originals)
    files = [PlannedFile(name, dest, len(payload), 'Album asset')
             for (name, payload), dest in zip(originals.items(), (file_path, child_path))]
    if reverse:
        files.reverse()
    plan = BackupPlan(source, files, [], [], sum(item.size for item in files))
    target = tmp_path / 'target'

    with pytest.raises(ValueError, match='Conflicting backup file and directory'):
        run_backup(plan, target)

    assert not target.exists()
    assert {name: (source / name).read_bytes() for name in originals} == originals
