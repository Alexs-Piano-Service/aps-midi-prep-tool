# Copyright 2026 Alex's Piano Service LLC.
# SPDX-License-Identifier: Apache-2.0
"""Check schema-1 inventory and playback relationships before using any paths."""

from collections import Counter
from pathlib import PurePosixPath
import re

from ..audio_preparation import ENCODED_WAV, MIDI_MP3
from .library import _archive_album_source, _archive_relative, _path_key, check_cancel


_OUTPUTS = {'midi': {'MIDI': '.mid'}, MIDI_MP3: {'MIDI': '.mid', 'MP3': '.mp3'}, ENCODED_WAV: {'WAV': '.wav'}}
_REPLACED = {'replaced', 'replacement_pending'}
_VERIFIED = {'verified', 'referenced', *_REPLACED}


def _count(record, field, actual):
    # Older manifests may lack summaries. Reconcile every counter provided.
    if field in record and (type(record[field]) is not int or record[field] != actual):
        raise ValueError(f'Inconsistent backup {field} for {record.get("destination", "collection")}: '
                         f'expected {actual}, recorded {record[field]!r}')


def _album_membership(albums, files, cancel):
    """Assign each original to its closest album once, including nested imports."""
    folders, sources = {}, {}
    for album in albums:
        check_cancel(cancel)
        if not isinstance(album, dict) or not isinstance(album.get('metadata', {}), dict):
            raise ValueError('Unrecognized backup album record')
        if album.get('source') == album.get('destination') == '':
            if len(albums) == 1:
                members = [record for record in files if record.get('kind') != 'Metadata']
                _count(album, 'file_count', len(members))
                _count(album, 'total_bytes', sum(record['size'] for record in members))
            continue  # Older summary-only albums have no path identities.
        folder = _archive_relative(album.get('destination'))
        if 'playback_destination' in album:
            _archive_relative(album['playback_destination'])
        source = _archive_album_source(album.get('metadata', {}).get('original_source') or album.get('source'))
        key = _path_key(PurePosixPath(folder))
        if source in sources or key in folders:
            raise ValueError(f'Ambiguous duplicate backup album record: {source}')
        folders[key] = album
        sources[source] = album
    counts, sizes = Counter(), Counter()
    membership = {}
    for record in files:
        if record.get('kind') == 'Metadata' or not folders:
            continue
        check_cancel(cancel)
        original = PurePosixPath(record.get('original_source') or record['source'])
        album = next((sources[p.as_posix()] for p in original.parents
                      if p.as_posix() in sources and (p.parts or p == original.parent)), None)
        destination = PurePosixPath(record['destination'])
        if album is None:
            album = next((folders[_path_key(p)] for p in destination.parents if _path_key(p) in folders), None)
        if album is not None:
            folder = album['destination']
            # Reopened archives can use a replacement outside the original album.
            if record.get('status') != 'referenced' and PurePosixPath(folder) not in destination.parents:
                raise ValueError(f'Unexpected backup album destination: {destination}')
            counts[folder] += 1
            sizes[folder] += record['size']
            membership[record['source']] = folder
    for album in folders.values():
        _count(album, 'file_count', counts[album['destination']])
        _count(album, 'total_bytes', sizes[album['destination']])
    return membership


def _check_playback(record, outcome, operation, originals, derivatives, claimed, options):
    source = record['source']
    legacy = operation == 'audio_decode'
    output = MIDI_MP3 if legacy else outcome.get('format')
    destinations = outcome.get('destinations')
    expected = _OUTPUTS.get(output) if isinstance(output, str) else None
    if not expected or not isinstance(destinations, list) or len(destinations) != len(expected):
        raise ValueError(f'Incomplete playback destinations for {source}')
    audio_source = None
    if legacy:
        conversion = 'Yamaha encoded audio to MIDI/MP3'
    elif output == 'midi':
        conversion = 'Verified standalone MIDI playback copy'
        if outcome.get('association', 'solo_midi') != 'solo_midi':
            raise ValueError(f'Inconsistent standalone MIDI association for {source}')
    else:
        conversion = f'Mark IV playback to {output}'
        audio = originals.get(_archive_relative(outcome.get('audio_source')))
        if (audio is None or audio.get('status') not in _VERIFIED
                or PurePosixPath(audio['source']).suffix.lower() not in {'.wav', '.mp3'}
                or options.get('audio_output', output) != output
                or (audio is record) != (outcome.get('association') == 'embedded_control')):
            raise ValueError(f'Missing or inconsistent playback audio source for {source}')
        audio_source = audio['source']
    kinds, stems = set(), set()
    for destination in destinations:
        destination = _archive_relative(destination)
        derivative = derivatives.get(destination, {})
        path = PurePosixPath(destination)
        kind = derivative.get('kind')
        if (destination in claimed or derivative.get('status') != 'verified'
                or derivative.get('source') != source or derivative.get('original') != record['destination']
                or derivative.get('conversion') != conversion or expected.get(kind) != path.suffix.lower()
                or derivative.get('audio_source') != audio_source):
            raise ValueError(f'Missing or inconsistent playback derivative for {source}: {destination}')
        claimed.add(destination)
        kinds.add(kind)
        stems.add(path.with_suffix(''))
    if kinds != expected.keys() or len(stems) != 1:
        raise ValueError(f'Incomplete playback pair for {source}')


def _check_record(record, label):
    if (not isinstance(record, dict) or not isinstance(record.get('metadata', {}), dict)
            or any(not isinstance(record.get(key, ''), str)
                   for key in ('source', 'original_source', 'kind', 'status', 'conversion'))):
        raise ValueError(f'Unrecognized backup {label} record')
    if 'size' in record and (type(record['size']) is not int or record['size'] < 0):
        raise ValueError(f'Invalid backup {label} size')


