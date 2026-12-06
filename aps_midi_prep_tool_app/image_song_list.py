"""Read song lists from disk images without preparing or modifying their files."""

from __future__ import annotations

from dataclasses import dataclass
import os
import posixpath
import uuid

from .catalog_inspection import INSPECTION_CATALOG_NAMES, read_catalog
from .eseq_converter import is_eseq_file
from .eseq_pianodir import (
    build_eseq_order_key_from_path, dos_filename_key, is_clavinova_mda_file,
    parse_pianodir_metadata, read_eseq_order_key_from_file,
)
from .floppy_image import FloppyImageSession, FloppyOperationCancelled
from .midi_metadata import (
    probe_midi_file_type, read_eseq_title_from_file, read_first_title_from_midi,
)
from .yamaha_catalogs import yamaha_metadata_from_pianodir_bytes


@dataclass(frozen=True)
class ImageSong:
    path: str
    title: str
    format_label: str
    track_number: int


@dataclass(frozen=True)
class ImageSongFolder:
    path: str
    album_title: str = ""
    catalog_number: str = ""
    catalog_files: tuple[str, ...] = ()
    songs: tuple[ImageSong, ...] = ()
    other_files: tuple[str, ...] = ()


@dataclass(frozen=True)
class ImageSongListResult:
    source_path: str
    folders: tuple[ImageSongFolder, ...] = ()
    warnings: tuple[str, ...] = ()
    error: str = ""

    @property
    def songs(self):
        return tuple(song for folder in self.folders for song in folder.songs)


def _check_cancelled(cancel_callback):
    if cancel_callback is not None and cancel_callback():
        raise FloppyOperationCancelled("Operation cancelled.")


def _extract_file(session, image_path, cancel_callback):
    """Use the cancellable extraction path, including its mtools fallback."""
    _check_cancelled(cancel_callback)
    if session.virtual_files:
        extracted = session.extract_file(image_path)
    else:
        name = posixpath.basename(image_path.replace("\\", "/"))
        extracted = os.path.join(session.extracted_dir, f"{uuid.uuid4().hex}_{name}")
        session._extract_from_image(
            session.working_img_path, image_path, extracted,
            cancel_callback=cancel_callback,
        )
    _check_cancelled(cancel_callback)
    return extracted


def _fallback_title(image_path):
    return posixpath.splitext(posixpath.basename(image_path))[0]


def _native_order_key(image_path, extracted):
    if extracted is not None and is_eseq_file(extracted):
        try:
            key = read_eseq_order_key_from_file(extracted)
            if key.strip(b"\x00 "):
                return key
        except (OSError, ValueError):
            pass
    return build_eseq_order_key_from_path(image_path)


def _song_info(extracted, image_path, cataloged):
    """Return display metadata, retaining a filename fallback for broken songs."""
    extension = posixpath.splitext(image_path)[1].lower()
    expected_midi = extension in {".mid", ".midi", ".kar"}
    expected_eseq = extension in {".fil", ".esq", ".mda"}
    fallback = _fallback_title(image_path)
    try:
        midi_type = probe_midi_file_type(extracted)
        if midi_type is not None:
            return read_first_title_from_midi(extracted) or fallback, f"MIDI Type {midi_type}", ""
        if is_clavinova_mda_file(extracted):
            return fallback, "MDA", ""
        if is_eseq_file(extracted):
            return read_eseq_title_from_file(extracted) or fallback, "E-SEQ", ""
        if expected_midi or expected_eseq or cataloged:
            return fallback, "MIDI" if expected_midi else "E-SEQ" if expected_eseq else "File", (
                "The file does not contain a recognized MIDI or E-SEQ header."
            )
        return None
    except Exception as exc:
        return fallback, "MIDI" if expected_midi else "E-SEQ" if expected_eseq else "File", str(exc)


