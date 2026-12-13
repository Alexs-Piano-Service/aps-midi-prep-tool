# Copyright 2026 Alex's Piano Service LLC.
# SPDX-License-Identifier: Apache-2.0
"""Build a deterministic, non-destructive export plan for a Mark IV data volume."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import stat
import unicodedata

from ..helpers.portable_filename import is_windows_device_name
from ..eseq_converter import ELECTONE_EVT_HEADER_SIZE, is_eseq_file, is_eseq_header
from .paths import is_link

MUSIC_EXTENSIONS = {'.mid', '.midi', '.fil', '.mda', '.eseq', '.esq', '.e-seq', '.seq', '.wav', '.mp3', '.pspg'}
CATEGORIES = {'user': 'User', 'pianosoft': 'PianoSoft', 'audio': 'Audio',
              'demo': 'Demo', 'diag': 'Diagnostics', 'pspg': 'PianoSoft presentations'}
SOURCE_ARCHIVE_WARNING = 'The source archive was incomplete. Some albums or songs may be missing.'


class CancelledError(Exception):
    """The user stopped scanning or copying."""


@dataclass
class PlannedFile:
    source: str
    destination: str
    size: int
    kind: str
    metadata: dict = field(default_factory=dict)
    mtime_ns: int = 0
    convertible_eseq: bool = False
    original_source: str = ''
    expected_sha256: str = ''


@dataclass
class Album:
    name: str
    category: str
    file_count: int
    total_bytes: int
    destination: str = ''
    source: str = ''
    metadata: dict = field(default_factory=dict)


@dataclass(frozen=True)
class UnavailableSource:
    """Association evidence only. There is no safe file to open or copy."""
    original_source: str
    kind: str
    add_file: str = ''


@dataclass
class BackupPlan:
    source: Path
    files: list[PlannedFile]
    albums: list[Album]
    warnings: list[str]
    total_bytes: int
    scan_errors: list[str] = field(default_factory=list)
    sync_links: list[dict] = field(default_factory=list)
    source_backup: bool = False
    scan_error_sources: dict[str, str] = field(default_factory=dict)
    unavailable_sources: list[UnavailableSource] = field(default_factory=list)
    source_archive_incomplete: bool = False


def check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise CancelledError('Cancelled by user')


def safe_name(value: str, fallback: str = 'Untitled', limit: int = 150) -> str:
    """Portable filename component, limited in bytes for Linux and removable disks."""
    value = unicodedata.normalize('NFC', str(value))
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', ' - ', value)
    value = re.sub(r'\s+', ' ', value).strip(' .') or fallback
    if is_windows_device_name(value):
        value = '_' + value
    value = value.encode('utf-8')[:limit].decode('utf-8', 'ignore').rstrip(' .')
    return value or fallback


def _path_key(path: Path) -> str:
    return unicodedata.normalize('NFC', path.as_posix()).casefold()


def _unique(path: Path, used: set[str]) -> Path:
    result = path
    number = 2
    while _path_key(result) in used:
        result = path.with_name(f'{path.stem} ({number}){path.suffix}')
        number += 1
    used.add(_path_key(result))
    return result


def _directory_destinations(root: Path, relatives, used: set[str], cancel) -> dict[Path, Path]:
    """Reserve parents before files, retaining each source directory's identity."""
    destinations = {Path('.'): root}
    directories = {parent for relative in relatives for parent in relative.parents if parent != Path('.')}
    # A tuple sorts a parent before its descendants, independent of walk order.
    for directory in sorted(directories, key=lambda path: path.parts):
        check_cancel(cancel)
        destinations[directory] = _unique(
            destinations[directory.parent] / safe_name(directory.name), used,
        )
    return destinations


