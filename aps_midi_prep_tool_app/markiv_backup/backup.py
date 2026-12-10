# Copyright 2026 Alex's Piano Service LLC.
# SPDX-License-Identifier: Apache-2.0
"""Verified copy engine. The source is opened only for reading."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time
import unicodedata

from . import APP_NAME, __version__
from .library import BackupPlan, CancelledError, check_cancel, is_conversion_candidate, safe_name
from .paths import is_link
from .progress import ProgressContext
from ..eseq_converter import convert_eseq_bytes_to_midi_bytes
from ..helpers.atomic_file import publish_new_file
from ..helpers.output_names import create_output_directory
from ..helpers.portable_filename import is_windows_device_name
from ..rename_recovery import sync_directory

CHUNK_SIZE = 1024 * 1024
MANIFEST = 'manifest.json'
JOURNAL = 'manifest.journal.jsonl'


@dataclass
class BackupResult:
    folder: Path
    status: str
    copied: int
    verified: int
    errors: list[str]
    converted: int = 0
    decoded: int = 0
    audio_skipped: int = 0
    warnings: list[str] = field(default_factory=list)


def _within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _contained(root: Path, relative: str) -> Path:
    p = Path(relative)
    if p.is_absolute() or not p.parts or '..' in p.parts:
        raise ValueError(f'Unsafe relative path: {relative}')
    result = root
    # Check from the root outwards, before resolving any symlink target.
    for component in p.parts:
        result = result / component
        if is_link(result):
            raise ValueError(f'Symbolic links are not followed: {relative}')
    if not _within(result.resolve(), root.resolve()):
        raise ValueError(f'Path escapes its root: {relative}')
    return result


def _atomic_json(path: Path, value):
    temp = path.with_name(path.name + '.tmp')
    with temp.open('w', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)
    sync_directory(path.parent)


class _ManifestJournal:
    """Persist each changed record; charge compact snapshots to journal bytes.

    A fixed file-count snapshot interval would still rewrite O(N²) bytes.
    Instead, a snapshot is due only after at least its previous size has been
    appended. The journal is retained until the final snapshot, so a crash
    before or after snapshot publication can replay by sequence number.
    """

    def __init__(self, folder: Path, manifest: dict):
        self.folder = folder
        self.manifest = manifest
        self.sequence = 0
        self.pending_bytes = 0
        self.error_count = len(manifest['errors'])
        self.conversion_error_count = len(manifest['conversion_errors'])
        with (folder / JOURNAL).open('xb') as stream:
            stream.flush()
            os.fsync(stream.fileno())
        self.snapshot()

    def snapshot(self):
        self.manifest['journal_sequence'] = self.sequence
        _atomic_json(self.folder / MANIFEST, self.manifest)
        self.snapshot_size = (self.folder / MANIFEST).stat().st_size
        self.pending_bytes = 0

    def append(self, collection: str, index: int, record: dict):
        event = {'sequence': self.sequence + 1, 'collection': collection,
                 'index': index, 'record': record,
                 'errors': self.manifest['errors'][self.error_count:],
                 'conversion_errors': self.manifest['conversion_errors'][self.conversion_error_count:]}
        payload = (json.dumps(event, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
        with (self.folder / JOURNAL).open('ab') as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        self.sequence += 1
        self.error_count = len(self.manifest['errors'])
        self.conversion_error_count = len(self.manifest['conversion_errors'])
        self.pending_bytes += len(payload)
        if self.pending_bytes >= self.snapshot_size:
            self.snapshot()

    def finish(self):
        self.snapshot()
        (self.folder / JOURNAL).unlink()
        sync_directory(self.folder)


def _load_manifest(folder: Path) -> dict:
    """Read a snapshot and replay durable updates from an interrupted backup."""
    with _contained(folder, MANIFEST).open(encoding='utf-8') as stream:
        manifest = json.load(stream)
    if manifest.get('schema_version') != 1 or not isinstance(manifest.get('files'), list):
        raise ValueError('Unrecognized backup manifest')
    if not isinstance(manifest.get('derivatives', []), list):
        raise ValueError('Unrecognized backup derivative records')
    sequence = manifest.get('journal_sequence', 0)
    journal = _contained(folder, JOURNAL)
    if not journal.exists():
        return manifest
    with journal.open('rb') as stream:
        for line in stream:
            # A killed/failed append can leave one incomplete final line.
            if not line.endswith(b'\n'):
                break
            try:
                event = json.loads(line)
                number = event['sequence']
                if not isinstance(number, int) or number < 1:
                    raise ValueError('Invalid journal sequence')
                if number <= sequence:
                    continue  # Already included in the atomic snapshot.
                collection, index, record = event['collection'], event['index'], event['record']
                if (number != sequence + 1 or collection not in {'files', 'derivatives'}
                        or not isinstance(index, int) or index < 0 or not isinstance(record, dict)
                        or not isinstance(event['errors'], list)
                        or not isinstance(event['conversion_errors'], list)):
                    raise ValueError('Invalid journal record')
                records = manifest.setdefault(collection, [])
                if index < len(records):
                    records[index] = record
                elif collection == 'derivatives' and index == len(records):
                    records.append(record)
                else:
                    raise ValueError('Invalid journal record index')
                manifest.setdefault('errors', []).extend(event['errors'])
                manifest.setdefault('conversion_errors', []).extend(event['conversion_errors'])
                sequence = number
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError('Unrecognized backup progress journal') from exc
    manifest['journal_sequence'] = sequence
    return manifest


def _hash(path: Path, cancel=None, on_chunk=None) -> str:
    digest = hashlib.sha256()
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f'Not a regular file: {path}')
        while True:
            check_cancel(cancel)
            block = stream.read(CHUNK_SIZE)
            if not block:
                break
            digest.update(block)
            if on_chunk:
                on_chunk(len(block))
    return digest.hexdigest()


def _manifest_allowance(plan: BackupPlan) -> int:
    return max(16 * 1024 * 1024, len(plan.files) * 8192)


def _midi_conversion_allowance(item) -> int:
    """Reserve conservative derivative space without rereading the source drive.

    Compact E-SEQ events expand into MIDI events plus variable-length deltas.
    Allow eight times the source size, plus metadata/allocation headroom. This
    is an estimate, not a guarantee against other writers filling the disk.
    """
    title_bytes = len(str(item.metadata.get('title') or '').encode('utf-8'))
    return item.size * 8 + max(64 * 1024, title_bytes + 1024)


def _conversion_headroom(plan: BackupPlan) -> int:
    return sum(_midi_conversion_allowance(item) for item in plan.files
               if (item.convertible_eseq or item.kind == 'E-SEQ')
               and item.kind not in {'Metadata', 'PianoSoft package'}
               and Path(item.source).suffix.lower() != '.pspg')


def _audio_candidates(plan):
    return [item for item in plan.files
            if Path(item.source).suffix.lower() in {'.wav', '.mp3'}
            and item.kind not in {'Metadata', 'PianoSoft package'}
            and Path(item.original_source or item.source).parts[:2] != ('songs', 'pspg')]


def _audio_working_allowance(item):
    # A 44.1 kHz MP3 can expand greatly at low bitrates. Reserve PCM decoding,
    # a clean staging WAV, the paired export's PCM copy, and new MIDI/MP3.
    return max(1024 * 1024, item.size * (144 if Path(item.source).suffix.lower() == '.mp3' else 4))


def _audio_headroom(plan):
    candidates = _audio_candidates(plan)
    retained_pairs = sum(max(64 * 1024, item.size * (8 if Path(item.source).suffix.lower() == '.mp3' else 1))
                         for item in candidates)
    return retained_pairs + max((_audio_working_allowance(item) for item in candidates), default=0)


def _validate_target(plan: BackupPlan, target: Path, *, convert_eseq=False, split_audio=False,
                     prepare_midi=False, archival_mode=True) -> Path:
    source = plan.source.resolve(strict=True)
    target = target.expanduser().resolve()
    if _within(target, source):
        raise ValueError('Choose a backup folder outside the source drive or source folder.')
    ancestor = target
    while not ancestor.exists():
        ancestor = ancestor.parent
    if not ancestor.is_dir():
        raise ValueError('The destination must be a folder.')
    # Catch a second mount/bind alias of the source data filesystem too.
    if os.path.ismount(source) and ancestor.stat().st_dev == source.stat().st_dev:
        raise ValueError('The backup destination must be on a different filesystem from the source drive.')
    required = (plan.total_bytes if archival_mode and not plan.source_backup else 0) + _manifest_allowance(plan)
    if convert_eseq:
        # All originals coexist with derivatives until each conversion is
        # verified, including when the user requests MIDI-only output.
        required += _conversion_headroom(plan)
    if split_audio:
        required += _audio_headroom(plan)
    if prepare_midi:
        required += sum(item.size + 64 * 1024 for item in plan.files if item.kind == 'MIDI')
    if shutil.disk_usage(ancestor).free < required:
        if split_audio:
            raise ValueError('Not enough free space for the backup, decoded audio pairs, and temporary PCM files.')
        if convert_eseq:
            raise ValueError('Not enough free space for the backup, MIDI conversions, and manifest.')
        raise ValueError('Not enough free space for the backup and its manifest.')
    seen = set()
    directories = set()
    for item in plan.files:
        _contained(target, item.destination)
        key = _path_key(item.destination)
        if key in seen:
            raise ValueError(f'Duplicate backup destination: {item.destination}')
        parents = {_path_key(parent) for parent in Path(item.destination).parents if parent != Path('.')}
        if key in directories or parents & seen:
            raise ValueError(f'Conflicting backup file and directory destinations: {item.destination}')
        seen.add(key)
        directories.update(parents)
        if Path(item.destination).parts[0].casefold() in {
                MANIFEST, MANIFEST + '.tmp', JOURNAL, 'readme.txt', '.incomplete'}:
            raise ValueError(f'Reserved backup filename: {item.destination}')
    return target


def _path_key(path: Path | str) -> str:
    return unicodedata.normalize('NFC', Path(path).as_posix()).casefold()


def _playback_only_plan(plan, cancel=None):
    """Keep source identities while excluding diagnostic collections from USB output."""
    from .playback import _source_path

    def diagnostic(value):
        return tuple(part.casefold() for part in Path(value or '').parts[:2]) == ('songs', 'diag')

    files = []
    for item in plan.files:
        check_cancel(cancel)
        if not diagnostic(item.original_source or item.source):
            files.append(item)
    albums = []
    paths = {}
    album_paths = {}
    used = {_path_key(name) for name in (MANIFEST, MANIFEST + '.tmp', JOURNAL, 'README.txt', '.incomplete')}

    def album_path(name):
        base = safe_name(name)
        candidate, number = base, 1
        while _path_key(candidate) in used:
            number += 1
            candidate = f'{base} ({number})'
        used.add(_path_key(candidate))
        return Path(candidate)

    source_albums = {album.metadata.get('original_source') or album.source: index
                     for index, album in enumerate(plan.albums)
                     if album.metadata.get('original_source') or album.source}
    destination_albums = {album.destination: index for index, album in enumerate(plan.albums)
                          if album.destination}
    members_by_album = {}
    for item in files:
        check_cancel(cancel)
        if item.kind == 'Metadata':
            continue
        album_index = None
        for identity, lookup in ((item.original_source or item.source, source_albums),
                                 (item.destination, destination_albums)):
            path = Path(identity)
            album_index = next((lookup[parent.as_posix()] for parent in (path, *path.parents)
                                if parent.as_posix() in lookup), None)
            if album_index is not None:
                break
        if album_index is not None:
            members_by_album.setdefault(album_index, []).append(item)
    for index, album in enumerate(plan.albums):
        check_cancel(cancel)
        members = members_by_album.get(index, [])
        if not members:
            continue
        parent = album_path(album.name)
        album_paths[album.destination] = parent.as_posix()
        albums.append(replace(album, file_count=len(members), total_bytes=sum(item.size for item in members)))
        for item in members:
            paths[item.source] = parent / Path(item.destination).name
    # Manually supplied or older plans may lack album summaries.
    remaining = {}
    for item in files:
        check_cancel(cancel)
        if item.kind == 'Metadata' or item.source in paths:
            continue
        original_parent = Path(item.destination).parent.as_posix()
        if original_parent not in remaining:
            remaining[original_parent] = album_path(item.metadata.get('album') or Path(original_parent).name or 'Music')
        paths[item.source] = remaining[original_parent] / Path(item.destination).name
    links = [link for link in plan.sync_links
             if not diagnostic(_source_path(str(link.get('midi_path') or '').casefold()))]
    omitted_errors = {message for message, source in plan.scan_error_sources.items() if diagnostic(source)}
    return replace(plan, files=files, albums=albums, total_bytes=sum(item.size for item in files),
                   sync_links=links,
                   scan_errors=[message for message in plan.scan_errors if message not in omitted_errors],
                   warnings=[message for message in plan.warnings if message not in omitted_errors],
                   scan_error_sources={message: source for message, source in plan.scan_error_sources.items()
                                       if message not in omitted_errors}), paths, album_paths


def _derivative_path(folder: Path, original: str, reserved: set[str]) -> Path:
    """Choose a sibling MIDI name without replacing files or planned folders."""
    base = Path(original).with_suffix('.mid')
    relative = base
    number = 2
    while _path_key(relative) in reserved or (folder / relative).exists() or is_link(folder / relative):
        relative = base.with_name(f'{base.stem} ({number}){base.suffix}')
        number += 1
    reserved.add(_path_key(relative))
    return relative


def _read_conversion_source(path: Path, expected: str, cancel=None) -> bytes:
    """Convert only the same bytes that were verified during the backup."""
    digest = hashlib.sha256()
    data = bytearray()
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError('Conversion source is no longer a regular file')
        while True:
            check_cancel(cancel)
            block = stream.read(CHUNK_SIZE)
            if not block:
                break
            digest.update(block)
            data.extend(block)
    if digest.hexdigest() != expected:
        raise ValueError('Original backup checksum changed before conversion')
    return bytes(data)


def _write_derivative(path: Path, payload: bytes, cancel=None) -> str:
    """Publish a complete, read-back verified derivative with an exclusive name."""
    out_fd, out_name = tempfile.mkstemp(prefix='.convert-', suffix='.partial', dir=path.parent)
    partial = Path(out_name)
    try:
        with os.fdopen(out_fd, 'wb') as stream:
            for offset in range(0, len(payload), CHUNK_SIZE):
                check_cancel(cancel)
                stream.write(payload[offset:offset + CHUNK_SIZE])
            stream.flush()
            os.fsync(stream.fileno())
        expected = hashlib.sha256(payload).hexdigest()
        if _hash(partial, cancel) != expected:
            raise ValueError('Converted MIDI SHA-256 read-back verification failed')
        publish_new_file(partial, path, check_cancel=lambda: check_cancel(cancel))
        sync_directory(path.parent)
        return expected
    finally:
        partial.unlink(missing_ok=True)


def _audio_pair_root(folder, plan, name='Paired MIDI and MP3'):
    """Reserve a separate playback tree without colliding with original assets."""
    existing = {_path_key(Path(item.destination).parts[0]) for item in plan.files}
    base, number = name, 1
    while _path_key(name) in existing or os.path.lexists(folder / name):
        number += 1
        name = f'{base} ({number})'
    return Path(name)


def _short_playback_stem(folder, parent, filename, reserved, extensions=('.mid',)):
    """Give cataloged output a matching portable DOS name, including pairs."""
    ascii_stem = unicodedata.normalize('NFKD', Path(filename).stem).encode('ascii', 'ignore').decode()
    base = re.sub(r'[^A-Z0-9_-]', '', ascii_stem.upper())[:8] or 'SONG'
    if is_windows_device_name(base):
        base = '_' + base[:7]
    stem, number = base, 1
    while any(_path_key(parent / (stem + extension)) in reserved
              or os.path.lexists(folder / parent / (stem + extension))
              for extension in extensions):
        number += 1
        suffix = f'~{number}'
        if len(suffix) >= 8:
            raise ValueError('Too many colliding Yamaha MIDI filenames.')
        stem = base[:8 - len(suffix)] + suffix
    for extension in extensions:
        reserved.add(_path_key(parent / (stem + extension)))
    return parent / stem


def _audio_pair_stem(folder, root, original, reserved, *, short_names=False,
                     extensions=('.mid', '.mp3')):
    source = Path(original)
    parent = root / source.parent
    if short_names:
        return _short_playback_stem(folder, parent, source.name, reserved, extensions)
    base, stem, number = source.stem, source.stem, 1
    while any(_path_key(parent / (stem + extension)) in reserved
              or os.path.lexists(folder / parent / (stem + extension))
              for extension in extensions):
        number += 1
        stem = f'{base} ({number})'
    for extension in extensions:
        reserved.add(_path_key(parent / (stem + extension)))
    return parent / stem


def _split_audio_copies(plan, folder, records, manifest, journal, *, cancel=None, progress=None,
                       generate_yamaha_catalogs=False, cataloged_sources=()):
    """Decode verified archival copies; record skipped ordinary audio in place.

    The original file's journaled audio_decode entry describes the outcome;
    successful pairs have two ordinary derivative records so Verify Backup
    checks both halves. A failed decode never retires an encoded original.
    """
    from ..disklavier_audio_decode import decode_disklavier_audio, NotEncodedAudioError
    from ..paired_audio import export_midi_mp3

    candidate_sources = {item.source for item in _audio_candidates(plan)}
    candidates = [(index, item, record) for index, (item, record) in enumerate(zip(plan.files, records))
                  if item.source in candidate_sources and record['status'] == 'verified']
    root = _audio_pair_root(folder, plan)
    reserved = set()
    decoded = skipped = failed = completed = 0
    last_emit = 0.0
    context = ProgressContext(plan)

    def emit(message, force=False):
        nonlocal last_emit
        now = time.monotonic()
        if progress and (force or now - last_emit > 0.1):
            progress({'event': 'audio_decode', 'message': message, 'completed': completed,
                      'total': len(candidates), 'decoded': decoded, 'audio_total': len(candidates),
                      'audio_skipped': skipped,
                      **context.song(item, 'decode', song_index, len(candidates), completed)})
            last_emit = now

    for song_index, (index, item, original_record) in enumerate(candidates, 1):
        check_cancel(cancel)
        details = original_record['audio_decode'] = {'status': 'pending'}
        derivative_indices = []
        journal.append('files', index, original_record)
        emit(f'Decoding {item.destination}', force=True)
        try:
            original = _contained(folder, item.destination)
            if _hash(original, cancel) != original_record['sha256']:
                raise ValueError('Original backup checksum changed before audio decoding')
            if shutil.disk_usage(folder).free < _audio_working_allowance(item) + _manifest_allowance(plan):
                raise ValueError('Not enough free space for audio decoding and temporary PCM files.')
            with tempfile.TemporaryDirectory(prefix='.decode-', dir=folder) as temporary:
                music = Path(temporary) / 'music.wav'
                # A same-stem MIDI or E-SEQ file does not prove the audio is
                # clean. Inspect its channels before classifying it as ordinary.
                decoded_audio = decode_disklavier_audio(
                    original, music, cancel=cancel,
                    progress=lambda _fraction: emit(f'Decoding {item.destination}'),
                )
                check_cancel(cancel)
                if _hash(original, cancel) != original_record['sha256']:
                    raise ValueError('Original backup checksum changed during audio decoding')
                relative_stem = _audio_pair_stem(folder, root, item.destination, reserved,
                                               short_names=(generate_yamaha_catalogs or
                                                            Path(item.source).parent.as_posix() in cataloged_sources))
                paths = [Path(str(relative_stem) + extension) for extension in ('.mid', '.mp3')]
                destinations = [_contained(folder, relative.as_posix()) for relative in paths]
                destinations[0].parent.mkdir(parents=True, exist_ok=True)
                for relative, kind in zip(paths, ('MIDI', 'MP3')):
                    derivative = {'source': item.source, 'original': item.destination,
                                  'destination': relative.as_posix(), 'kind': kind,
                                  'conversion': 'Yamaha encoded audio to MIDI/MP3', 'status': 'pending'}
                    derivative_indices.append(len(manifest['derivatives']))
                    manifest['derivatives'].append(derivative)
                    journal.append('derivatives', derivative_indices[-1], derivative)
                result = export_midi_mp3(
                    decoded_audio.events, music, folder / relative_stem, cancel=cancel,
                    progress=lambda _fraction: emit(f'Preparing MIDI/MP3 for {item.destination}'),
                )
                # Publication verified the pair. Record both hashes before
                # considering a cancellation so a completed pair stays verifiable.
                for derivative_index, destination in zip(derivative_indices, destinations):
                    derivative = manifest['derivatives'][derivative_index]
                    derivative.update(status='verified', size=destination.stat().st_size,
                                      sha256=_hash(destination))
                    journal.append('derivatives', derivative_index, derivative)
                details.update(status='decoded',
                               destinations=[path.as_posix() for path in paths],
                               control_channel=decoded_audio.control_channel,
                               decode=decoded_audio.report,
                               export=result, hardware_verified=False)
                decoded += 1
        except NotEncodedAudioError as exc:
            details.update(status='skipped', reason=str(exc))
            skipped += 1
        except (CancelledError, InterruptedError) as exc:
            details['status'] = 'cancelled'
            if getattr(exc, 'retained_paths', ()) or getattr(exc, 'recovery_directory', ''):
                details.update(recovery=str(exc),
                               retained_paths=list(getattr(exc, 'retained_paths', ())),
                               recovery_directory=getattr(exc, 'recovery_directory', ''))
                manifest['errors'].append(f'{item.source}: {exc}')
            for derivative_index in derivative_indices:
                derivative = manifest['derivatives'][derivative_index]
                if derivative['status'] != 'verified':
                    derivative['status'] = 'cancelled'
                    journal.append('derivatives', derivative_index, derivative)
            raise CancelledError('Cancelled by user') from None
        except Exception as exc:
            interrupted = isinstance(getattr(exc, 'original_exception', None), InterruptedError)
            if interrupted and not getattr(exc, 'rollback_errors', ()):
                details.update(status='cancelled', recovery=str(exc),
                               retained_paths=list(getattr(exc, 'retained_paths', ())),
                               recovery_directory=getattr(exc, 'recovery_directory', ''))
                if details['retained_paths'] or details['recovery_directory']:
                    manifest['errors'].append(f'{item.source}: {exc}')
                for derivative_index in derivative_indices:
                    derivative = manifest['derivatives'][derivative_index]
                    if derivative['status'] != 'verified':
                        derivative['status'] = 'cancelled'
                        journal.append('derivatives', derivative_index, derivative)
                raise CancelledError('Cancelled by user') from None
            details.update(status='failed', error=str(exc))
            message = f'{item.source}: Audio decoding failed: {exc}'
            manifest['errors'].append(message)
            manifest['conversion_errors'].append(message)
            failed += 1
            for derivative_index in derivative_indices:
                derivative = manifest['derivatives'][derivative_index]
                if derivative['status'] != 'verified':
                    derivative.update(status='failed', error=str(exc))
                    journal.append('derivatives', derivative_index, derivative)
        finally:
            completed += 1
            journal.append('files', index, original_record)
            emit(f'Decoded {decoded} of {len(candidates)} audio files', force=True)
    return decoded, skipped, failed


def _cataloged_source_folders(folder, records, cancel=None, *, source_paths=None,
                              on_read_error=None):
    """Find valid source catalogs in verified archival copies, including empty ones."""
    from ..smart_pianosoft import parse_smart_pianosoft_disk_title, parse_smart_pianosoft_song_catalog
    from ..yamaha_catalogs import yamaha_metadata_from_pianodir_bytes

    readers = {'pdisk.mng': parse_smart_pianosoft_disk_title,
               'psong.mng': parse_smart_pianosoft_song_catalog,
               'pianodir.fil': yamaha_metadata_from_pianodir_bytes}
    result = {}
    for index, record in enumerate(records):
        source = Path(record['source'])
        reader = readers.get(source.name.casefold())
        if record['status'] not in {'verified', 'referenced'} or reader is None:
            continue
        try:
            payload = _read_conversion_source(
                source_paths[record['source']] if source_paths is not None else _contained(folder, record['destination']),
                record['sha256'], cancel,
            )
        except (OSError, ValueError) as exc:
            if on_read_error is None:
                raise
            on_read_error(index, record, exc)
            continue
        try:
            reader(payload)
        except ValueError:
            continue
        names = ({'PDISK.MNG', 'PSONG.MNG'} if source.name.casefold() == 'pianodir.fil'
                 else {source.name.upper()})
        result.setdefault(source.parent.as_posix(), set()).update(names)
    return result


def _write_yamaha_catalogs(plan, folder, records, manifest, journal, cancel=None, *,
                           cataloged_sources=None, original_root=None, source_paths=None,
                           merge_albums=False):
    """Catalog only verified playback MIDI files; archive catalogs stay intact."""
    from collections import defaultdict

    from .tags import read_music_title
    from ..smart_pianosoft import (
        build_smart_pianosoft_song_catalog, build_smart_pianosoft_song_record,
        parse_smart_pianosoft_disk_title, smart_pianosoft_catalog_by_filename,
        update_smart_pianosoft_disk_title,
    )

    original_root = original_root or folder
    originals = {item.source: item for item in plan.files}
    catalogs = defaultdict(dict)
    catalogs_by_original = defaultdict(dict)
    for record in records:
        source = Path(record['source'])
        if record['status'] in {'verified', 'referenced'} and source.name.casefold() in {'pdisk.mng', 'psong.mng'}:
            catalogs[source.parent.as_posix()][source.name.casefold()] = record
            original = Path(record.get('original_source') or record['source'])
            catalogs_by_original[original.parent.as_posix()][original.name.casefold()] = record
    groups = defaultdict(list)
    for record in manifest['derivatives']:
        if record['status'] == 'verified' and record['kind'] == 'MIDI':
            if (not merge_albums and cataloged_sources is not None
                    and Path(record['source']).parent.as_posix() not in cataloged_sources):
                continue
            groups[Path(record['destination']).parent].append(record)

    failed = False
    for parent, songs in groups.items():
        check_cancel(cancel)
        try:
            def track_order(record):
                value = originals[record['source']].metadata.get('track_number')
                return int(value) if str(value).isdigit() and int(value) > 0 else 1000000

            songs.sort(key=track_order)
            item = originals[songs[0]['source']]
            source_parent = Path(item.source).parent.as_posix()
            source_parents = list(dict.fromkeys(Path(row['source']).parent.as_posix() for row in songs))
            catalog_names = ({'PDISK.MNG', 'PSONG.MNG'} if cataloged_sources is None else
                             set().union(*(cataloged_sources.get(source, set()) for source in source_parents)))
            if not catalog_names:
                continue
            templates_by_source = {}
            songs_by_source = {}
            source_catalogs = {}
            for source in source_parents:
                original_item = next(originals[row['source']] for row in songs
                                     if Path(row['source']).parent.as_posix() == source)
                original_parent = Path(original_item.original_source or original_item.source).parent.as_posix()
                source_catalogs[source] = catalogs_by_original[original_parent] | catalogs[source]
                data = {}
                for name, record in source_catalogs[source].items():
                    data[name] = _read_conversion_source(
                        source_paths[record['source']] if source_paths is not None else
                        _contained(original_root, record['destination']), record['sha256'], cancel,
                    )
                source_songs = {}
                if 'psong.mng' in data:
                    try:
                        source_songs = smart_pianosoft_catalog_by_filename(data['psong.mng'])
                    except ValueError:
                        data.pop('psong.mng')
                if 'pdisk.mng' in data:
                    try:
                        parse_smart_pianosoft_disk_title(data['pdisk.mng'])
                    except ValueError:
                        data.pop('pdisk.mng')
                templates_by_source[source] = data
                songs_by_source[source] = source_songs
            # A flat album may merge several original subfolders. Preserve a
            # compatible album template while matching each song to its own.
            template_data = {}
            templates = {}
            for source in source_parents:
                for name, data in templates_by_source[source].items():
                    template_data.setdefault(name, data)
                    templates.setdefault(name, source_catalogs[source][name])
            song_records = []
            for derivative in songs:
                check_cancel(cancel)
                item = originals[derivative['source']]
                path = _contained(folder, derivative['destination'])
                with path.open('rb') as stream:
                    header = stream.read(14)
                if len(header) != 14 or header[:4] != b'MThd':
                    raise ValueError(f'Prepared file is not MIDI: {path.name}')
                title = item.metadata.get('title')
                if item.metadata.get('metadata_source') == 'Original filename':
                    title = read_music_title(path) or title
                if _hash(path, cancel) != derivative['sha256']:
                    raise ValueError(f'Prepared MIDI checksum changed before cataloging: {path.name}')
                # Archive preparation uses descriptive backup paths as sources,
                # while the archived catalog still names the original files.
                original_name = Path(item.original_source or item.source)
                source_songs = songs_by_source[Path(item.source).parent.as_posix()]
                source_song = source_songs.get(original_name.name.casefold())
                if source_song is None:
                    # Encoded audio inherits the catalog record of its MIDI
                    # companion only when that stem has one unambiguous entry.
                    matching = [song for song in source_songs.values()
                                if Path(song.filename).stem.casefold() == original_name.stem.casefold()]
                    if len(matching) == 1:
                        source_song = matching[0]
                if 'PSONG.MNG' in catalog_names:
                    song_records.append(build_smart_pianosoft_song_record(
                        path.name, title or Path(item.source).stem,
                        source_record=source_song.raw_record if source_song else b'',
                        midi_format=int.from_bytes(header[8:10], 'big'),
                    ))
            album_title = item.metadata.get('album') or parent.name
            payloads = {}
            if 'PSONG.MNG' in catalog_names:
                payloads['PSONG.MNG'] = build_smart_pianosoft_song_catalog(
                    template_data.get('psong.mng', b''), song_records)
            if 'PDISK.MNG' in catalog_names:
                payloads['PDISK.MNG'] = update_smart_pianosoft_disk_title(
                    template_data.get('pdisk.mng', b''), album_title)
            for name, payload in payloads.items():
                relative = parent / name
                original_catalog = templates.get(name.casefold(), {})
                record = {'source': source_parent,
                          'original': original_catalog.get('destination', ''),
                          'destination': relative.as_posix(), 'kind': 'Yamaha catalog',
                          'conversion': 'Yamaha MIDI titles', 'status': 'pending'}
                index = len(manifest['derivatives'])
                manifest['derivatives'].append(record)
                journal.append('derivatives', index, record)
                try:
                    checksum = _write_derivative(_contained(folder, relative.as_posix()), payload, cancel)
                    record.update(status='verified', size=len(payload), sha256=checksum)
                except CancelledError:
                    record['status'] = 'cancelled'
                    raise
                except Exception as exc:
                    record.update(status='failed', error=str(exc))
                    raise
                finally:
                    journal.append('derivatives', index, record)
        except CancelledError:
            raise
        except Exception as exc:
            message = f'{parent}: Yamaha MIDI catalog creation failed: {exc}'
            manifest['errors'].append(message)
            manifest['conversion_errors'].append(message)
            failed = True
    return failed


def run_backup(plan: BackupPlan, target: Path, progress=None, cancel=None, *,
               convert_eseq: bool = False, keep_originals: bool = True,
               random_suffixes: bool = True, split_audio: bool = False,
               generate_yamaha_catalogs: bool = False, preserve_yamaha_catalogs: bool = False,
               audio_output: str | None = None, archival_mode: bool = True) -> BackupResult:
    """Create a new archive or prepare playback files from an existing archive.

    Completed files are never overwritten. A manifest and .incomplete marker
    distinguish a cancelled, failed, or interrupted run from a complete backup.
    Optional E-SEQ conversion runs after every original has been copied, adding
    verified MIDI siblings. If keep_originals is false, a converted E-SEQ copy
    is removed from the backup only after its MIDI and progress are saved.
    Failed conversions retain their originals. Playback preparation resolves
    catalog companions and exports MIDI/MP3 pairs or encoded WAVs. Existing
    archives are verified in place and only new playback files are written.
    Legacy audio decoding adds MIDI/MP3 pairs in a separate tree. Encoded
    audio originals are always kept. Compatible Yamaha preparation adds title
    catalogs beside converted MIDI, with DOS filenames in separate playback
    trees so archival catalogs retain their original bytes. Preservation-only
    preparation adds playback catalogs only where valid source catalogs exist.
    Source files are never changed.

    With archival_mode=False, create a USB playback collection with one folder
    per album, omitting diagnostics and archival originals. Inputs are verified
    in place, and legacy E-SEQ and accompanied songs are prepared as MIDI/MP3.
    """
    check_cancel(cancel)
    from ..audio_preparation import AUDIO_OUTPUT_FORMATS, MIDI_MP3

    output_paths = None
    album_paths = {}
    if not archival_mode:
        plan, output_paths, album_paths = _playback_only_plan(plan, cancel)
        convert_eseq, keep_originals, audio_output = True, True, MIDI_MP3
        split_audio = False
    if plan.source_backup and split_audio and audio_output is None:
        audio_output = MIDI_MP3
    if audio_output is not None and audio_output not in AUDIO_OUTPUT_FORMATS:
        raise ValueError('Choose paired MIDI/MP3 or encoded WAV playback output.')
    prepare_audio = audio_output is not None
    keep_originals = plan.source_backup or not convert_eseq or bool(keep_originals)
    target = _validate_target(plan, Path(target), convert_eseq=convert_eseq,
                              split_audio=split_audio or prepare_audio, prepare_midi=prepare_audio,
                              archival_mode=archival_mode)
    candidates = _audio_candidates(plan)
    requires_lame = (audio_output == MIDI_MP3 or split_audio
                     or (prepare_audio and any(Path(item.source).suffix.lower() == '.mp3'
                                               for item in candidates)))
    if requires_lame and candidates:
        from ..audio_tools import find_lame_command

        if not find_lame_command():
            raise ValueError(
                'LAME is required to prepare MP3 audio. Install LAME before starting the backup.')
    target.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    reference_sources = plan.source_backup or not archival_mode
    prefix = 'MarkIV-Prepared' if reference_sources else 'MarkIV-Backup'
    folder = create_output_directory(target, f'{prefix}-{stamp}',
                                     random_suffixes=random_suffixes)
    original_root = plan.source if reference_sources else folder
    # Publish only verified paths to playback consumers. A source which goes
    # missing or becomes unsafe after scanning fails inside its own record.
    source_paths = {}
    reserved_outputs = set()
    excluded_sources = frozenset()
    (folder / '.incomplete').write_text(
        'Backup has not completed. Verify Backup reads manifest.json and any\n'
        'manifest.journal.jsonl to recover saved progress.\n', encoding='utf-8')
    records = [dict(asdict(item), status='pending') for item in plan.files]
    album_records = [asdict(album) for album in plan.albums]
    if output_paths is not None:
        for album in album_records:
            album['playback_destination'] = album_paths[album['destination']]
    manifest = {'schema_version': 1, 'application': {'name': APP_NAME, 'version': __version__},
                'created_at': datetime.now(timezone.utc).isoformat(),
                'source': str(plan.source), 'status': 'in_progress', 'total_bytes': plan.total_bytes,
                'albums': album_records, 'warnings': list(plan.warnings),
                'files': records, 'errors': list(plan.scan_errors),
                'options': {'convert_eseq': bool(convert_eseq), 'keep_originals': keep_originals,
                            'split_audio': bool(split_audio),
                            'generate_yamaha_catalogs': bool(generate_yamaha_catalogs),
                            'preserve_yamaha_catalogs': bool(preserve_yamaha_catalogs)},
                'derivatives': [], 'conversion_errors': []}
    if prepare_audio:
        manifest['options']['audio_output'] = audio_output
    if plan.source_backup:
        manifest['options']['source_backup'] = True
    if not archival_mode:
        manifest['options']['archival_mode'] = False
    errors = manifest['errors']
    copied = verified = bytes_done = converted = conversion_total = 0
    decoded = audio_skipped = 0
    last_emit = 0.0
    context = ProgressContext(plan)
    active_context = {}

    def emit(message, event='progress', force=False):
        nonlocal last_emit
        now = time.monotonic()
        if progress and (force or now - last_emit > 0.1):
            progress({'event': event, 'message': message, 'completed': verified,
                      'total': len(records), 'bytes_done': bytes_done,
                      'bytes_total': plan.total_bytes * (1 if reference_sources else 2),
                      'converted': converted, 'conversion_total': conversion_total,
                      **active_context})
            last_emit = now

    def read_chunk(size):
        nonlocal bytes_done
        bytes_done += size
        emit('Verifying copied bytes…')

    journal = _ManifestJournal(folder, manifest)
    status = 'incomplete' if errors else 'complete'
    try:
        for index, (item, record) in enumerate(zip(plan.files, records)):
            check_cancel(cancel)
            source_phase = 'source_verify' if reference_sources else 'source_copy'
            active_context = context.file(item, source_phase, index + 1, len(records), index)
            emit(f'Verifying {item.destination}' if reference_sources else f'Copying {item.destination}',
                 force=True)
            partial = None
            try:
                src = _contained(plan.source, item.source)
                if reference_sources:
                    # Playback-only exports retain provenance without copying
                    # the archive tree. Each consumer rechecks these bytes.
                    before = src.stat()
                    if (before.st_size != item.size or
                            (not plan.source_backup and item.mtime_ns and before.st_mtime_ns != item.mtime_ns)):
                        raise ValueError('Source changed since the scan; scan again')
                    checksum = _hash(src, cancel, read_chunk)
                    after = src.stat()
                    if ((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
                        raise ValueError('Source changed while it was being verified')
                    if ((plan.source_backup and not item.expected_sha256)
                            or (item.expected_sha256 and checksum != item.expected_sha256)):
                        raise ValueError('Archive source SHA-256 checksum does not match its manifest')
                    record.update(status='referenced', sha256=checksum)
                    source_paths[item.source] = src
                    verified += 1
                    continue
                dst = _contained(folder, item.destination)
                dst.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(src, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
                with os.fdopen(fd, 'rb') as incoming:
                    before = os.fstat(incoming.fileno())
                    if not stat.S_ISREG(before.st_mode):
                        raise ValueError('Source is no longer a regular file')
                    if before.st_size != item.size or (item.mtime_ns and before.st_mtime_ns != item.mtime_ns):
                        raise ValueError('Source changed since the scan; scan again')
                    # Use an unpredictable temporary name so unusual source filenames cannot collide.
                    out_fd, out_name = tempfile.mkstemp(prefix='.copy-', suffix='.partial', dir=dst.parent)
                    partial = Path(out_name)
                    digest = hashlib.sha256()
                    count = 0
                    with os.fdopen(out_fd, 'wb') as outgoing:
                        while True:
                            check_cancel(cancel)
                            block = incoming.read(CHUNK_SIZE)
                            if not block:
                                break
                            outgoing.write(block)
                            digest.update(block)
                            count += len(block)
                            bytes_done += len(block)
                            emit(f'Copying {item.destination}')
                        outgoing.flush()
                        os.fsync(outgoing.fileno())
                    after = os.fstat(incoming.fileno())
                    if (count != item.size or before.st_mtime_ns != after.st_mtime_ns or
                            before.st_size != after.st_size or before.st_ctime_ns != after.st_ctime_ns):
                        raise ValueError('Source changed while it was being copied')
                expected = digest.hexdigest()
                if item.expected_sha256 and expected != item.expected_sha256:
                    raise ValueError('Source SHA-256 checksum does not match the archive manifest')
                if _hash(partial, cancel, read_chunk) != expected:
                    raise ValueError('SHA-256 read-back verification failed')
                if dst.exists() or is_link(dst):
                    raise ValueError('Destination already exists; refusing to overwrite it')
                # Set metadata on the private stage, never on a later occupant
                # of the public path. The helper also supports FAT/exFAT copies.
                os.utime(partial, ns=(before.st_atime_ns, before.st_mtime_ns))
                publish_new_file(partial, dst, check_cancel=lambda: check_cancel(cancel),
                                 preserve_timestamps=True)
                sync_directory(dst.parent)
                record.update(status='verified', sha256=expected)
                source_paths[item.source] = dst
                copied += 1
                verified += 1
            except CancelledError:
                record['status'] = 'cancelled'
                raise
            except (OSError, ValueError) as exc:
                message = f'{item.source}: {exc}'
                record.update(status='failed', error=str(exc))
                errors.append(message)
                status = 'incomplete'
                emit(message, event='error', force=True)
            finally:
                if partial is not None:
                    partial.unlink(missing_ok=True)
                journal.append('files', index, record)
                active_context = context.file(item, source_phase, index + 1, len(records), index + 1)
                emit(f'Verified {verified} of {len(records)} files', force=True)

        def catalog_read_error(index, record, exc):
            nonlocal status, verified
            message = f'{record["source"]}: Could not verify source catalog: {exc}'
            record.update(status='failed', error=str(exc))
            source_paths.pop(record['source'], None)
            verified -= 1
            errors.append(message)
            status = 'incomplete'
            journal.append('files', index, record)
            emit(message, event='error', force=True)

        cataloged_sources = (_cataloged_source_folders(
                                original_root, records, cancel, source_paths=source_paths,
                                on_read_error=catalog_read_error)
                             if preserve_yamaha_catalogs else set())
        if not archival_mode:
            from .deduplication import find_mirrored_albums

            aliases = find_mirrored_albums(
                album_records, records, scan_errors=plan.scan_errors,
                scan_error_sources=plan.scan_error_sources, sync_links=plan.sync_links, cancel=cancel,
            )
            if aliases:
                manifest['duplicate_albums'] = aliases
                albums_by_destination = {album['destination']: album for album in album_records}
                source_aliases = {}
                for alias in aliases:
                    canonical = albums_by_destination[alias['canonical_album']]
                    duplicate = albums_by_destination[alias['album']]
                    duplicate['duplicate_of'] = canonical['destination']
                    duplicate['playback_destination'] = canonical['playback_destination']
                    source_aliases.update(alias['sources'])
                for index, record in enumerate(records):
                    if record['source'] in source_aliases:
                        record['playback_duplicate_of'] = source_aliases[record['source']]
                        journal.append('files', index, record)
                excluded_sources = frozenset(source_aliases)
                # Album relationships are snapshot metadata, while individual
                # file provenance keeps the existing journal indexes intact.
                journal.snapshot()
        if not archival_mode and cataloged_sources:
            # A USB album contains all its playback songs together. If one
            # original subfolder supplies catalogs, use compatible names and
            # include the other songs in those same output catalogs.
            album_catalogs = {}
            for item in plan.files:
                names = cataloged_sources.get(Path(item.source).parent.as_posix(), set())
                if names and item.source in output_paths:
                    album_catalogs.setdefault(output_paths[item.source].parent, set()).update(names)
            for item in plan.files:
                if item.source in output_paths:
                    names = album_catalogs.get(output_paths[item.source].parent)
                    if names:
                        cataloged_sources[Path(item.source).parent.as_posix()] = names
        if prepare_audio:
            from .playback import resolve_playback_pairs
            from .playback_export import prepare_playback_copies
            from .solo_export import prepare_solo_midi_copies

            if progress:
                progress({'event': 'audio_prepare', 'completed': 0, 'total': 0, 'audio_total': 0,
                          **context.song(None, 'matching', 0, 0, 0)})
            resolution = resolve_playback_pairs(
                plan, cancel=cancel, progress=progress, work_dir=folder,
                source_paths=source_paths, excluded_sources=excluded_sources,
            )
            decoded, audio_skipped, audio_failed = prepare_playback_copies(
                plan, folder, original_root, records, manifest, journal, audio_output,
                cancel=cancel, progress=progress, generate_yamaha_catalogs=generate_yamaha_catalogs,
                cataloged_sources=cataloged_sources, resolution=resolution,
                source_paths=source_paths, output_paths=output_paths, reserved_paths=reserved_outputs,
                excluded_sources=excluded_sources,
            )
            if audio_failed:
                status = 'incomplete'
            solos, solo_failed = prepare_solo_midi_copies(
                plan, folder, original_root, records, manifest, journal,
                cancel=cancel, progress=progress, generate_yamaha_catalogs=generate_yamaha_catalogs,
                cataloged_sources=cataloged_sources, resolution=resolution,
                source_paths=source_paths, output_paths=output_paths, reserved_paths=reserved_outputs,
                excluded_sources=excluded_sources,
            )
            decoded += solos
            if solo_failed:
                status = 'incomplete'
        if convert_eseq:
            reserved = reserved_outputs if not archival_mode else {_path_key(item.destination) for item in plan.files}
            if archival_mode:
                reserved.update(_path_key(parent) for item in plan.files
                                for parent in Path(item.destination).parents)
            paired_midi = {pair.midi.source for pair in resolution.pairs} if prepare_audio else set()
            unresolved = {issue.midi_source for issue in resolution.issues} if prepare_audio else set()
            candidates = []
            for index, (item, record) in enumerate(zip(plan.files, records)):
                check_cancel(cancel)
                if (item.source in excluded_sources or record['status'] not in {'verified', 'referenced'}
                        or Path(item.source).suffix.lower() == '.pspg'):
                    continue
                if not archival_mode and (item.source in paired_midi
                                          or (item.original_source or item.source) in unresolved):
                    continue
                # A scanned conversion remains required even if the source has
                # disappeared or changed. Read and verify it inside the per-song
                # error handler so it cannot silently vanish from the result.
                if item.convertible_eseq or is_conversion_candidate(source_paths[item.source], item.kind):
                    candidates.append((index, item, record))
            conversion_total = len(candidates)
            midi_root = (_audio_pair_root(folder, plan, 'Yamaha MIDI')
                         if generate_yamaha_catalogs or cataloged_sources else None)
            for song_completed, (original_index, item, original_record) in enumerate(candidates):
                check_cancel(cancel)
                active_context = context.song(item, 'conversion', song_completed + 1,
                                              conversion_total, song_completed)
                if not archival_mode:
                    relative = Path(str(_audio_pair_stem(
                        folder, Path(), output_paths[item.source], reserved,
                        short_names=(generate_yamaha_catalogs or Path(item.source).parent.as_posix() in cataloged_sources),
                        extensions=('.mid',),
                    )) + '.mid')
                elif generate_yamaha_catalogs or Path(item.source).parent.as_posix() in cataloged_sources:
                    stem = _short_playback_stem(
                        folder, midi_root / Path(item.destination).parent, Path(item.source).name, reserved,
                    )
                    relative = stem.with_suffix('.mid')
                else:
                    relative = _derivative_path(folder, item.destination, reserved)
                record = {'source': item.source, 'original': item.destination,
                          'destination': relative.as_posix(), 'kind': 'MIDI',
                          'conversion': 'E-SEQ to MIDI', 'status': 'pending'}
                manifest['derivatives'].append(record)
                emit(f'Converting {item.destination}', event='conversion', force=True)
                try:
                    check_cancel(cancel)
                    if shutil.disk_usage(folder).free < _midi_conversion_allowance(item) + _manifest_allowance(plan):
                        raise ValueError('Not enough free space for the MIDI conversion and manifest.')
                    original = source_paths[item.source]
                    data = _read_conversion_source(original, original_record['sha256'], cancel)
                    title = item.metadata.get('title')
                    if item.metadata.get('metadata_source') == 'Original filename':
                        title = None
                    payload = convert_eseq_bytes_to_midi_bytes(
                        data, filename=original.name, title_override=title,
                    )
                    check_cancel(cancel)
                    if shutil.disk_usage(folder).free < len(payload) + _manifest_allowance(plan):
                        raise ValueError('Not enough free space for the MIDI conversion and manifest.')
                    destination = _contained(folder, relative.as_posix())
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    checksum = _write_derivative(destination, payload, cancel)
                    record.update(status='verified', size=len(payload), sha256=checksum)
                    converted += 1
                except CancelledError:
                    record['status'] = 'cancelled'
                    raise
                except Exception as exc:
                    message = f'{item.source}: E-SEQ conversion failed: {exc}'
                    record.update(status='failed', error=str(exc))
                    manifest['conversion_errors'].append(message)
                    errors.append(message)
                    status = 'incomplete'
                    emit(message, event='error', force=True)
                finally:
                    journal.append('derivatives', len(manifest['derivatives']) - 1, record)
                    active_context = context.song(item, 'conversion', song_completed + 1,
                                                  conversion_total, song_completed + 1)
                if record['status'] == 'verified' and not keep_originals:
                    # The verified MIDI and its journal entry are already
                    # durable before removing any copied original. Cancellation
                    # or a failed conversion leaves the original in place.
                    check_cancel(cancel)
                    original_record.update(status='replacement_pending', replacement=relative.as_posix())
                    journal.append('files', original_index, original_record)
                    try:
                        _contained(folder, item.destination).unlink()
                        original_record.update(status='replaced', replacement=relative.as_posix())
                    except (OSError, ValueError) as exc:
                        original_record['status'] = 'verified'
                        original_record.pop('replacement', None)
                        message = f'{item.source}: Could not remove converted backup original: {exc}'
                        errors.append(message)
                        status = 'incomplete'
                        emit(message, event='error', force=True)
                    finally:
                        journal.append('files', original_index, original_record)
                emit(f'Converted {converted} of {conversion_total} E-SEQ files',
                     event='conversion', force=True)
        if split_audio and not prepare_audio:
            decoded, audio_skipped, audio_failed = _split_audio_copies(
                plan, folder, records, manifest, journal, cancel=cancel, progress=progress,
                generate_yamaha_catalogs=generate_yamaha_catalogs, cataloged_sources=cataloged_sources,
            )
            if audio_failed:
                status = 'incomplete'
        if (generate_yamaha_catalogs or cataloged_sources) and _write_yamaha_catalogs(
                plan, folder, records, manifest, journal, cancel,
                cataloged_sources=None if generate_yamaha_catalogs else cataloged_sources,
                original_root=original_root, source_paths=source_paths, merge_albums=not archival_mode):
            status = 'incomplete'
        check_cancel(cancel)
    except CancelledError:
        status = 'cancelled'
    except Exception as exc:
        status = 'incomplete'
        errors.append(str(exc))
    # The audio helper can be interrupted after completing earlier pairs.
    # Recover counts from the journaled per-original outcomes in that case.
    if prepare_audio:
        decoded = sum(record.get('playback_prepare', {}).get('status') == 'prepared' for record in records)
        audio_skipped = sum(record.get('playback_prepare', {}).get('status') == 'skipped' for record in records)
    elif split_audio:
        decoded = sum(record.get('audio_decode', {}).get('status') == 'decoded' for record in records)
        audio_skipped = sum(record.get('audio_decode', {}).get('status') == 'skipped' for record in records)
    manifest.update(status=status, completed_at=datetime.now(timezone.utc).isoformat(),
                    copied=copied, verified=verified, converted=converted,
                    decoded=decoded, audio_skipped=audio_skipped)
    journal.finish()
    from .readme import build_readme

    (folder / 'README.txt').write_text(build_readme(manifest), encoding='utf-8')
    if status == 'complete':
        (folder / '.incomplete').unlink()
    active_context = {}
    emit(f'Backup {status}: {verified} files verified', event=status, force=True)
    return BackupResult(folder, status, copied, verified, errors, converted, decoded, audio_skipped,
                        manifest['warnings'])


def verify_backup(folder: Path, progress=None, cancel=None) -> list[str]:
    """Check original and derivative checksums, reporting every failure."""
    folder = Path(folder).expanduser().resolve(strict=True)
    manifest = _load_manifest(folder)
    errors = []
    if manifest.get('status') != 'complete' or (folder / '.incomplete').exists():
        errors.append(f'Backup is not complete (status: {manifest.get("status", "unknown")})')
    derivatives = manifest.get('derivatives', [])
    replacements = {record.get('destination'): record for record in derivatives}
    records = manifest['files'] + derivatives
    for index, record in enumerate(records):
        check_cancel(cancel)
        rel = record.get('destination', '')
        try:
            path = _contained(folder, rel)
            replacement_status = record.get('status') in {'replaced', 'replacement_pending'}
            if index < len(manifest['files']) and record.get('status') == 'referenced':
                if ((manifest.get('options', {}).get('source_backup') is not True
                     and manifest.get('options', {}).get('archival_mode') is not False)
                        or not re.fullmatch(r'[0-9a-fA-F]{64}', str(record.get('sha256', '')))):
                    raise ValueError('Invalid original archive reference')
                # Portable playback exports record original provenance. Verify
                # their local derivatives below without requiring the archive.
            elif index < len(manifest['files']) and replacement_status:
                replacement = replacements.get(record.get('replacement'), {})
                options = manifest.get('options', {})
                if (options.get('convert_eseq') is not True
                        or options.get('keep_originals') is not False
                        or not record.get('sha256')
                        or replacement.get('original') != rel
                        or replacement.get('source') != record.get('source')
                        or replacement.get('status') != 'verified'):
                    raise ValueError('Original has no verified MIDI replacement')
                # The corresponding derivative is checked below, including
                # missing files, size, checksum, and unsafe destination paths.
                # A crash may land on either side of the original's unlink.
                if record.get('status') == 'replacement_pending' and path.exists():
                    if path.stat().st_size != record['size']:
                        raise ValueError('Size does not match')
                    if _hash(path, cancel) != record['sha256']:
                        raise ValueError('SHA-256 checksum does not match')
            else:
                if record.get('status') != 'verified' or not record.get('sha256'):
                    raise ValueError('File was not verified during backup')
                if path.stat().st_size != record['size']:
                    raise ValueError('Size does not match')
                if _hash(path, cancel) != record['sha256']:
                    raise ValueError('SHA-256 checksum does not match')
        except (OSError, ValueError) as exc:
            errors.append(f'{rel}: {exc}')
        if progress:
            progress({'event': 'verify', 'message': rel, 'completed': index + 1,
                      'total': len(records)})
    return errors