def _scan_session(session, progress_callback, cancel_callback):
    listing = session.list_entries()
    _check_cancelled(cancel_callback)
    folders = {}
    entries = []
    for entry in listing.entries:
        path = entry.path.replace("\\", "/").strip("/")
        folder = path if entry.is_directory else posixpath.dirname(path)
        folders.setdefault(folder, [])
        if not entry.is_directory:
            entries.append(path)
            folders[folder].append(path)
    warnings = [str(warning) for warning in session.conversion_warnings]
    if session.repair_changed and session.repair_note:
        warnings.append(str(session.repair_note))
    catalog_data = {}
    extracted_files = {}
    failures = {}
    # Extract each entry once. Loading a catalog first is unnecessary: all
    # extraction and title reading occurs inside the session's temporary tree.
    for index, path in enumerate(entries):
        _check_cancelled(cancel_callback)
        if progress_callback is not None:
            progress_callback(index, max(1, len(entries)), path)
        try:
            extracted = _extract_file(session, path, cancel_callback)
            extracted_files[path] = extracted
            if posixpath.basename(path).upper() in INSPECTION_CATALOG_NAMES:
                inspection = read_catalog(extracted)
                expected = posixpath.basename(path).upper()
                if inspection.kind != expected:
                    raise ValueError(f"Expected {expected}, found {inspection.kind}.")
                catalog_data[path] = inspection
        except FloppyOperationCancelled:
            raise
        except Exception as exc:
            failures[path] = str(exc)
            warnings.append(f"{path}: {exc}")

    results = []
    for folder_path in sorted(folders, key=lambda path: (path.casefold(), path)):
        _check_cancelled(cancel_callback)
        paths = folders[folder_path]
        catalog_paths = tuple(sorted(
            (path for path in paths if posixpath.basename(path).upper() in INSPECTION_CATALOG_NAMES),
            key=str.casefold,
        ))
        catalogs = {posixpath.basename(path).upper(): catalog_data[path]
                    for path in catalog_paths if path in catalog_data}
        album_title = catalogs["PDISK.MNG"].title if "PDISK.MNG" in catalogs else ""
        catalog_number = ""
        ordered = {}
        for name in ("PSONG.MNG", "PIANODIR.FIL", "MUSIC.DIR"):
            catalog = catalogs.get(name)
            if catalog is None:
                continue
            songs = catalog.songs
            if name == "PIANODIR.FIL":
                try:
                    metadata = parse_pianodir_metadata(catalog.raw)
                    # The shared reader uses the catalog's text encoding and
                    # preserves display-positioning spaces in song titles.
                    songs = yamaha_metadata_from_pianodir_bytes(catalog.raw).songs
                except Exception as exc:
                    warnings.append(f"{posixpath.join(folder_path, name)}: {exc}")
                    continue
                album_title = album_title or metadata.disk_title
                catalog_number = metadata.catalog_number
            for song in songs:
                ordered.setdefault(dos_filename_key(song.filename), (len(ordered), song))
        present = {dos_filename_key(posixpath.basename(path)) for path in paths}
        for _order, song in ordered.values():
            if dos_filename_key(song.filename) not in present:
                missing_path = posixpath.join(folder_path, song.filename)
                warnings.append(f"{missing_path}: Referenced by a directory catalog but missing from the image.")
        other_files = []
        songs = []
        sorted_paths = sorted(
            (path for path in paths if path not in catalog_paths),
            key=lambda path: (
                ordered.get(dos_filename_key(posixpath.basename(path)), (len(ordered), None))[0],
                _native_order_key(path, extracted_files.get(path)),
                path.casefold(), path,
            ),
        )
        for path in sorted_paths:
            _check_cancelled(cancel_callback)
            catalog_entry = ordered.get(dos_filename_key(posixpath.basename(path)), (None, None))[1]
            if path in failures:
                extension = posixpath.splitext(path)[1].lower()
                info = ((_fallback_title(path), "File", "") if catalog_entry is not None
                        or extension in {".mid", ".midi", ".kar", ".fil", ".esq", ".mda"} else None)
            else:
                info = _song_info(extracted_files[path], path, catalog_entry is not None)
            if info is None:
                other_files.append(path)
                continue
            title, format_label, warning = info
            if warning:
                warnings.append(f"{path}: {warning}")
            if catalog_entry is not None and catalog_entry.title:
                title = catalog_entry.title
            songs.append(ImageSong(
                path, title, format_label,
                catalog_entry.track_number if catalog_entry is not None else len(songs) + 1,
            ))
        results.append(ImageSongFolder(
            folder_path, album_title, catalog_number, catalog_paths, tuple(songs), tuple(other_files),
        ))
    return tuple(results), tuple(warnings)


def scan_image_song_lists(paths, *, progress_callback=None, cancel_callback=None, result_callback=None):
    """Read selected images in order, reporting errors without stopping the batch.

    Callbacks run on the caller's thread. Progress is ``(current, total, text)``;
    each completed result is also delivered through ``result_callback`` after
    its temporary session has been removed. Cancellation raises
    :class:`FloppyOperationCancelled`; already delivered results remain usable.
    """
    paths = tuple(os.path.abspath(os.fspath(path)) for path in paths)
    results = []
    total = len(paths) * 100
    for index, path in enumerate(paths):
        _check_cancelled(cancel_callback)
        session = None

        def progress(step, count, message, *, start=0, span=40):
            if progress_callback is not None:
                fraction = min(1.0, max(0.0, step / max(1, count)))
                progress_callback(index * 100 + start + int(fraction * span), total, message)
            _check_cancelled(cancel_callback)

        try:
            progress(0, 1, os.path.basename(path))
            session = FloppyImageSession.load(
                path, progress_callback=progress, cancel_callback=cancel_callback,
            )
            folders, warnings = _scan_session(
                session, lambda step, count, message: progress(step, count, message, start=40, span=59),
                cancel_callback,
            )
            result = ImageSongListResult(path, folders, warnings)
        except FloppyOperationCancelled:
            raise
        except Exception as exc:
            result = ImageSongListResult(path, error=str(exc))
        finally:
            if session is not None:
                session.cleanup()
        results.append(result)
        if result_callback is not None:
            result_callback(result)
        progress(1, 1, os.path.basename(path), start=0, span=100)
    return tuple(results)