def _walk(root: Path, warnings: list[str], cancel, *, error_sources=None):
    def report(message, path: Path):
        warnings.append(message)
        if error_sources is not None:
            error_sources[message] = path.relative_to(root).as_posix()

    def relevant(path: Path):
        rel = path.relative_to(root)
        # System symlinks and inaccessible program directories aren't music.
        return (rel.parts[0] not in {'local', 'tgm4', 'firm', 'postgres', 'lost+found'}
                or rel.suffix.lower() in MUSIC_EXTENSIONS
                or rel.parts[:3] == ('local', 'pgsql', 'data'))

    def on_error(error):
        path = Path(error.filename)
        if relevant(path):
            report(f'Could not scan {path.as_posix()}: {error.strerror}', path)

    for folder, dirs, files in os.walk(root, followlinks=False, onerror=on_error):
        check_cancel(cancel)
        dirs.sort()
        for name in dirs[:]:
            path = Path(folder) / name
            if is_link(path):
                if relevant(path):
                    report(f'Skipped symbolic link: {path.relative_to(root).as_posix()}', path)
                dirs.remove(name)
        for name in sorted(files):
            p = Path(folder) / name
            try:
                st = p.lstat()
                if not stat.S_ISREG(st.st_mode):
                    if relevant(p) and (p.suffix.lower() in MUSIC_EXTENSIONS or p.relative_to(root).parts[0] == 'songs'):
                        report(f'Skipped non-regular file: {p.relative_to(root).as_posix()}', p)
                    continue
                yield p, st
            except OSError as exc:
                report(f'Could not inspect {p.relative_to(root).as_posix()}: {exc}', p)


def _extension_kind(path: Path) -> str:
    return {'.mid': 'MIDI', '.midi': 'MIDI', '.fil': 'E-SEQ', '.mda': 'E-SEQ', '.eseq': 'E-SEQ',
            '.esq': 'E-SEQ', '.e-seq': 'E-SEQ', '.seq': 'E-SEQ', '.wav': 'WAV', '.mp3': 'MP3', '.pspg': 'PianoSoft package'}.get(
                path.suffix.lower(), 'Album asset')


def _can_probe(path: Path, kind: str) -> bool:
    return (kind not in {'Metadata', 'PianoSoft package'}
            and path.suffix.lower() != '.pspg'
            and not is_link(path))


def _classify(path: Path, archived_kind: str = '') -> tuple[str, bool]:
    """Prefer the performance header over suffixes and older archive labels."""
    fallback = archived_kind or _extension_kind(path)
    if not _can_probe(path, fallback):
        return fallback, False
    try:
        with path.open('rb') as stream:
            header = stream.read(ELECTONE_EVT_HEADER_SIZE)
    except OSError:
        # Leave unreadable originals in the plan for per-file verification.
        return fallback, False
    # Identification is deliberately separate from full playback validation.
    # Truncated performances must still reach the appropriate error handler.
    if header.startswith(b'MThd'):
        return 'MIDI', False
    if is_eseq_header(path, header):
        return 'E-SEQ', True
    return fallback, False


def is_conversion_candidate(path: Path, kind: str) -> bool:
    """Check unclassified sources without routing standalone MIDI twice."""
    return kind != 'MIDI' and _can_probe(path, kind) and is_eseq_file(str(path))


def _archive_relative(value: object) -> str:
    """Validate portable manifest paths before any filesystem access."""
    if not isinstance(value, str) or not value or '\\' in value or '\x00' in value:
        raise ValueError(f'Unsafe backup manifest path: {value!r}')
    path = PurePosixPath(value)
    if path.is_absolute() or not path.parts or '..' in path.parts or PureWindowsPath(value).drive:
        raise ValueError(f'Unsafe backup manifest path: {value!r}')
    return path.as_posix()


def _archive_album_source(value: object) -> str:
    """The source volume's root is an album identity, never a file path."""
    return '.' if value == '.' else _archive_relative(value)


