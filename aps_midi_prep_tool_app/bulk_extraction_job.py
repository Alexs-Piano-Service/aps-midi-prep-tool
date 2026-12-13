"""Local extraction checkpoints with verified inputs and output ownership."""

import hashlib
import json
import os
import re
from contextlib import contextmanager
from functools import wraps
from string import Formatter

from .bulk_job_translations import BULK_JOB_TRANSLATIONS
from .conversion_review import inspect_music_bytes
from .helpers.atomic_file import atomic_write_bytes
from .message_catalog import translate_text


def localize_extraction_job_error(error, language_code=None):
    """Render canonical checkpoint diagnostics without translating paths or saved jobs."""
    if isinstance(error, json.JSONDecodeError):
        return translate_text(
            "The extraction job is not valid JSON (line {line}, column {column}).",
            language_code, line=error.lineno, column=error.colno,
        )
    message = str(error)
    for template in BULK_JOB_TRANSLATIONS:
        fields = []
        pattern = ""
        for literal, field, _format, _conversion in Formatter().parse(template):
            pattern += re.escape(literal)
            if field:
                fields.append(field)
                pattern += "(.+?)"
        match = re.fullmatch(r"(.*?: )?" + pattern, message, re.DOTALL)
        if match:
            return (match[1] or "") + translate_text(
                template, language_code, **dict(zip(fields, match.groups()[1:]))
            )
    return message


@contextmanager
def _job_lock(path):
    """Hold an OS lock and remove its sidecar after the operation ends.

    A contender may have opened the old inode before its owner removed it.
    Check identity after locking so it cannot run against an unlinked lock.
    """
    lock_path = os.path.abspath(os.fspath(path)) + ".lock"
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    while True:
        if os.path.islink(lock_path):
            raise ValueError("An extraction job cannot be written through a symbolic link.")
        descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        current = False
        try:
            with os.fdopen(descriptor, "a+b") as handle:
                if os.name == "nt":
                    import msvcrt
                    if os.fstat(handle.fileno()).st_size == 0:
                        handle.write(b"\0")
                        handle.flush()
                    handle.seek(0)
                    acquire = lambda: msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    release = lambda: msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    acquire = lambda: fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    release = lambda: fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                try:
                    acquire()
                except OSError as exc:
                    raise ValueError("This extraction job is already running in another process.") from exc
                try:
                    current = _same_lock_file(lock_path, handle)
                    if not current:
                        continue
                    yield
                finally:
                    if os.name != "nt" and current and _same_lock_file(lock_path, handle):
                        # Unlink while still locked. Later contenders must reopen
                        # the path rather than using this now-unlinked inode.
                        _remove_lock_file(lock_path)
                    release()
        finally:
            if os.name == "nt" and current:
                # Windows refuses deletion while an ordinary open handle remains.
                # If another process already opened it, that owner cleans it later.
                _remove_lock_file(lock_path)
        return


def _same_lock_file(path, handle):
    try:
        return os.path.samestat(os.stat(path, follow_symlinks=False), os.fstat(handle.fileno()))
    except FileNotFoundError:
        return False


def _remove_lock_file(path):
    try:
        os.unlink(path)
    except OSError:
        # A locked/unwritable sidecar must not turn successful extraction into
        # a failure. A later run can reuse and remove it.
        pass


def serialized_extraction(function):
    @wraps(function)
    def run(*args, **kwargs):
        path = kwargs.get("job_record_path")
        if path is None:
            return function(*args, **kwargs)
        with _job_lock(path):
            return function(*args, **kwargs)
    return run


def _digest_and_midi_header(path, check_cancelled=None):
    """Classify the same bytes we hash, using the catalog writer's MThd test."""
    digest = hashlib.sha256()
    is_midi = False
    with open(path, "rb") as handle:
        for index, chunk in enumerate(iter(lambda: handle.read(1024 * 1024), b"")):
            if check_cancelled is not None:
                check_cancelled()
            if index == 0:
                is_midi = chunk.startswith(b"MThd")
            digest.update(chunk)
    return digest.hexdigest(), is_midi


def file_digest(path, check_cancelled=None):
    return _digest_and_midi_header(path, check_cancelled)[0]


