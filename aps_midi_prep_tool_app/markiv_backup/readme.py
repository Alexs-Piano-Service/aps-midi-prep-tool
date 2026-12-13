# Copyright 2026 Alex's Piano Service LLC.
# SPDX-License-Identifier: Apache-2.0
"""Owner-facing collection notes, generated from the saved preparation results."""

from collections import defaultdict
from pathlib import PurePosixPath
import re
import textwrap

from . import APP_NAME, COMPANY_NAME
from .library import SOURCE_ARCHIVE_WARNING
from ..app_info import APP_DISPLAY_VERSION


def _line(value):
    return ' '.join(str(value or '').split())


def _path(value):
    return str(value or '').replace('\\', '/')


def _record_label(record, albums):
    metadata = record.get('metadata', {})
    sources = {_path(record.get(key)) for key in ('source', 'original_source')}
    matches = []
    for album in albums:
        for identity in (album.get('source'), album.get('metadata', {}).get('original_source')):
            identity = _path(identity).rstrip('/')
            if identity and any(source.startswith(identity + '/') for source in sources):
                matches.append((len(identity), album))
    album = max(matches, key=lambda item: item[0])[1] if matches else {}
    folder = album.get('playback_destination') or album.get('name') or metadata.get('album')
    title = metadata.get('title') or PurePosixPath(_path(record.get('source'))).name
    track = metadata.get('track_number')
    label = f'Track {track}: {title}' if track is not None else title
    return _line(f'{folder} / {label}' if folder else label) or 'Collection file'


def _report_entries(manifest, messages):
    """Use album/song labels and remove workstation paths from error details."""
    albums = manifest.get('albums', [])
    identities = {}
    source_root = str(manifest.get('source') or '').rstrip('/\\')
    for record in manifest.get('files', []):
        label = _record_label(record, albums)
        for key in ('source', 'original_source', 'destination'):
            identity = str(record.get(key) or '')
            if identity:
                identities.setdefault(identity, label)
                if source_root:
                    identities.setdefault(source_root + '/' + identity, label)
                    identities.setdefault(source_root + '\\' + identity.replace('/', '\\'), label)
    ordered = sorted(identities, key=len, reverse=True)

    def clean(message):
        text = _line(message)
        source = manifest.get('scan_error_sources', {}).get(message)
        if source and text.startswith('Could not scan '):
            # Reopened archives have a different root. Show the affected
            # album without disclosing the previous workstation's path.
            text = f'Could not scan {_line(source)}: {text.rsplit(": ", 1)[-1]}'
        for identity in ordered:
            text = text.replace(identity, identities[identity])
        if source_root:
            text = text.replace(source_root, '[source collection]')
        # Python filesystem exceptions normally quote paths. Also handle bare
        # POSIX, Windows and UNC paths in external converter error messages.
        text = re.sub(r'''(['"])(?:/|[A-Za-z]:[\\/]|\\\\).*?\1''', '[file]', text)
        text = re.sub(r'(?<![\w:])(?:[A-Za-z]:[\\/]|\\\\|/)[^\s,;]+', '[file]', text)
        return text

    entries = []
    seen = set()
    for message in messages:
        message = _line(message)
        if not message or message in seen:
            continue
        seen.add(message)
        label = ''
        detail = message
        for identity in ordered:
            if message.startswith(identity + ':'):
                label = identities[identity]
                detail = message[len(identity) + 1:].strip()
                break
        key_error = re.search(r'Could not decode key with (\d+) (flats|sharps) and mode (\d+)', detail)
        if key_error:
            count, accidentals, mode = key_error.groups()
            accidental = accidentals.rstrip('s') if count == '1' else accidentals
            detail = (f'Invalid MIDI key-signature metadata ({count} {accidental}; mode {mode}). '
                      'The song could not be prepared.')
        elif 'This MIDI lacks the two Smart PianoSoft CD fingerprints.' in detail:
            detail = ('Missing the two required Smart PianoSoft CD fingerprints. '
                      'Playback metadata could not be validated, so the song was not prepared.')
        entries.append((label, clean(detail)))
    return entries


def playback_groups(manifest):
    """Yield each source's outputs and completion state for catalogs and notes."""
    # A verified MIDI half of a failed pair is not a successfully prepared song.
    # Group by conversion because an archive may also contain an independent
    # E-SEQ conversion of the same performance.
    groups = defaultdict(list)
    for record in manifest.get('derivatives', []):
        if record.get('kind') in {'MIDI', 'MP3', 'WAV'}:
            groups[(record.get('source'), record.get('conversion'))].append(record)
    originals = {record.get('source'): record for record in manifest.get('files', [])}
    for (source, conversion), group in groups.items():
        original = originals.get(source, {})
        outcome = ({} if conversion == 'E-SEQ to MIDI' else
                   original.get('audio_decode' if conversion == 'Yamaha encoded audio to MIDI/MP3'
                                else 'playback_prepare', {}))
        complete = (all(record.get('status') == 'verified' for record in group)
                    and outcome.get('status', 'prepared') in {'prepared', 'decoded'})
        yield source, group, complete