def _archived_scan_errors(manifest):
    """Carry forward inventory gaps, independently of past conversion failures."""
    if 'scan_errors' in manifest:
        return list(manifest['scan_errors']), dict(manifest.get('scan_error_sources', {}))
    # Earlier schema-1 backups put scan failures in both warnings and errors.
    # Match the original walk diagnostics too, in case warnings were omitted.
    warnings = set(manifest.get('warnings', []))
    prefixes = ('Could not scan ', 'Could not inspect ', 'Skipped symbolic link: ', 'Skipped non-regular file: ')
    errors = [message for message in manifest.get('errors', [])
              if message in warnings or message.startswith(prefixes)]
    sources = {}
    root = str(manifest.get('source') or '').replace('\\', '/').rstrip('/')
    for message in errors:
        if message.startswith('Could not scan '):
            path = message.removeprefix('Could not scan ').rsplit(': ', 1)[0].replace('\\', '/')
            if root and path.startswith(root + '/'):
                sources[message] = path[len(root) + 1:]
    return errors, sources


def _scan_archive(source: Path, progress, cancel) -> BackupPlan:
    """Plan from verified archival originals, retaining their original identities."""
    from .backup import _contained, _load_manifest
    from .manifest import validate_manifest
    from .metadata import load_metadata

    try:
        manifest = _load_manifest(source)
    except (AttributeError, TypeError) as exc:
        raise ValueError('Unrecognized backup manifest') from exc
    replacements, album_folders = validate_manifest(manifest, cancel)
    metadata_root = _contained(source, '_metadata/original')
    catalog = load_metadata(metadata_root) if metadata_root.is_dir() else None
    warnings = list(catalog.warnings) if catalog else ['No archived Mark IV database found; using backup metadata.']
    scan_errors, scan_error_sources = _archived_scan_errors(manifest)
    incomplete = bool(scan_errors or manifest.get('status', 'complete') != 'complete'
                      or (source / '.incomplete').exists())
    if incomplete:
        warnings.append(SOURCE_ARCHIVE_WARNING)
    unavailable = []
    files = []
    album_members = defaultdict(list)
    for record in manifest['files']:
        check_cancel(cancel)
        original = _archive_relative(record.get('original_source') or record['source'])
        destination = _archive_relative(record['destination'])
        tags = dict(record.get('metadata', {}))
        if catalog:
            tags.update({k: v for k, v in catalog.tracks.get(original, {}).items() if v not in (None, '')})
        # Isolate unsafe files without substituting generated derivatives.
        # Manifest syntax and identity checks above remain fatal.
        chosen = record
        try:
            path = _contained(source, destination)
            if record.get('status') in {'replaced', 'replacement_pending'} and not path.exists():
                chosen = replacements[record['replacement']]
                destination = _archive_relative(chosen.get('destination'))
                path = _contained(source, destination)
            if chosen.get('status') not in {'verified', 'replaced', 'replacement_pending'}:
                raise ValueError('File was not verified during backup')
            digest = chosen.get('sha256')
            if not isinstance(digest, str) or re.fullmatch(r'[0-9a-fA-F]{64}', digest) is None:
                raise ValueError('File has no valid archived SHA-256 checksum')
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                raise ValueError('Not a regular backup file')
            if info.st_size != chosen.get('size'):
                raise ValueError('Size does not match the backup manifest')
        except (OSError, ValueError) as exc:
            message = f'{destination}: {exc}'
            scan_errors.append(message)
            scan_error_sources[message] = original
            unavailable.append(UnavailableSource(
                original, record.get('kind') or _extension_kind(Path(original)), tags.get('add_file', ''),
            ))
            continue
        if catalog:
            original_album = str(PurePosixPath(original).parent)
            while original_album != '.':
                album_tags = catalog.albums.get(original_album)
                if album_tags:
                    if not tags.get('cd_id'):
                        tags['cd_id'] = album_tags.get('cd_id', '')
                    break
                original_album = str(PurePosixPath(original_album).parent)
        kind, convertible = _classify(path, chosen.get('kind'))
        files.append(PlannedFile(destination, destination, info.st_size, kind, tags,
                                 info.st_mtime_ns, convertible,
                                 original, digest.lower()))
        if record['source'] in album_folders:
            album_members[album_folders[record['source']]].append(files[-1])
    if not any(item.kind != 'Metadata' for item in files):
        raise ValueError('No verified music or album assets were found in this backup.')
    albums = []
    assigned = set()
    for record in manifest.get('albums', []):
        check_cancel(cancel)
        if record.get('source') == record.get('destination') == '':
            continue
        folder = _archive_relative(record.get('destination'))
        original = _archive_album_source(record.get('metadata', {}).get('original_source') or record.get('source'))
        members = album_members[record['destination']]
        if not members:
            continue
        tags = dict(record.get('metadata', {}))
        if catalog:
            tags.update({k: v for k, v in catalog.albums.get(original, {}).items() if v not in (None, '')})
        tags['original_source'] = original
        for item in members:
            if not item.metadata.get('cd_id'):
                item.metadata['cd_id'] = tags.get('cd_id', '')
        albums.append(Album(str(record.get('name') or Path(folder).name),
                            str(record.get('category') or Path(folder).parts[0]),
                            len(members), sum(item.size for item in members), folder, folder, tags))
        assigned.update(item.source for item in members)
    # Older manifests may lack album summaries. Keep every verified original.
    remaining = defaultdict(list)
    for item in files:
        if item.kind != 'Metadata' and item.source not in assigned:
            remaining[Path(item.destination).parent.as_posix()].append(item)
    for folder, members in sorted(remaining.items()):
        albums.append(Album(Path(folder).name, Path(folder).parts[0], len(members),
                            sum(item.size for item in members), folder, folder))
    warnings.extend(scan_errors)
    links = list(catalog.sync_links) if catalog else []
    if progress:
        progress({'event': 'scan_complete', 'message': f'Found {len(albums)} albums and {len(files)} files.',
                  'completed': len(files), 'total': len(files)})
    return BackupPlan(source, files, albums, warnings, sum(item.size for item in files), scan_errors, links,
                      source_backup=True, scan_error_sources=scan_error_sources, unavailable_sources=unavailable,
                      source_archive_incomplete=incomplete)