def read_extraction_job(path):
    with open(path, "r", encoding="utf-8") as handle:
        job = json.load(handle)
    if not isinstance(job, dict) or job.get("version") not in (1, 2, 3, 4, 5) or job.get("kind") != "aps-bulk-extraction":
        raise ValueError("This is not a supported APS extraction job.")
    if not all(isinstance(job.get(key), kind) for key, kind in (
        ("source_directory", str), ("output_directory", str), ("options", dict), ("images", dict),
    )):
        raise ValueError("The extraction job is incomplete or malformed.")
    required_options = {"convert_eseq", "include_eseq_sources", "long_midi_filenames", "trim_title_spaces", "use_album_names"}
    if job["version"] >= 2:
        required_options.add("preserve_volume_controls")
    if job["version"] >= 3:
        required_options.add("generate_yamaha_catalogs")
    if job["version"] >= 4:
        required_options.add("preserve_yamaha_catalogs")
    if job["version"] >= 5:
        required_options.add("keep_original_catalogs")
    if set(job["options"]) != required_options or any(type(value) is not bool for value in job["options"].values()):
        raise ValueError("The extraction job has malformed options.")
    if job["version"] == 1:
        # Older bulk jobs always removed Yamaha startup mutes. Normalize only
        # in memory; a resume retains that policy when it next saves progress.
        job["options"]["preserve_volume_controls"] = False
        job["version"] = 2
    if job["version"] == 2:
        job["options"]["generate_yamaha_catalogs"] = False
        job["version"] = 3
    if job["version"] == 3:
        job["options"]["preserve_yamaha_catalogs"] = False
        job["version"] = 4
    if job["version"] == 4:
        # Older jobs always archived replaced MNG files. Keep their output
        # policy on resume; newly started jobs default to no archive copies.
        job["options"]["keep_original_catalogs"] = True
        job["version"] = 5
    catalogs_enabled = job["options"]["generate_yamaha_catalogs"] or job["options"]["preserve_yamaha_catalogs"]
    owned_paths = set()
    owned_directories = set()
    for name, image in job["images"].items():
        if not _safe_relative_path(name) or "/" in name.replace("\\", "/") or not isinstance(image, dict):
            raise ValueError("The extraction job has a malformed image record.")
        if not _valid_digest(image.get("sha256")) or image.get("state") not in {"pending", "running", "failed", "complete"} or not isinstance(image.get("entries"), dict):
            raise ValueError(f"The extraction job has an incomplete image record: {name}")
        directory = image.get("output_directory")
        if directory is not None and not _safe_relative_path(directory):
            raise ValueError(f"The extraction job has an unsafe image output folder: {name}")
        directory_key = directory.replace("\\", "/").casefold() if directory is not None else ""
        if directory_key:
            if directory_key in owned_directories:
                raise ValueError(f"More than one extraction image claims the output folder {directory}")
            owned_directories.add(directory_key)
        if image["state"] == "complete" and (
            not directory or type(image.get("entry_count")) is not int or image["entry_count"] != len(image["entries"])
        ):
            raise ValueError(f"The extraction job is missing completed image entries: {name}")
        for entry_name, entry in image["entries"].items():
            if not _safe_relative_path(entry_name) or not isinstance(entry, dict) or entry.get("state") not in {"failed", "complete", "skipped"}:
                raise ValueError(f"The extraction job has a malformed song record: {name}")
            outputs = entry.get("outputs")
            if not isinstance(outputs, list) or (entry["state"] == "complete" and not outputs):
                raise ValueError(f"The extraction job is missing verified outputs for {entry_name}")
            if entry["state"] == "skipped" and (outputs or not _valid_skipped_entry(job, entry_name, entry, image)):
                raise ValueError(f"The extraction job has an invalid skipped entry: {entry_name}")
            for output in outputs:
                if (not isinstance(output, dict) or not _safe_relative_path(output.get("path"))
                        or not _valid_digest(output.get("sha256")) or type(output.get("converted")) is not bool
                        or type(output.get("is_midi", False)) is not bool):
                    raise ValueError(f"The extraction job has a malformed output record for {entry_name}")
                output_key = output["path"].replace("\\", "/").casefold()
                if not directory_key or not output_key.startswith(directory_key + "/"):
                    raise ValueError(f"An output is outside its recorded image folder: {output['path']}")
                if output_key in owned_paths:
                    raise ValueError(f"More than one extraction entry claims the output {output['path']}")
                owned_paths.add(output_key)
        catalogs = image.get("catalogs", [])
        catalog_sources = image.get("catalog_sources", {})
        if (not isinstance(catalog_sources, dict)
                or any(directory != "" and not _safe_relative_path(directory) for directory in catalog_sources)
                or len({directory.replace("\\", "/").casefold() for directory in catalog_sources}) != len(catalog_sources)
                or any(not isinstance(names, list) or not names
                       or any(not isinstance(name, str) or name not in {"PSONG.MNG", "PDISK.MNG", "PIANODIR.FIL"} for name in names)
                       or len(set(names)) != len(names) for names in catalog_sources.values())):
            raise ValueError(f"The extraction job has malformed catalog source folders: {name}")
        if (job["options"]["preserve_yamaha_catalogs"] and image["state"] == "complete"
                and "catalog_sources" not in image):
            raise ValueError(f"The extraction job is missing completed image entries: {name}")
        if not isinstance(catalogs, list) or type(image.get("catalogs_complete", False)) is not bool:
            raise ValueError(f"The extraction job has a malformed image record: {name}")
        if catalogs_enabled and image["state"] == "complete" and not image.get("catalogs_complete"):
            raise ValueError(f"The extraction job is missing completed image entries: {name}")
        if catalogs and not catalogs_enabled:
            raise ValueError(f"The extraction job has a malformed image record: {name}")
        for output in catalogs:
            if not isinstance(output, dict) or not _safe_relative_path(output.get("path")) or not _valid_digest(output.get("sha256")) or output.get("converted") is not False:
                raise ValueError(f"The extraction job has a malformed output record for {name}")
            output_key = output["path"].replace("\\", "/").casefold()
            if not directory_key or not output_key.startswith(directory_key + "/"):
                raise ValueError(f"An output is outside its recorded image folder: {output['path']}")
            if output_key in owned_paths:
                raise ValueError(f"More than one extraction entry claims the output {output['path']}")
            if output_key.rsplit("/", 1)[-1] not in {"psong.mng", "pdisk.mng"}:
                raise ValueError(f"The extraction job has a malformed output record for {name}")
            owned_paths.add(output_key)
        if (catalogs_enabled and image["state"] == "complete"
                and {output["path"].replace("\\", "/").casefold() for output in catalogs}
                != _expected_catalog_paths(image, job["options"])):
            raise ValueError(f"The extraction job is missing completed image entries: {name}")
    return job