def build_readme(manifest):
    """Describe actual output and every reported problem without local paths."""
    options = manifest.get('options', {})
    usb = options.get('archival_mode') is False
    status = str(manifest.get('status', 'incomplete'))
    errors = _report_entries(manifest, [*manifest.get('errors', []),
                                        *manifest.get('conversion_errors', [])])
    derivatives = [record for record in manifest.get('derivatives', [])
                   if record.get('status') == 'verified']
    playback = [record for record in derivatives if record.get('kind') in {'MIDI', 'MP3', 'WAV'}]
    songs = set()
    partial_files = 0
    for source, group, complete in playback_groups(manifest):
        if complete and any(record.get('kind') in {'MIDI', 'WAV'} for record in group):
            songs.add(source)
        elif not complete:
            partial_files += sum(record.get('status') == 'verified' for record in group)
    folders = {str(PurePosixPath(record['destination']).parent) for record in playback}
    catalogs = any(PurePosixPath(record['destination']).name.upper() in {'PDISK.MNG', 'PSONG.MNG'}
                   for record in derivatives)
    lines = [f'{APP_NAME} {APP_DISPLAY_VERSION}', f'Created by {COMPANY_NAME}.', '',
             'MARK IV USB MUSIC COLLECTION' if usb else 'MARK IV MUSIC ARCHIVE / PREPARED FILES',
             '', f'Status: {status.upper()}']

    def paragraph(text):
        lines.extend(textwrap.wrap(text, width=78, break_long_words=False, break_on_hyphens=False))

    def section(title):
        lines.extend(['', title, '-' * len(title)])

    if status == 'cancelled':
        paragraph('Preparation was cancelled before all work finished. Completed files are included; '
                  'this collection is incomplete.')
    elif status != 'complete':
        paragraph('Some preparation tasks did not finish successfully. Completed files are included, '
                  'but this is not a complete export of the selected collection.')
    else:
        paragraph('Preparation finished successfully. No preparation errors were reported.')
    if errors:
        problem_text = 'problem is' if len(errors) == 1 else 'problems are'
        paragraph(f'{len(errors)} {problem_text} listed below. File verification does not '
                  'mean every song could be prepared for playback.')

    if manifest.get('source_archive_incomplete'):
        section('SOURCE ARCHIVE INCOMPLETE')
        paragraph(SOURCE_ARCHIVE_WARNING + ' Only available, verified originals could be prepared.')

    if errors:
        section(f'PROBLEMS ({len(errors)})')
        for index, (label, detail) in enumerate(errors, 1):
            if index > 1:
                lines.append('')
            text = f'{label}\n{detail}' if label else detail
            indent = ' ' * (len(str(index)) + 2)
            for part_index, part in enumerate(text.splitlines()):
                lines.extend(textwrap.wrap(part, width=78,
                                           initial_indent=f'{index}. ' if part_index == 0 else indent,
                                           subsequent_indent=indent, break_long_words=False,
                                           break_on_hyphens=False))
    elif status not in {'complete', 'cancelled'}:
        section('WHY THIS COLLECTION IS INCOMPLETE')
        paragraph('The operation did not reach successful completion. No detailed error was recorded. '
                  'Ask the person who prepared this collection to review the preparation report.')

    section('INCLUDED FILES')
    if playback or usb or options.get('audio_output') or options.get('split_audio'):
        lines.extend([f'Prepared songs: {len(songs):,}', f'Playback files: {len(playback):,}',
                      f'Album folders with playback files: {len(folders):,}'])
        if manifest.get('converted'):
            lines.append(f'Legacy E-SEQ songs converted to MIDI: {manifest["converted"]:,}')
        paragraph('Song totals count completed performances; file totals count verified output. '
                  'A song with matching MIDI and MP3 files counts as one song and two files.')
        if partial_files:
            paragraph(f'{partial_files} verified file(s) belong to unfinished songs. Those files '
                      'are included in the file count, but the songs are not counted as prepared.')
    if not usb and not options.get('source_backup'):
        retained = sum(record.get('status') == 'verified' for record in manifest.get('files', []))
        lines.append(f'Retained original-format files: {retained:,}')
    if manifest.get('audio_skipped'):
        paragraph(f'Audio files without a playable piano performance: {manifest["audio_skipped"]:,}. '
                  'These were not included as prepared songs.')
    if manifest.get('duplicate_albums'):
        paragraph('Identical Demo/PianoSoft albums share one playback folder.')

    section('USING THIS COLLECTION')
    if usb:
        paragraph('Each album has its own folder. Copy the desired album folders to the USB stick. '
                  'Keep matching MIDI and MP3 filenames together in the same album folder.')
        paragraph('Diagnostics, original-format archives, and database copies are not included.')
    else:
        if not options.get('source_backup'):
            paragraph('Original-format files are organized by collection and album. This music '
                      'archive is not a bootable drive image or an automatic piano restore.')
        if playback:
            paragraph('Prepared files follow the collection and album organization. Separate '
                      'playback-format folders are used when needed. Keep matching MIDI and MP3 '
                      'files together.')
        if manifest.get('converted'):
            paragraph('Legacy E-SEQ conversions are saved as MIDI files beside the album files '
                      'or in Yamaha MIDI when cataloged output is selected.')
    if catalogs:
        paragraph('Keep PDISK.MNG and PSONG.MNG with their album files; they contain playback titles '
                  'and song order.')
    if playback:
        paragraph('Check playback on the intended piano before relying on the prepared songs.')

    warnings = _report_entries(manifest, [message for message in manifest.get('warnings', [])
                                         if message != SOURCE_ARCHIVE_WARNING and message not in manifest.get('errors', [])])
    if warnings:
        section('ADDITIONAL NOTES')
        for label, detail in warnings:
            paragraph(f'- {label}: {detail}' if label else f'- {detail}')
    section('PREPARATION RECORD')
    paragraph('manifest.json contains the detailed preparation and verification record. '
              'Verify Backup in APS MIDI Prep Tool checks the included files. '
              'An incomplete status remains visible even when all included files verify correctly.')
    return '\n'.join(lines) + '\n'