def validate_manifest(manifest, cancel=None):
    """Return derivative and album indexes after checking the replayed manifest.

    File availability and hashes are checked by the caller. In particular, a
    missing original is recoverable, but duplicate identities are ambiguous
    even if one of the corresponding files no longer exists.
    """
    files, albums = manifest['files'], manifest.get('albums', [])
    options = manifest.get('options', {})
    if not isinstance(albums, list) or not isinstance(options, dict):
        raise ValueError('Unrecognized backup album records or options')
    for field in ('errors', 'warnings', 'conversion_errors', 'scan_errors'):
        if not isinstance(manifest.get(field, []), list) or any(not isinstance(v, str) for v in manifest.get(field, [])):
            raise ValueError(f'Unrecognized backup {field}')
    error_sources = manifest.get('scan_error_sources', {})
    if not isinstance(error_sources, dict) or any(not isinstance(v, str) for v in error_sources.values()):
        raise ValueError('Unrecognized backup scan error sources')
    complete = manifest.get('status') == 'complete'
    if complete and any(manifest.get(field) for field in ('errors', 'conversion_errors', 'scan_errors')):
        raise ValueError('Backup marked complete with unresolved errors')
    references = options.get('source_backup') is True or options.get('archival_mode') is False
    sources, originals, destinations = {}, {}, set()
    for record in files:
        check_cancel(cancel)
        _check_record(record, 'file')
        source = _archive_relative(record.get('source'))
        original = _archive_relative(record.get('original_source') or source)
        destination = _path_key(PurePosixPath(_archive_relative(record.get('destination'))))
        if source in sources or original in originals or destination in destinations:
            raise ValueError(f'Ambiguous duplicate backup file record: {original}')
        if 'size' not in record:
            raise ValueError(f'Missing backup file size: {source}')
        if record.get('status') == 'referenced' and not references:
            raise ValueError(f'Invalid original archive reference: {source}')
        sources[source] = originals[original] = record
        destinations.add(destination)
    membership = _album_membership(albums, files, cancel)
    playback_folders = {album['destination']: album['playback_destination']
                        for album in albums if 'playback_destination' in album}
    derivatives = {}
    if references:
        destinations.clear()  # Remote provenance and local outputs have distinct roots.
    for record in manifest.get('derivatives', []):
        check_cancel(cancel)
        _check_record(record, 'derivative')
        destination = _archive_relative(record.get('destination'))
        if record.get('kind') != 'Yamaha catalog':
            source = _archive_relative(record.get('source'))
            if source not in sources:
                raise ValueError(f'Missing backup derivative source: {source}')
            folder = playback_folders.get(membership.get(source))
            if folder and PurePosixPath(destination).parent != PurePosixPath(folder):
                raise ValueError(f'Unexpected playback destination: {destination}')
        key = _path_key(PurePosixPath(destination))
        if key in destinations:
            raise ValueError(f'Duplicate backup derivative destination: {destination}')
        destinations.add(key)
        derivatives[destination] = record

    counts = Counter()
    claimed = set()
    for record in files:
        check_cancel(cancel)
        status = record.get('status')
        counts['total_bytes'] += record['size']
        counts['verified'] += status in _VERIFIED
        counts['copied'] += not references and (status in _VERIFIED or bool(record.get('sha256')))
        if status in _REPLACED:
            replacement = derivatives.get(_archive_relative(record.get('replacement')), {})
            if (options.get('convert_eseq') is not True or options.get('keep_originals') is not False
                    or not re.fullmatch(r'[0-9a-fA-F]{64}', str(record.get('sha256', '')))
                    or replacement.get('original') != record['destination']
                    or replacement.get('source') != record['source'] or replacement.get('kind') != 'MIDI'
                    or replacement.get('conversion', 'E-SEQ to MIDI') != 'E-SEQ to MIDI'
                    or replacement.get('status') != 'verified'):
                raise ValueError(f'{record["source"]}: Original has no verified MIDI replacement')
        for operation, success in (('audio_decode', 'decoded'), ('playback_prepare', 'prepared')):
            if operation not in record:
                continue
            outcome = record[operation]
            if not isinstance(outcome, dict):
                raise ValueError(f'Unrecognized {operation} record')
            if outcome.get('status') == success:
                _check_playback(record, outcome, operation, originals, derivatives, claimed, options)
                counts['decoded'] += 1
            elif outcome.get('status') == 'skipped':
                counts['audio_skipped'] += 1
            elif complete and outcome.get('status') != 'not_applicable':
                raise ValueError(f'Unfinished playback association for {record["source"]}')

    converted = set()
    for destination, record in derivatives.items():
        check_cancel(cancel)
        conversion = record.get('conversion', '')
        if conversion == 'E-SEQ to MIDI':
            original = sources.get(record.get('source'), {})
            if (not original or record.get('original') != original.get('destination')
                    or record.get('kind') != 'MIDI' or record['source'] in converted):
                raise ValueError(f'Inconsistent MIDI conversion: {destination}')
            converted.add(record['source'])
            counts['converted'] += record.get('status') == 'verified'
        elif complete and record.get('kind') in {'MIDI', 'MP3', 'WAV'} and conversion and destination not in claimed:
            raise ValueError(f'Unassociated playback derivative: {destination}')
    for field in ('total_bytes', 'verified', 'copied', 'converted', 'decoded', 'audio_skipped'):
        _count(manifest, field, counts[field])
    return derivatives, membership