def _safe_relative_path(path):
    return (
        isinstance(path, str) and bool(path) and "\0" not in path
        and not path.startswith(("/", "\\")) and not re.match(r"^[A-Za-z]:", path)
        and all(part not in {"", ".", ".."} for part in path.replace("\\", "/").split("/"))
    )


def _valid_digest(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _expected_catalog_paths(image, options):
    catalog_sources = {
        directory.replace("\\", "/").casefold(): set(names)
        for directory, names in image.get("catalog_sources", {}).items()
    }
    expected = set()
    for name, entry in image["entries"].items():
        source_directory = name.replace("\\", "/").rpartition("/")[0].casefold()
        source_names = catalog_sources.get(source_directory, set())
        catalog_names = ({"PSONG.MNG", "PDISK.MNG"}
                         if options["generate_yamaha_catalogs"] or "PIANODIR.FIL" in source_names
                         else source_names)
        for output in entry["outputs"]:
            # Earlier jobs recorded whether the source took the MIDI naming
            # path or was converted. An extension alone proves neither.
            if output.get("is_midi", output["converted"] or entry.get("renamed_midi", False)):
                directory = output["path"].replace("\\", "/").rsplit("/", 1)[0]
                expected.update(f"{directory}/{catalog}".casefold() for catalog in catalog_names)
    return expected


def _valid_skipped_entry(job, name, entry, image):
    directory, _, basename = name.replace("\\", "/").rpartition("/")
    if entry.get("reason") == "original_catalog":
        sources = image.get("catalog_sources", {})
        return (
            basename.upper() in {"PSONG.MNG", "PDISK.MNG"}
            and not job["options"]["keep_original_catalogs"]
            and (job["options"]["generate_yamaha_catalogs"]
                 or job["options"]["preserve_yamaha_catalogs"] and isinstance(sources, dict)
                 and directory.casefold() in {key.replace("\\", "/").casefold() for key in sources})
        )
    return (
        entry.get("reason") == "eseq_directory"
        and basename.upper() in {"PIANODIR.FIL", "MUSIC.DIR"}
        and job["options"]["convert_eseq"] and not job["options"]["include_eseq_sources"]
    )


class ExtractionJob:
    def __init__(self, path, source_directory, output_directory, options, *, resume=False, check_cancelled=None):
        options = {"generate_yamaha_catalogs": False, "preserve_yamaha_catalogs": False,
                   "keep_original_catalogs": False, **options}
        self.path = os.path.abspath(os.fspath(path))
        if os.path.islink(self.path):
            raise ValueError("An extraction job cannot be written through a symbolic link.")
        self.root = os.path.realpath(output_directory)
        self.check_cancelled = check_cancelled
        self._saved_payload = None
        self._can_replace = bool(resume)
        if resume:
            self.data = read_extraction_job(self.path)
            if (
                self.data["source_directory"] != source_directory
                or self.data["output_directory"] != output_directory
                or self.data["options"] != options
            ):
                raise ValueError("The saved job uses different source, destination, or extraction options.")
        else:
            if os.path.lexists(self.path):
                raise ValueError("The extraction job already exists. Resume it or choose a new job path.")
            self.data = {
                "kind": "aps-bulk-extraction", "version": 5,
                "source_directory": source_directory, "output_directory": output_directory,
                "options": options, "images": {},
            }

    def save(self):
        payload = (json.dumps(self.data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        atomic_write_bytes(self.path, payload, replace_existing=self._can_replace)
        self._can_replace = True
        self._saved_payload = payload

    def remove_completed(self):
        """Discard only our own checkpoint after every image has completed."""
        if self._saved_payload is None or not self.data["images"] or any(
            image.get("state") != "complete"
            or image.get("entry_count") != len(image["entries"])
            or any(entry.get("state") not in {"complete", "skipped"} for entry in image["entries"].values())
            or (self.data["options"]["generate_yamaha_catalogs"] or self.data["options"]["preserve_yamaha_catalogs"])
            and not image.get("catalogs_complete")
            for image in self.data["images"].values()
        ):
            return False
        if os.path.islink(self.path):
            raise ValueError(f"The extraction job changed before cleanup: {self.path}")
        try:
            with open(self.path, "rb") as handle:
                if handle.read(len(self._saved_payload) + 1) != self._saved_payload:
                    raise ValueError(f"The extraction job changed before cleanup: {self.path}")
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise ValueError(f"Could not remove completed extraction job: {self.path} ({exc})") from exc
        return True

    def prepare_images(self, paths):
        names = {os.path.basename(path) for path in paths}
        if set(self.data["images"]) - names:
            raise ValueError("An image recorded in this job is missing from the source folder.")
        for path in paths:
            name = os.path.basename(path)
            if self.check_cancelled is not None:
                self.check_cancelled()
            digest = file_digest(path, self.check_cancelled)
            previous = self.data["images"].get(name)
            if previous is not None and previous.get("sha256") != digest:
                raise ValueError(f"Source image changed since this job was saved: {name}")
            if previous is None:
                self.data["images"][name] = {"sha256": digest, "state": "pending", "entries": {}}
        self.save()

    def safe_output_path(self, path):
        absolute = os.path.abspath(path)
        if os.path.commonpath((self.root, absolute)) != self.root or absolute != os.path.realpath(absolute):
            raise ValueError(f"Unsafe output path in extraction job: {path}")
        return absolute

    def image(self, name):
        return self.data["images"][name]

    def verify_image_unchanged(self, path, *, session=None):
        image = self.image(os.path.basename(path))
        # A replacement can be restored at the original path while the open
        # session still holds a copy of the wrong disk.
        fingerprint = getattr(session, "_source_fingerprint", None)
        digest = fingerprint.hex() if fingerprint is not None else file_digest(path, self.check_cancelled)
        if digest != image["sha256"]:
            if image["state"] == "running" and session is None:
                # The final check failed. Leave any files on disk untouched,
                # but never reuse them or mix them into the next attempt.
                expected = image["sha256"]
                image.clear()
                image.update(sha256=expected, state="failed", entries={})
            raise ValueError(f"Source image changed while extracting: {os.path.basename(path)}")

    def entry_complete(self, image_name, entry_name):
        entry = self.image(image_name)["entries"].get(entry_name, {})
        if entry.get("state") == "skipped":
            return _valid_skipped_entry(self.data, entry_name, entry, self.image(image_name))
        if entry.get("state") != "complete":
            return False
        if not entry.get("outputs"):
            return False
        for output in entry.get("outputs", []):
            try:
                path = self.safe_output_path(os.path.join(self.root, output["path"]))
                digest, is_midi = _digest_and_midi_header(path, self.check_cancelled)
                if digest != output["sha256"] or is_midi != output.get("is_midi", is_midi):
                    return False
                output["is_midi"] = is_midi
                if output.get("converted"):
                    with open(path, "rb") as handle:
                        inspect_music_bytes(handle.read())
            except (OSError, ValueError, KeyError):
                return False
        return True

    def catalogs_complete(self, image_name):
        options = self.data["options"]
        if not (options["generate_yamaha_catalogs"] or options["preserve_yamaha_catalogs"]):
            return True
        image = self.image(image_name)
        if not image.get("catalogs_complete"):
            return False
        if {output["path"].replace("\\", "/").casefold() for output in image.get("catalogs", [])} != _expected_catalog_paths(image, options):
            return False
        for output in image.get("catalogs", []):
            try:
                path = self.safe_output_path(os.path.join(self.root, output["path"]))
                if file_digest(path, self.check_cancelled) != output["sha256"]:
                    return False
            except (OSError, ValueError):
                return False
        return True

    def verified_catalog_digest(self, image_name, path):
        """Return the last checkpoint digest only while we still own this catalog."""
        path = self.safe_output_path(path)
        for output in self.image(image_name).get("catalogs", []):
            if os.path.join(self.root, output["path"]) != path:
                continue
            try:
                if output["sha256"] == file_digest(path, self.check_cancelled):
                    return output["sha256"]
            except FileNotFoundError:
                return None
            raise FileExistsError(f"A different catalog already exists: {path}")
        return None

    def checkpoint_catalog(self, image_name, path, expected_digest):
        output = self._output_record(path, False)
        if output["sha256"] != expected_digest:
            raise FileExistsError(f"A different catalog already exists: {path}")
        image = self.image(image_name)
        image["catalogs"] = [previous for previous in image.get("catalogs", [])
                             if previous["path"] != output["path"]] + [output]
        image["catalogs_complete"] = False
        self.save()

    def verified_source_path(self, image_name, entry_name):
        """Reuse a retained source without considering its conversion complete."""
        return self._verified_output_path(image_name, entry_name, converted=False)

    def verified_midi_path(self, image_name, entry_name):
        """Reuse a conversion even when preserving its source was interrupted."""
        return self._verified_output_path(image_name, entry_name, converted=True)

    def _verified_output_path(self, image_name, entry_name, *, converted):
        entry = self.image(image_name)["entries"].get(entry_name, {})
        for output in entry.get("outputs", []):
            if output.get("converted") != converted:
                continue
            try:
                path = self.safe_output_path(os.path.join(self.root, output["path"]))
                if file_digest(path, self.check_cancelled) == output["sha256"]:
                    if converted:
                        with open(path, "rb") as handle:
                            inspect_music_bytes(handle.read())
                    return path
            except (OSError, ValueError, KeyError):
                continue
        return None

    def _output_record(self, path, converted, *, check_cancelled=None):
        path = self.safe_output_path(path)
        if converted:
            with open(path, "rb") as handle:
                inspect_music_bytes(handle.read())
        digest, is_midi = _digest_and_midi_header(path, check_cancelled)
        return {
            "path": os.path.relpath(path, self.root), "sha256": digest,
            "converted": converted, "is_midi": is_midi,
        }

    def checkpoint_output(self, image_name, entry_name, path, *, converted=False):
        """Record a newly published output before another operation can cancel.

        Defer cooperative cancellation until this ownership record is saved.
        The entry remains retryable until all its requested outputs are ready.
        """
        output = self._output_record(path, converted)
        entry = self.image(image_name)["entries"][entry_name]
        entry["outputs"] = [
            previous for previous in entry["outputs"] if previous["path"] != output["path"]
        ] + [output]
        entry["state"] = "failed"
        self.save()

    def finish_entry(self, image_name, entry_name, paths, *, converted=False, renamed_midi=False,
                     failed=False, skip_reason="eseq_directory"):
        outputs = [self._output_record(path, is_converted, check_cancelled=self.check_cancelled)
                   for path, is_converted in paths]
        if not outputs and not _valid_skipped_entry(
            self.data, entry_name, {"reason": skip_reason}, self.image(image_name),
        ):
            raise ValueError(f"No output was verified for {entry_name}")
        self.image(image_name)["entries"][entry_name] = {
            "state": "failed" if failed else ("complete" if outputs else "skipped"), "outputs": outputs,
            "reason": "" if outputs else skip_reason,
            "converted": converted, "renamed_midi": renamed_midi,
        }
        self.save()