def scan_library(source: Path, progress=None, cancel=None) -> BackupPlan:
    """Read every songs/ file, known music elsewhere, and original metadata.

    No files are executed, changed, converted, or deduplicated. Unrecognized files
    in the music library are retained because they can be playback dependencies.
    """
    from .metadata import load_metadata
    from .tags import read_folder_tags, read_music_title

    source = Path(source).expanduser().resolve(strict=True)
    check_cancel(cancel)
    if source.is_dir() and not (source / 'songs').exists() and (source / 'manifest.json').exists():
        if progress:
            progress({'event': 'scan', 'message': 'Reading the archived music catalog…'})
        return _scan_archive(source, progress, cancel)
    if not source.is_dir() or not (source / 'songs').is_dir():
        raise ValueError('Select a Mark IV data volume containing the songs folder, or an existing Mark IV backup.')
    if is_link(source / 'songs'):
        raise ValueError('The songs folder must be a real directory, not a symbolic link.')
    check_cancel(cancel)
    if progress:
        progress({'event': 'scan', 'message': 'Reading the music catalog…'})
    catalog = load_metadata(source)
    warnings = list(catalog.warnings)
    check_cancel(cancel)
    evidence = set(catalog.evidence_files)
    scan_errors = []
    scan_error_sources = {}
    inventory = list(_walk(source, scan_errors, cancel, error_sources=scan_error_sources))
    warnings.extend(scan_errors)
    selected = []
    for path, st in inventory:
        rel = path.relative_to(source)
        # Catalog schemas are evidence rather than a music album.
        metadata = rel.as_posix() in evidence or rel.parts[:2] == ('songs', 'tool')
        if metadata or rel.parts[0] == 'songs' or path.suffix.lower() in MUSIC_EXTENSIONS:
            selected.append((rel, st, metadata))
    if not any(not metadata for _, _, metadata in selected):
        raise ValueError('No music or album assets were found in this volume.')

    groups = defaultdict(list)
    metadata_files = []
    for rel, st, is_metadata in selected:
        if is_metadata:
            metadata_files.append((rel, st))
            continue
        parts = rel.parts
        if parts[:4] == ('songs', 'pspg', 'archive', 'cache') and len(parts) > 5:
            album_dir = Path(*parts[:5])
            category = 'PianoSoft presentations'
        elif parts[0] == 'songs' and len(parts) >= 4:
            album_dir = Path(*parts[:3])
            category = CATEGORIES.get(parts[1], safe_name(parts[1].title()))
        elif parts[0] == 'songs':
            album_dir = rel.parent
            category = 'Other music'
        else:
            album_dir = rel.parent
            category = 'Imports'
        groups[(album_dir, category)].append((rel, st))

    files = []
    albums = []
    # Files and directories occupy the same portable destination namespace.
    used = {'_metadata', '_metadata/original'}
    category_folders = {}
    presentations = {f"pianosoft{tags.get('song_id')}": tags for path, tags in catalog.tracks.items()
                     if path.startswith('songs/pianosoft/') and path.lower().endswith('.pspg')}
    for (album_dir, category), members in sorted(groups.items(), key=lambda x: str(x[0])):
        check_cancel(cancel)
        try:
            side_album, side_tracks = read_folder_tags(source / album_dir)
        except (OSError, ValueError) as exc:
            side_album, side_tracks = {}, {}
            warnings.append(f'Could not read album index {album_dir}: {exc}')
        db_album = catalog.albums.get(album_dir.as_posix(), {})
        album_name = db_album.get('title') or side_album.get('title')
        # A presentation cache refers to the same PianoSoft package in the catalog.
        if not album_name and category == 'PianoSoft presentations':
            album_name = presentations.get(album_dir.name, {}).get('title')
        album_name = album_name or (f'{category} {album_dir.name}' if album_dir.name.isdigit() else album_dir.name)
        if category not in category_folders:
            category_folders[category] = _unique(Path(category), used)
        dest_folder = _unique(category_folders[category] / safe_name(album_name), used)
        directories = _directory_destinations(
            dest_folder, (rel.relative_to(album_dir) for rel, _ in members), used, cancel,
        )
        # Share title/order between audio and MIDI companions with the same stem.
        track_tags = {}
        folder_tags = {album_dir: side_tracks}
        for rel, _ in members:
            if rel.parent not in folder_tags:
                try:
                    _, folder_tags[rel.parent] = read_folder_tags(source / rel.parent)
                except (OSError, ValueError) as exc:
                    folder_tags[rel.parent] = {}
                    warnings.append(f'Could not read song index {rel.parent}: {exc}')
            tags = dict(folder_tags[rel.parent].get(rel.name, {}))
            if not tags.get('title') and rel.suffix.lower() in {'.mid', '.midi'}:
                try:
                    title = read_music_title(source / rel)
                    if title:
                        tags.update(title=title, metadata_source='MIDI title')
                except (OSError, ValueError) as exc:
                    warnings.append(f'Could not read song title {rel}: {exc}')
            if tags:
                track_tags.setdefault((rel.parent, rel.stem.casefold()), {}).update(tags)
        # Database labels outrank every sidecar, regardless of filename sorting.
        for rel, _ in members:
            tags = {k: v for k, v in catalog.tracks.get(rel.as_posix(), {}).items() if v is not None and v != ''}
            if tags:
                track_tags.setdefault((rel.parent, rel.stem.casefold()), {}).update(tags)
        named_groups = {}
        reserved_names = set()
        next_suffix = {}
        companion_suffixes = defaultdict(set)
        for rel, _ in members:
            if rel.suffix.lower() in MUSIC_EXTENSIONS:
                companion_suffixes[(rel.parent, rel.stem.casefold())].add(rel.suffix)
        for rel, st in members:
            check_cancel(cancel)
            tags = dict(track_tags.get((rel.parent, rel.stem.casefold()), {}))
            tags.update({k: v for k, v in catalog.tracks.get(rel.as_posix(), {}).items() if v is not None and v != ''})
            title = tags.get('title')
            if not title and rel.suffix.lower() in {'.mid', '.midi'}:
                try:
                    title = read_music_title(source / rel)
                except (OSError, ValueError) as exc:
                    warnings.append(f'Could not read song title {rel}: {exc}')
                if title:
                    tags.update(title=title, metadata_source='MIDI title')
            if not title:
                title = rel.stem
                tags.setdefault('metadata_source', 'Original filename')
            nested = rel.relative_to(album_dir)
            parent = directories[nested.parent]
            # Presentation scripts refer to exact asset names; retain their layout.
            if category == 'PianoSoft presentations' or rel.suffix.lower() not in MUSIC_EXTENSIONS:
                destination = parent / safe_name(nested.name)
            else:
                number = tags.get('track_number')
                prefix = f'{int(number):02d} - ' if str(number).isdigit() and int(number) > 0 else ''
                stem = safe_name(prefix + str(title))
                group = (rel.parent, rel.stem.casefold(), stem)
                if group not in named_groups:
                    suffixes = companion_suffixes[(rel.parent, rel.stem.casefold())]
                    # A rejected name stays occupied. A different set of
                    # companion extensions can still use an earlier number.
                    key = (_path_key(parent / stem), frozenset(s.casefold() for s in suffixes))
                    number = next_suffix.get(key, 1)
                    while True:
                        candidate = stem if number == 1 else f'{stem} ({number})'
                        names = [_path_key(parent / (candidate + suffix)) for suffix in suffixes]
                        number += 1
                        if not any(name in used or name in reserved_names for name in names):
                            break
                    next_suffix[key] = number
                    named_groups[group] = candidate
                    reserved_names.update(names)
                destination = parent / (named_groups[group] + rel.suffix)
            destination = _unique(destination, used)
            tags.update(album=str(album_name), category=category, title=str(title),
                        original_filename=rel.name)
            if not tags.get('cd_id'):
                tags['cd_id'] = db_album.get('cd_id', '')
            kind, convertible = _classify(source / rel)
            files.append(PlannedFile(rel.as_posix(), destination.as_posix(), st.st_size,
                                     kind, tags, st.st_mtime_ns, convertible, rel.as_posix()))
        albums.append(Album(str(album_name), category, len(members),
                            sum(st.st_size for _, st in members), dest_folder.as_posix(),
                            album_dir.as_posix(), {**side_album, **{
                                key: value for key, value in db_album.items() if value not in (None, '')
                            }}))
    metadata_directories = _directory_destinations(
        Path('_metadata/original'), (rel for rel, _ in metadata_files), used, cancel,
    )
    for rel, st in sorted(metadata_files):
        check_cancel(cancel)
        dest = _unique(metadata_directories[rel.parent] / safe_name(rel.name), used)
        files.append(PlannedFile(rel.as_posix(), dest.as_posix(), st.st_size, 'Metadata', {}, st.st_mtime_ns,
                                 original_source=rel.as_posix()))
    if progress:
        progress({'event': 'scan_complete', 'message': f'Found {len(albums)} albums and {len(files)} files.',
                  'completed': len(files), 'total': len(files)})
    return BackupPlan(source, files, albums, warnings, sum(f.size for f in files), scan_errors,
                      list(catalog.sync_links), scan_error_sources=scan_error_sources)
