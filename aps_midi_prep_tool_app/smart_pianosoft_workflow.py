"""Read-only Smart PianoSoft album preparation and verified audio pairing.

MIDI snapshots and CD PCM are retained separately from the experimental
PianoSoft PlusAudio channel encoding. Current-list snapshots include staged
MIDI edits and adjust catalog selections and titles. Original source media
remains unchanged.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import wave

from .smart_pianosoft import (
    build_smart_pianosoft_song_catalog, build_smart_pianosoft_song_record,
    parse_smart_pianosoft_disk_title, parse_smart_pianosoft_song_catalog,
    smart_pianosoft_metadata_from_directory, update_smart_pianosoft_disk_title,
    update_smart_pianosoft_song_catalog,
)
from .dos83_renamer import is_dos83_filename
from .helpers.atomic_file import atomic_write_bytes, publish_new_file
from .helpers.output_names import create_output_directory
from .yamaha_catalogs import yamaha_catalog_metadata_from_directory


class AlbumBuildError(RuntimeError):
    def __init__(self, message, output_directory=None, *, cd_read_error=False, protected_output=False):
        super().__init__(message)
        self.output_directory = output_directory
        self.cd_read_error = cd_read_error
        self.protected_output = protected_output


@dataclass(frozen=True)
class AlbumTrack:
    number: int
    filename: str
    title: str
    midi_path: Path
    midi_sha256: str
    metadata: object
    display_filename: str = ""


@dataclass(frozen=True)
class ListedAlbumTrack:
    catalog_filename: str
    filename: str
    title: str
    midi_bytes: bytes


@dataclass(frozen=True)
class LoadedAlbumSource:
    label: str
    original_source: Path
    song_catalog: bytes
    disk_catalog: bytes
    tracks: tuple[ListedAlbumTrack, ...]
    error: str = ""
    source_device: int | None = None


@dataclass(frozen=True)
class AlbumSnapshot:
    title: str
    source_directory: Path
    original_source: Path
    tracks: tuple[AlbumTrack, ...]
    source_device: int | None = None
    source_kind: str = "file"


def _check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise InterruptedError("Smart PianoSoft preparation cancelled.")


def is_smart_pianosoft_source(source):
    """Require cataloged songs with both CD fingerprints before offering a rip.

    Ordinary Yamaha MIDI albums also use PDISK/PSONG. Their presence or a
    filename alone is not enough to identify Smart playback.
    """
    from .smart_pianosoft_midi import parse_sps_midi

    if not isinstance(source, LoadedAlbumSource) or source.error or not source.tracks:
        return False
    try:
        songs = parse_smart_pianosoft_song_catalog(source.song_catalog)
        names = {song.filename.casefold() for song in songs}
        if not names or len(names) != len(songs):
            return False
        for track in source.tracks:
            if track.catalog_filename.casefold() not in names:
                return False
            parse_sps_midi(track.midi_bytes)
    except (ValueError, OSError):
        return False
    return True


def _emit(progress, phase, completed, total, message, **details):
    if progress is not None:
        progress({"phase": phase, "completed": completed, "total": total, "message": message,
                  **details})


def _digest(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _identity(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def scan_album(source, destination, *, cancel=None, progress=None):
    """Snapshot a floppy/folder/image, then require real SPS synchronization data."""
    from .smart_pianosoft_media import read_floppy_source
    from .smart_pianosoft_midi import parse_sps_midi
    from .floppy_image import FloppyDriveInfo, GreaseweazleFloppySource

    _check_cancel(cancel)
    folder = Path(read_floppy_source(
        source, destination, cancel=cancel,
        progress=lambda step, total, message: _emit(progress, "read", step, total, message),
    ))
    files = {}
    for path in folder.iterdir():
        if not path.is_file() or path.is_symlink():
            continue
        key = path.name.casefold()
        if key in files:
            raise ValueError(f"Ambiguous source filename: {path.name}")
        files[key] = path
    song_catalog = files.get("psong.mng")
    if song_catalog is None:
        raise ValueError("This is not a Smart PianoSoft floppy: PSONG.MNG is missing.")
    songs = parse_smart_pianosoft_song_catalog(song_catalog.read_bytes())
    if not songs or len(songs) > 99:
        raise ValueError("A Smart PianoSoft album must contain 1–99 cataloged songs.")
    source_kind = "file"
    if isinstance(source, GreaseweazleFloppySource):
        source_path = Path(source.device_path)
        title = source.display_name
        source_kind = "floppy_gw"
    elif isinstance(source, FloppyDriveInfo):
        source_path = Path(source.path)
        title = source.display_name
    else:
        source_path = Path(source)
        title = source_path.stem
    if "pdisk.mng" in files:
        title = parse_smart_pianosoft_disk_title(files["pdisk.mng"].read_bytes()) or title
    tracks, used = [], set()
    for song in songs:
        _check_cancel(cancel)
        # Catalog fields are untrusted filenames, never paths outside this copy.
        name = song.filename
        if (not name or name in {".", ".."} or any(c in name for c in '/\\:')
                or Path(name).suffix.casefold() not in {".mid", ".midi"}):
            raise ValueError(f"Unsupported Smart PianoSoft catalog filename: {name!r}")
        path = files.get(name.casefold())
        if path is None:
            # The application's bulk extractor retains the catalog, while
            # naming MIDI copies '01 - Song title.mid' in catalog order.
            pattern = re.compile(rf"^{song.track_number:02d}\s+-\s+.+\.mid(?:i)?$", re.I)
            matches = [p for p in files.values() if pattern.fullmatch(p.name)]
            if len(matches) != 1:
                raise ValueError(f"Missing or ambiguous cataloged MIDI file: {name}")
            path = matches[0]
        if path in used:
            raise ValueError(f"Duplicate MIDI entry in PSONG.MNG: {name}")
        used.add(path)
        metadata = parse_sps_midi(path)
        # parse_sps_midi validates both complete Yamaha audio fingerprints.
        # PSONG alone is also used by ordinary MIDI albums and is insufficient.
        tracks.append(AlbumTrack(song.track_number, name, song.title, path, _digest(path), metadata))
        _emit(progress, "scan", len(tracks), len(songs), song.title or name)
    return AlbumSnapshot(title, folder, source_path.absolute(), tuple(tracks), source_kind=source_kind)


def scan_loaded_album(source: LoadedAlbumSource, destination, *, cancel=None, progress=None):
    """Snapshot current-list bytes without reading the original disk or folder.

    Canonical catalog identities keep their original catalog positions. Display
    names and row order belong to the current list; removed catalog slots stay
    blank so a subset keeps those identities. Audio fingerprints determine the
    actual CD track, whose number may differ from the catalog position.
    """
    from .smart_pianosoft_midi import parse_sps_midi

    _check_cancel(cancel)
    if not isinstance(source, LoadedAlbumSource):
        raise ValueError("Invalid current-list Smart PianoSoft source.")
    if source.error:
        raise ValueError(source.error)
    songs = parse_smart_pianosoft_song_catalog(source.song_catalog)
    if not songs or len(songs) > 99 or any(song.track_number > 99 for song in songs):
        raise ValueError("A Smart PianoSoft album must contain 1–99 cataloged songs.")
    catalog = {}
    for song in songs:
        name = song.filename
        stem = name.rsplit(".", 1)[0].upper()
        if (not is_dos83_filename(name) or any(char in name for char in '/\\:')
                or Path(name).suffix.casefold() != ".mid"
                or stem in {"CON", "PRN", "AUX", "NUL"}
                or re.fullmatch(r"(?:COM|LPT)[1-9]", stem)):
            raise ValueError(f"Unsupported Smart PianoSoft catalog filename: {name!r}")
        key = name.casefold()
        if key in catalog:
            raise ValueError(f"Ambiguous MIDI identity in PSONG.MNG: {name}")
        catalog[key] = song
    if not source.tracks:
        raise ValueError("The current list contains no Smart PianoSoft songs.")
    selected, display_names, prepared = set(), set(), []
    title_updates = {}
    for item in source.tracks:
        _check_cancel(cancel)
        key = item.catalog_filename.casefold()
        if not key or key not in catalog:
            raise ValueError(f"No PSONG.MNG song record matches the current-list MIDI: {item.filename}")
        if key in selected:
            raise ValueError(f"Duplicate current-list catalog identity: {item.catalog_filename}")
        if not item.filename or any(char in item.filename for char in '/\\\x00'):
            raise ValueError("Current-list MIDI filenames must be nonempty basenames.")
        if item.filename.casefold() in display_names:
            raise ValueError(f"Ambiguous current-list MIDI filename: {item.filename}")
        selected.add(key)
        display_names.add(item.filename.casefold())
        song = catalog[key]
        if item.title != song.title:
            title_updates[song.filename] = item.title
        prepared.append((song, item, bytes(item.midi_bytes)))

    song_catalog = bytes(source.song_catalog)
    if title_updates or selected != set(catalog):
        # The editor's existing updater validates encoding/length and restores
        # canonical CRLF offsets when an extracted catalog used LF endings.
        patched = bytearray(update_smart_pianosoft_song_catalog(song_catalog, title_updates))
        for song in songs:
            if song.filename.casefold() not in selected:
                start = 0x80 + (song.track_number - 1) * 0xB0
                patched[start:start + 0xB0] = (b" " * 14 + b"\r\n") * 11
        song_catalog = bytes(patched)
    disk_catalog = bytes(source.disk_catalog)
    title = (parse_smart_pianosoft_disk_title(disk_catalog) if disk_catalog else "") or source.label
    folder = Path(destination)
    folder.mkdir(parents=True, exist_ok=False)
    try:
        tracks = []
        for song, item, payload in prepared:
            _check_cancel(cancel)
            path = folder / song.filename
            with path.open("xb") as handle:
                handle.write(payload)
            metadata = parse_sps_midi(path)
            tracks.append(AlbumTrack(song.track_number, song.filename, item.title, path,
                                     hashlib.sha256(payload).hexdigest(), metadata,
                                     display_filename=item.filename))
            _emit(progress, "scan", len(tracks), len(prepared), item.title or item.filename)
        _check_cancel(cancel)
        with (folder / "PSONG.MNG").open("xb") as handle:
            handle.write(song_catalog)
        if disk_catalog:
            with (folder / "PDISK.MNG").open("xb") as handle:
                handle.write(disk_catalog)
        _check_cancel(cancel)
        return AlbumSnapshot(title, folder, Path(source.original_source).absolute(), tuple(tracks),
                             source_device=source.source_device)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def _copy_wav(source, destination, *, cancel=None):
    """Preserve checked PCM exactly; never silently resample or truncate."""
    source, destination = Path(source), Path(destination)
    with wave.open(str(source), "rb") as audio:
        if (audio.getframerate() != 44100 or audio.getsampwidth() != 2
                or audio.getnchannels() != 2 or audio.getcomptype() != "NONE"):
            raise ValueError("Paired audio must decode to stereo, 44.1 kHz, 16-bit PCM WAV.")
        remaining = audio.getnframes()
        if not remaining:
            raise ValueError(f"The audio file is empty or truncated: {source.name}")
        while remaining:
            _check_cancel(cancel)
            frames = min(remaining, 65536)
            if len(audio.readframes(frames)) != frames * audio.getnchannels() * 2:
                raise ValueError(f"The audio file is empty or truncated: {source.name}")
            remaining -= frames
    _copy_audio(source, destination, cancel=cancel)


def _copy_audio(source, destination, *, cancel=None):
    """Retain the selected audio bytes and verify the copy before decoding."""
    source, destination = Path(source), Path(destination)
    # Never unlink a public destination on failure. It may already belong to
    # someone else by the time the copy is cancelled.
    temporary = tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".aps_audio_", delete=False)
    staged = Path(temporary.name)
    try:
        with temporary as outgoing, source.open("rb") as incoming:
            while chunk := incoming.read(1024 * 1024):
                _check_cancel(cancel)
                outgoing.write(chunk)
        if _digest(source) != _digest(staged):
            raise ValueError(f"Audio changed while it was copied: {source.name}")
        publish_new_file(staged, destination, check_cancel=lambda: _check_cancel(cancel))
    finally:
        staged.unlink(missing_ok=True)


def _cleanup_startup(folder, files, directories):
    """Remove only unchanged initial publications and the empty folders we claimed."""
    from .helpers.file_batch import publish_file_batch

    retained = set()
    removable = {}
    # Keep the manifest available for an error update if any source file
    # changes during retirement.
    for path in sorted(files, key=lambda item: item.name == "manifest.json"):
        receipt = files[path]
        try:
            if receipt.check_unchanged(missing_ok=True):
                removable[path] = receipt.sha256.hex()
            else:
                del files[path]
        except OSError:
            retained.add(path)

    def confirm_ownership(path):
        files[Path(path)].check_unchanged(path)

    if removable:
        # Batch retirement verifies each captured entry before removing it.
        # A direct unlink after the receipt check could delete a replacement.
        try:
            publish_file_batch((), delete_files=removable, expected_hashes=removable,
                               recovery_parent=folder, backup_callback=confirm_ownership)
        except OSError as exc:
            retained.update(Path(path) for path in getattr(exc, "retained_paths", ())
                            if Path(path).is_relative_to(folder))
        else:
            for path in removable:
                del files[path]
    for path, original in reversed(directories.items()):
        try:
            if not original.st_ino or not os.path.samestat(original, path.lstat()):
                retained.add(path)
                continue
            try:
                path.rmdir()
            except OSError:
                retained.update(path.iterdir())
                retained.add(path)
        except FileNotFoundError:
            continue
        except OSError:
            retained.add(path)
    return sorted(retained - {path.parent for path in retained})


def _verify_playback_files(folder, report, cancel):
    """Revisit earlier deliveries after the rest of the album has been written."""
    from .helpers.file_batch import _checked_file_hash

    fields = ("encoded",) if report["output_format"] == "encoded_wav" else ("prepared_midi", "prepared_audio")
    for track in report["tracks"]:
        for field in fields:
            _check_cancel(cancel)
            path = folder / track[field]
            try:
                actual, _ = _checked_file_hash(path)
                if actual != track[f"{field}_sha256"]:
                    raise ValueError("Checksum mismatch.")
            except (OSError, ValueError) as exc:
                track["output_status"] = "unverified"
                raise ValueError(f"The prepared playback file is missing or changed: {track[field]}") from exc


def _safe_title(title):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title).strip(" .")[:70]
    return name or "Album"


def _guard_output_source(source, output_parent, *, source_device=None):
    """Never create the output on a physical source floppy or beneath its folder."""
    device_ids = set()
    if source_device is not None:
        if type(source_device) is not int or source_device < 0:
            raise ValueError("The cached source-device identity is invalid.")
        device_ids.add(source_device)
    try:
        source_info = source.stat()
    except FileNotFoundError:
        if str(source).startswith("/dev/") and source_device is None:
            raise ValueError("The source device is unavailable; output safety cannot be verified.")
    else:
        if stat.S_ISDIR(source_info.st_mode) and (output_parent == source or source in output_parent.parents):
            raise ValueError("Choose an output folder outside the source album.")
        if stat.S_ISBLK(source_info.st_mode):
            device_ids.add(source_info.st_rdev)
    if not device_ids:
        return
    output_device = output_parent.stat().st_dev
    for device_id in device_ids:
        same_device = output_device == device_id
        # A mounted partition of the selected whole disk is also source media.
        if not same_device:
            source_sys = Path(f"/sys/dev/block/{os.major(device_id)}:{os.minor(device_id)}")
            output_sys = Path(f"/sys/dev/block/{os.major(output_device)}:{os.minor(output_device)}")
            if source_sys.exists() and output_sys.exists():
                same_device = source_sys.resolve() in output_sys.resolve().parents
        if same_device:
            raise ValueError("Choose an output folder on a different device from the source floppy.")


def prepare_album(album, output_parent, *, cd_device="", audio_paths=None,
                  output_format="encoded_wav", cancel=None, progress=None, random_suffixes=True,
                  generate_yamaha_catalogs=False, preserve_yamaha_catalogs=False):
    """Rip, fingerprint-match and encode an album, retaining truthful completion status.

    Explicit per-song audio choices are verified too. Catalog order is only a
    search hint; a failed fingerprint match never becomes an assumed pairing.
    Interrupted output with finished audio remains available for a keep/discard
    decision with an incomplete manifest. Runs without useful progress remove
    only their own unchanged files. Unexpected contents are retained and reported.
    """
    from .disklavier_audio import encode_disklavier_wav
    from .audio_tools import decode_mp3, find_lame_command
    from .paired_audio import export_midi_mp3
    from .smart_pianosoft_media import CDReadError, read_cd_toc, rip_cd_track
    from .smart_pianosoft_sync import FingerprintMismatch, TrackTooShort, synchronize

    _check_cancel(cancel)
    if output_format not in {"encoded_wav", "midi_mp3"}:
        raise ValueError(f"Unsupported Smart PianoSoft output format: {output_format}")
    output_parent = Path(output_parent).expanduser().resolve()
    original = album.original_source.resolve()
    # A Greaseweazle serial port cannot be mounted as an output filesystem.
    # Its verified snapshot remains usable after the controller is unplugged.
    if album.source_kind != "floppy_gw":
        _guard_output_source(original, output_parent, source_device=album.source_device)
    audio_paths = {int(k): Path(v) for k, v in (audio_paths or {}).items()}
    known_numbers = {track.number for track in album.tracks}
    if set(audio_paths) - known_numbers:
        raise ValueError("An audio pairing refers to an unknown MIDI track.")
    if not cd_device and set(audio_paths) != known_numbers:
        raise ValueError("Insert the matching audio CD or pair every MIDI with a WAV or MP3 file.")
    if any(path.suffix.casefold() not in {".wav", ".mp3"} for path in audio_paths.values()):
        raise ValueError("Paired audio must be a WAV or MP3 file.")
    if not output_parent.is_dir():
        raise ValueError("Select an existing output folder.")
    if output_format == "midi_mp3" and not find_lame_command():
        raise RuntimeError("LAME is required to export paired MIDI/MP3 files. Install LAME or use a package that includes it before ripping the CD.")
    if any(path.suffix.casefold() == ".mp3" for path in audio_paths.values()) and not find_lame_command():
        raise RuntimeError("LAME is required to read or export MP3 audio.")
    catalog_names = ({'PDISK.MNG', 'PSONG.MNG'} if generate_yamaha_catalogs else
                     yamaha_catalog_metadata_from_directory(album.source_directory).source_catalog_names
                     if preserve_yamaha_catalogs else set())
    write_catalogs = bool(catalog_names)
    folder = None
    has_progress = False
    startup_files, directories = {}, {}
    report = {"schema": 1, "album": album.title, "status": "incomplete",
              "hardware_verified": False, "output_format": output_format,
              "format": ("PianoSoft PlusAudio: left music, right piano data" if output_format == "encoded_wav"
                         else "Synchronized MIDI/MP3 pair: matching names in one folder"),
              "source": str(album.original_source), "tracks": [], "audio": []}

    def write_initial(path, content):
        # Only our own manifest may be replaced on subsequent status updates.
        previous = startup_files.get(path) if path.name == "manifest.json" else None
        atomic_write_bytes(
            path, content, replace_existing=previous is not None,
            before_replace=previous.check_unchanged if previous else None,
            published_callback=lambda receipt: startup_files.update({path: receipt}),
        )

    def save_report():
        content = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
        write_initial(folder / "manifest.json", content.encode("utf-8"))

    try:
        # Reject unavailable media and insufficient space before claiming a name.
        for track in album.tracks:
            _check_cancel(cancel)
            if _digest(track.midi_path) != track.midi_sha256:
                raise ValueError(f"The MIDI source changed after scanning: {track.filename}")
        if cd_device:
            _emit(progress, "rip", 0, 0, "Checking CD track list…")
        toc = read_cd_toc(cd_device, cancel=cancel) if cd_device else ()
        cd_bytes = sum(t.sectors * 2352 for t in toc)
        # MP3 expansion is checked against the actual decoded PCM below; a
        # worst-case bitrate multiplier would reject ordinary albums needlessly.
        required_bytes = cd_bytes * 2 + sum(path.stat().st_size for path in audio_paths.values()) * 2
        if shutil.disk_usage(output_parent).free < required_bytes + 64 * 1024 * 1024:
            raise ValueError("There is not enough free space for the source audio and prepared music files.")
        _check_cancel(cancel)
        # A unique directory also makes concurrent runs and retries non-destructive.
        folder = create_output_directory(
            output_parent, f"Smart PianoSoft - {_safe_title(album.title)}",
            random_suffixes=random_suffixes, separator=" - ",
        )
        directories[folder] = folder.lstat()
        delivery_name = "Disklavier" if output_format == "encoded_wav" else "ENSPIRE"
        midi_folder, wav_folder, encoded_folder = [folder / name for name in ("MIDI", "WAV", delivery_name)]
        for child in (midi_folder, wav_folder, encoded_folder):
            child.mkdir()
            directories[child] = child.lstat()
        save_report()
        for path in album.source_directory.iterdir():
            if path.name.casefold() in {"psong.mng", "pdisk.mng", "pianodir.fil"}:
                write_initial(midi_folder / path.name, path.read_bytes())
        for track in album.tracks:
            _check_cancel(cancel)
            if _digest(track.midi_path) != track.midi_sha256:
                raise ValueError(f"The MIDI source changed after scanning: {track.filename}")
            target = midi_folder / track.filename
            write_initial(target, track.midi_path.read_bytes())
            if _digest(target) != track.midi_sha256:
                raise ValueError(f"MIDI copy verification failed: {track.filename}")

        audio_candidates, explicit = {}, {}
        ripped_bytes = 0
        for index, track in enumerate(toc):
            _check_cancel(cancel)
            destination = wav_folder / f"CD{track.number:02d}.wav"
            track_bytes = track.sectors * 2352

            def rip_progress(step, total, message, *, track=track, index=index,
                             offset=ripped_bytes, size=track_bytes):
                fraction = max(0, min(1, step / total)) if total else 0
                _emit(progress, "rip", offset + round(size * fraction), cd_bytes, message,
                      cd_track=track.number, track_index=index + 1, track_count=len(toc))

            try:
                rip_cd_track(cd_device, track, destination, cancel=cancel,
                             progress=rip_progress)
            finally:
                # The reader publishes only validated audio. Its final progress
                # callback can observe cancellation after publication, before
                # returning here. Offer to save that track as well.
                has_progress = has_progress or os.path.lexists(destination)
            rip_progress(track_bytes, track_bytes, "Calculating audio checksum…")
            audio_candidates[track.number] = destination
            report["audio"].append({"cd_track": track.number, "file": f"WAV/{destination.name}",
                                    "sha256": _digest(destination), "sectors": track.sectors})
            save_report()
            ripped_bytes += track_bytes
        if toc:
            _emit(progress, "rip", cd_bytes, cd_bytes, "Checking CD track list…")
        if toc and tuple(read_cd_toc(cd_device, cancel=cancel)) != tuple(toc):
            raise CDReadError("The audio CD changed while it was being read.")
        for index, (number, source) in enumerate(audio_paths.items()):
            _check_cancel(cancel)
            _emit(progress, "prepare_audio", index, len(audio_paths), source.name)
            destination = wav_folder / f"Paired{number:02d}.wav"
            audio_entry = {"paired_song": number, "file": f"WAV/{destination.name}"}
            if source.suffix.casefold() == ".mp3":
                mp3_folder = folder / "MP3"
                if mp3_folder not in directories:
                    mp3_folder.mkdir()
                    directories[mp3_folder] = mp3_folder.lstat()
                original_copy = mp3_folder / f"Paired{number:02d}.mp3"
                _copy_audio(source, original_copy, cancel=cancel)
                has_progress = True
                original_hash = _digest(original_copy)
                original_relative = f"MP3/{original_copy.name}"
                report["audio"].append({"paired_song": number, "file": original_relative,
                                        "sha256": original_hash})
                save_report()
                with tempfile.TemporaryDirectory(prefix=".paired-audio-", dir=folder) as staging:
                    decoded = Path(staging) / "decoded.wav"
                    decode_mp3(original_copy, decoded, cancel=cancel)
                    if _digest(original_copy) != original_hash:
                        raise ValueError(f"The preserved audio copy changed: {original_copy.name}")
                    if shutil.disk_usage(folder).free < decoded.stat().st_size + 64 * 1024 * 1024:
                        raise ValueError("There is not enough free space for the source audio and prepared music files.")
                    _copy_wav(decoded, destination, cancel=cancel)
                audio_entry["decoded_from"] = original_relative
            else:
                _copy_wav(source, destination, cancel=cancel)
            has_progress = True
            explicit[number] = destination
            audio_entry["sha256"] = _digest(destination)
            report["audio"].append(audio_entry)
            save_report()
            _emit(progress, "prepare_audio", index + 1, len(audio_paths), source.name)

        audio_hashes = {folder / entry["file"]: entry["sha256"] for entry in report["audio"]}
        audio_identities = {path: _identity(path) for path in audio_hashes}

        def match_audio(metadata, path):
            if _identity(path) != audio_identities[path]:
                raise RuntimeError(f"Audio changed before synchronization: {path.name}")
            try:
                return synchronize(metadata, path, cancel=cancel)
            finally:
                if _identity(path) != audio_identities[path]:
                    raise RuntimeError(f"Audio changed during synchronization: {path.name}")

        pairs, used = [], set()
        for index, track in enumerate(album.tracks):
            _check_cancel(cancel)
            _emit(progress, "sync", index, len(album.tracks), track.title or track.filename)
            if track.number in explicit:
                audio = explicit[track.number]
                alignment = match_audio(track.metadata, audio)
            else:
                hint_number = track.metadata.cd_track or track.number
                hint = audio_candidates.get(hint_number)
                candidates = ([hint] if hint is not None else []) + [
                    candidate for candidate in audio_candidates.values() if candidate != hint
                ]
                matches, unresolved = [], []
                for candidate in candidates:
                    _check_cancel(cancel)
                    try:
                        result = match_audio(track.metadata, candidate)
                        matches.append((candidate, result))
                    except (FingerprintMismatch, TrackTooShort):
                        continue
                    except ValueError as exc:
                        # An ambiguous or unreadable reference has not ruled
                        # out this recording, even if another one aligns.
                        unresolved.append(f"{candidate.name}: {exc}")
                if unresolved:
                    raise ValueError(
                        f"{track.title or track.filename}: no unique matching CD track because "
                        "some candidates could not be conclusively evaluated: "
                        + "; ".join(unresolved)
                        + ". Pair the correct WAV or MP3 file and retry."
                    )
                if len(matches) != 1 or matches[0][0] in used:
                    raise ValueError(f"{track.title or track.filename}: no unique matching CD track. Pair the correct WAV or MP3 file and retry.")
                audio, alignment = matches[0]
                used.add(audio)
            pairs.append((track, audio, alignment))
            report["tracks"].append({"number": track.number, "title": track.title,
                "midi": f"MIDI/{track.filename}", "midi_sha256": track.midi_sha256,
                "audio": f"WAV/{audio.name}", "alignment": asdict(alignment)})
            save_report()

        # Use decoded sizes for MP3 input rather than guessing its bitrate.
        if any(entry.get("decoded_from") for entry in report["audio"]):
            playback_sizes = [audio.stat().st_size for _track, audio, _alignment in pairs]
            required_bytes = sum(playback_sizes)
            if output_format == "midi_mp3":
                required_bytes += max(playback_sizes, default=0)
            if shutil.disk_usage(folder).free < required_bytes + 64 * 1024 * 1024:
                raise ValueError("There is not enough free space for the source audio and prepared music files.")
        # All pairings must be verified before any playback file is produced.
        output_phase = "encode" if output_format == "encoded_wav" else "export_pairs"
        for index, (track, audio, alignment) in enumerate(pairs):
            _check_cancel(cancel)
            if _digest(audio) != audio_hashes[audio]:
                raise ValueError(f"Audio changed after synchronization: {audio.name}")
            stem_name = (f"{track.number:02d}" if write_catalogs and output_format == "midi_mp3"
                         else f"{track.number:02d} - {_safe_title(track.title)}")
            stem = encoded_folder / stem_name
            events = [(event.time_seconds, event.data) for event in track.metadata.events]
            options = dict(midi_offset_seconds=alignment.offset_seconds,
                           midi_time_scale=alignment.time_scale, cancel=cancel,
                           progress=lambda fraction, title=track.title: _emit(progress, output_phase, fraction, 1, title))
            if output_format == "encoded_wav":
                output = Path(str(stem) + ".wav")
                result = encode_disklavier_wav(events, audio, output, **options)
                outputs = (output,)
                delivery = {"encoded": f"{delivery_name}/{output.name}",
                            "encoded_sha256": _digest(output), "encoding": result}
            else:
                result = export_midi_mp3(events, audio, stem, **options)
                midi_output = encoded_folder / result["midi"]
                music_output = encoded_folder / result["audio"]
                outputs = (midi_output, music_output)
                delivery = {"prepared_midi": f"{delivery_name}/{midi_output.name}",
                            "prepared_midi_sha256": _digest(midi_output),
                            "prepared_audio": f"{delivery_name}/{music_output.name}",
                            "prepared_audio_sha256": _digest(music_output), "preparation": result}
            if _digest(audio) != audio_hashes[audio]:
                # These are now public paths. Another writer may have changed
                # or replaced either file since publication; never unlink or
                # adopt such a file as our own during failure cleanup.
                retained = [f"{delivery_name}/{output.name}" for output in outputs]
                report["tracks"][index].update({"output_status": "unverified", "retained_outputs": retained})
                raise ValueError(f"Audio changed during encoding: {audio.name}. "
                                 "Prepared files were retained and are unverified: " + ", ".join(retained))
            report["tracks"][index].update(delivery)
            save_report()
        _check_cancel(cancel)
        for track in album.tracks:
            if _digest(midi_folder / track.filename) != track.midi_sha256:
                raise ValueError(f"The preserved MIDI copy changed: {track.filename}")
        for audio, expected in audio_hashes.items():
            if _digest(audio) != expected:
                raise ValueError(f"The preserved audio copy changed: {audio.name}")
        _check_cancel(cancel)
        if write_catalogs and output_format == "midi_mp3":
            from .helpers.file_batch import publish_file_batch

            _verify_playback_files(folder, report, cancel)
            metadata = yamaha_catalog_metadata_from_directory(midi_folder)
            source_songs = {song.filename.casefold(): song for song in metadata.songs}
            records = []
            for track, prepared in zip(album.tracks, report["tracks"]):
                midi = folder / prepared["prepared_midi"]
                with midi.open("rb") as stream:
                    header = stream.read(14)
                if len(header) != 14 or header[:4] != b"MThd":
                    raise ValueError(f"The prepared file is not MIDI: {midi.name}")
                source_song = source_songs.get(track.filename.casefold())
                if "PSONG.MNG" in catalog_names:
                    records.append(build_smart_pianosoft_song_record(
                        midi.name, track.title, source_record=source_song.raw_record if source_song else b"",
                        midi_format=int.from_bytes(header[8:10], "big"),
                    ))
            payloads = {}
            if "PSONG.MNG" in catalog_names:
                payloads["PSONG.MNG"] = build_smart_pianosoft_song_catalog(metadata.song_catalog, records)
            if "PDISK.MNG" in catalog_names:
                payloads["PDISK.MNG"] = update_smart_pianosoft_disk_title(metadata.disk_catalog, album.title)
            with tempfile.TemporaryDirectory(prefix=".catalogs-", dir=folder) as staging:
                outputs = []
                for name, payload in payloads.items():
                    staged = Path(staging) / name
                    staged.write_bytes(payload)
                    outputs.append((str(staged), str(encoded_folder / name)))
                publish_file_batch(
                    outputs, expected_hashes={destination: None for _staged, destination in outputs},
                    recovery_parent=encoded_folder,
                    progress_callback=lambda *_args: _check_cancel(cancel),
                )
            report["catalogs"] = []
            for name, payload in payloads.items():
                checksum = hashlib.sha256(payload).hexdigest()
                if _digest(encoded_folder / name) != checksum:
                    raise ValueError(f"The prepared catalog changed: {name}")
                report["catalogs"].append({"file": f"{delivery_name}/{name}", "sha256": checksum})
        _verify_playback_files(folder, report, cancel)
        _check_cancel(cancel)
        report["status"] = "complete"
        save_report()
        _emit(progress, "complete", len(pairs), len(pairs), str(folder))
        return folder
    except Exception as exc:
        report["status"] = "cancelled" if cancel is not None and cancel.is_set() else "failed"
        report["error"] = str(exc)
        cd_read_error = isinstance(exc, CDReadError) and report["status"] != "cancelled"
        if cd_read_error:
            report["failure_kind"] = "cd_read"
            report["cd_device"] = str(cd_device)
        if folder is not None and not has_progress:
            retained = _cleanup_startup(folder, startup_files, directories)
            if retained:
                report["retained_paths"] = [str(path.relative_to(folder)) for path in retained]
                report["error"] += "\nUnexpected or unverified contents were retained at " + ", ".join(map(str, retained))
            else:
                folder = None
        if folder is not None:
            try:
                if folder in directories and os.path.samestat(directories[folder], folder.lstat()):
                    save_report()
            except OSError:
                pass
        raise AlbumBuildError(report["error"], folder, cd_read_error=cd_read_error,
                              protected_output=folder is not None and not has_progress) from exc
