# Copyright 2026 Alex's Piano Service LLC.
# SPDX-License-Identifier: Apache-2.0
"""Recognize verified Demo/PianoSoft mirrors without guessing from titles."""

from collections import defaultdict
from pathlib import PurePosixPath
import re
import unicodedata

from .library import MUSIC_EXTENSIONS, check_cancel


def _normalized(value):
    return unicodedata.normalize('NFC', value).casefold()


def _relative_parts(value):
    if not isinstance(value, str) or not value or '\\' in value or '\x00' in value:
        return None
    path = PurePosixPath(value)
    if path.is_absolute() or '..' in path.parts or not path.parts:
        return None
    return tuple(_normalized(part) for part in path.parts)


def _metadata(record, *, album=False):
    metadata = record.get('metadata', {})
    if not isinstance(metadata, dict):
        return None
    # Collection labels and cached durations do not affect preparation. The
    # original-filename distinction does affect title selection for catalogs.
    ignored = {'category', 'length', 'metadata_source'}
    if album:
        ignored.add('original_source')  # Original album identity survives archive renaming.
    return ({key: value for key, value in metadata.items() if key not in ignored},
            metadata.get('metadata_source') == 'Original filename')


def _verified(record):
    return (record.get('status') in {'verified', 'referenced'}
            and isinstance(record.get('size'), int) and record['size'] >= 0
            and isinstance(record.get('kind'), str) and bool(record['kind'])
            and isinstance(record.get('sha256'), str)
            and re.fullmatch(r'[0-9a-fA-F]{64}', record['sha256']) is not None
            and _relative_parts(record.get('source')) is not None)


def find_mirrored_albums(albums, records, *, scan_errors=(), scan_error_sources=None,
                         sync_links=(), cancel=None):
    """Return proven duplicate albums and source aliases from verified records.

    This pure comparison only recognizes ``songs/demo/N`` mirrored under
    ``songs/pianosoft/N`` with the same album name and complete file inventory.
    Demo-only PDISK/PSONG catalogs are retained; unique or differing PianoSoft
    catalogs prevent consolidation. Every other file and relevant metadata
    must match. Unknown scan failures and involved synchronization links keep
    albums separate. Inputs are never modified.

    Each returned dictionary has ``album`` (duplicate planned destination),
    ``canonical_album`` (Demo planned destination), and ``sources`` mapping
    duplicate source identities to canonical identities. Callers retain all
    original records and hashes, and only exclude aliases from playback work.
    """
    check_cancel(cancel)
    scan_error_sources = scan_error_sources or {}
    if any(not scan_error_sources.get(error) for error in scan_errors):
        return []  # An incomplete inventory cannot prove a whole-album mirror.
    errors = [_relative_parts(source) for source in scan_error_sources.values()]
    if any(parts is None for parts in errors):
        return []
    by_identity = defaultdict(list)
    destinations = defaultdict(int)
    for album in albums:
        check_cancel(cancel)
        if not isinstance(album, dict):
            return []
        metadata = album.get('metadata', {})
        if not isinstance(metadata, dict):
            continue
        identity = _relative_parts(metadata.get('original_source') or album.get('source'))
        destination = _relative_parts(album.get('destination'))
        if destination:
            destinations[destination] += 1
        if (identity and len(identity) == 3 and identity[:2] in {
                ('songs', 'demo'), ('songs', 'pianosoft')} and identity[2].isdigit()):
            by_identity[identity].append(album)

    originals = []
    source_counts = defaultdict(int)
    for record in records:
        check_cancel(cancel)
        if not isinstance(record, dict):
            return []
        original = _relative_parts(record.get('original_source') or record.get('source'))
        source = _relative_parts(record.get('source'))
        if original is None or source is None:
            return []
        source_counts[source] += 1
        originals.append((original, record))

    from .playback import _source_path

    linked_paths, linked_discs = [], set()
    for link in sync_links:
        check_cancel(cancel)
        if not isinstance(link, dict):
            return []
        for field in ('midi_path', 'wave_path'):
            path = _source_path(link.get(field))
            if path:
                parts = _relative_parts(path)
                if parts is None:
                    return []
                linked_paths.append(parts)
        linked_discs.update(value for field in ('miditoc', 'cdtoc')
                            if isinstance(value := link.get(field), str) and value)

    def inventory(identity):
        if any(parts[:len(identity)] == identity or identity[:len(parts)] == parts
               for parts in errors):
            return None
        if any(parts[:len(identity)] == identity for parts in linked_paths):
            return None
        files, catalogs = {}, {}
        for original, record in originals:
            check_cancel(cancel)
            if not original or original[:len(identity)] != identity:
                continue
            if len(original) <= len(identity) or not _verified(record) or _metadata(record) is None:
                return None
            if source_counts[_relative_parts(record['source'])] != 1:
                return None
            metadata = record.get('metadata', {})
            cd_id = metadata.get('cd_id')
            if cd_id and (not isinstance(cd_id, str) or cd_id in linked_discs):
                return None
            relative = original[len(identity):]
            if relative in files or relative in catalogs:
                return None  # Case/normalization aliases are ambiguous.
            target = catalogs if relative[-1] in {'pdisk.mng', 'psong.mng'} else files
            target[relative] = record
        if not files or not any(PurePosixPath(*relative).suffix.lower() in MUSIC_EXTENSIONS
                                for relative in files):
            return None
        return files, catalogs

    aliases = []
    for identity, canonical_albums in sorted(by_identity.items()):
        check_cancel(cancel)
        if identity[1] != 'demo' or len(canonical_albums) != 1:
            continue
        duplicate_identity = ('songs', 'pianosoft', identity[2])
        duplicate_albums = by_identity.get(duplicate_identity, [])
        if len(duplicate_albums) != 1:
            continue
        canonical, duplicate = canonical_albums[0], duplicate_albums[0]
        if (not isinstance(canonical.get('name'), str) or not isinstance(duplicate.get('name'), str)
                or _normalized(canonical['name'].strip()) != _normalized(duplicate['name'].strip())
                or not canonical['name'].strip()
                or _metadata(canonical, album=True) != _metadata(duplicate, album=True)
                or destinations.get(_relative_parts(canonical.get('destination'))) != 1
                or destinations.get(_relative_parts(duplicate.get('destination'))) != 1):
            continue
        left, right = inventory(identity), inventory(duplicate_identity)
        if left is None or right is None:
            continue
        canonical_files, canonical_catalogs = left
        duplicate_files, duplicate_catalogs = right
        if (canonical_files.keys() != duplicate_files.keys()
                or not duplicate_catalogs.keys() <= canonical_catalogs.keys()):
            continue

        def same_content(first, second):
            return (first.get('kind') == second.get('kind') and first['size'] == second['size']
                    and first['sha256'].lower() == second['sha256'].lower())

        if any(not same_content(record, duplicate_files[relative])
               or _metadata(record) != _metadata(duplicate_files[relative])
               for relative, record in canonical_files.items()):
            continue
        if any(not same_content(record, canonical_catalogs[relative])
               for relative, record in duplicate_catalogs.items()):
            continue
        canonical_records = canonical_files | canonical_catalogs
        duplicate_records = duplicate_files | duplicate_catalogs
        aliases.append({
            'album': duplicate['destination'], 'canonical_album': canonical['destination'],
            'sources': {record['source']: canonical_records[relative]['source']
                        for relative, record in duplicate_records.items()},
        })
    return aliases
