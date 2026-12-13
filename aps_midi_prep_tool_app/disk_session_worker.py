import errno
import threading
import traceback

from PySide6.QtCore import QThread, Signal

from .yamaha_consent import (
    YamahaConsentRequest,
    listing_confirms_yamaha_pianosoft,
    session_has_possible_yamaha_protection,
    session_requires_yamaha_consent,
)

from .bulk_extraction import bulk_extract_images
from .emulator_image_builder import build_emulator_disk_images
from .floppy_image import (
    BlankDiskImageError,
    FloppyImageSession,
    FloppyImageError,
    FloppyDependencyError,
    FloppyWorkingCopyError,
    FloppyCaptureReadError,
    FloppyOperationCancelled,
    GreaseweazleConversionError,
    capture_floppy_drive_image,
    capture_logical_floppy_image,
    capture_greaseweazle_floppy_image,
    convert_greaseweazle_image_file,
    image_extension,
    RAW_IMAGE_EXTENSIONS,
)


class _CancellableDiskWorker(QThread):
    progressChanged = Signal(int, int, str)
    readPhaseChanged = Signal(str)
    greaseweazleProgressChanged = Signal(object)
    yamahaProtectionDetected = Signal()
    yamahaPianoSoftConfirmed = Signal(str)
    yamahaConsentRequested = Signal(object)
    operationCancelled = Signal(str)
    CANCELLED_MESSAGE = "Operation cancelled."

    def __init__(self, parent=None):
        super().__init__(parent)
        self._cancel_was_requested = False
        self.yamaha_consent_required = False
        self._yamaha_consent_accepted = False
        self._yamaha_consent_request = None
        self._yamaha_protection_detected = False
        self._yamaha_pianosoft_confirmed = False
        self._yamaha_pianosoft_album_title = ""

    def cancel(self):
        self._cancel_was_requested = True
        self.requestInterruption()
        request = self._yamaha_consent_request
        if request is not None:
            request.resolve(False)

    def _request_yamaha_consent(self):
        self._raise_if_cancelled()
        if not self.yamaha_consent_required or self._yamaha_consent_accepted:
            return
        request = self._yamaha_consent_request = YamahaConsentRequest()
        try:
            self.yamahaConsentRequested.emit(request)
            while not request.wait(.05):
                self._raise_if_cancelled()
            if not request.approved:
                self.cancel()
            self._raise_if_cancelled()
            self._yamaha_consent_accepted = True
        finally:
            if self._cancel_requested():
                request.resolve(False)
            self._yamaha_consent_request = None

    def _confirm_yamaha_session(self, session, listing):
        if listing_confirms_yamaha_pianosoft(listing):
            self._confirm_yamaha_pianosoft()
            title = self._read_yamaha_pianosoft_album_title(session, listing)
            if title:
                self._confirm_yamaha_pianosoft(title)
        if session_has_possible_yamaha_protection(session, listing):
            self._note_yamaha_protection()
        if self.yamaha_consent_required and session_requires_yamaha_consent(session, listing):
            self._request_yamaha_consent()
        session._yamaha_consent_granted = not self.yamaha_consent_required or self._yamaha_consent_accepted

    def _confirm_yamaha_capture(self, path, sector_map):
        """Pause before publishing known protected or Smart captured media."""
        self._raise_if_cancelled()
        if (sector_map or {}).get("expected_yamaha_protection", 0):
            self._note_yamaha_protection()
            self._request_yamaha_consent()
            return
        if not self.yamaha_consent_required or self._yamaha_consent_accepted:
            return
        # Raw bytes are already acquired; inspect only a disposable working
        # copy. Unknown flux containers need their decoded sector map instead
        # of another physical read or a speculative format conversion.
        if image_extension(path) not in RAW_IMAGE_EXTENSIONS:
            return
        session = None
        try:
            session = FloppyImageSession.load(path, cancel_callback=self._cancel_requested)
            if (sector_map or {}).get("boot_sector_reconstructed", False):
                session.source_boot_sector_repaired = True
            self._confirm_yamaha_session(session, session.list_entries())
        except FloppyOperationCancelled:
            raise
        except (FloppyDependencyError, FloppyWorkingCopyError):
            raise
        except (FloppyImageError, ValueError):
            # Exact captures are allowed to preserve unformatted/non-FAT data;
            # failed classification does not authorize inventing Yamaha data.
            pass
        finally:
            if session is not None:
                session.cleanup()

    def _cancel_requested(self):
        return self._cancel_was_requested or self.isInterruptionRequested()

    def _raise_if_cancelled(self):
        if self._cancel_requested():
            raise FloppyOperationCancelled(self.CANCELLED_MESSAGE)

    def _note_yamaha_protection(self):
        if not self._yamaha_protection_detected:
            self._yamaha_protection_detected = True
            self.yamahaProtectionDetected.emit()

    def _confirm_yamaha_pianosoft(self, album_title=""):
        title = str(album_title or "").strip()
        if self._yamaha_pianosoft_confirmed and (
            not title or title == self._yamaha_pianosoft_album_title
        ):
            return
        self._yamaha_pianosoft_confirmed = True
        self._yamaha_pianosoft_album_title = title
        self.yamahaPianoSoftConfirmed.emit(title)

    def _read_yamaha_pianosoft_album_title(self, session, listing):
        """Read optional album metadata from the acquired working copy only."""
        from .smart_pianosoft import parse_smart_pianosoft_disk_title
        from .yamaha_catalogs import yamaha_metadata_from_pianodir_bytes

        entries = {entry.path.casefold(): entry.path for entry in listing.entries
                   if not entry.is_directory and not entry.directory}
        for name in ("pdisk.mng", "pianodir.fil"):
            path = entries.get(name)
            if path is None:
                continue
            self._raise_if_cancelled()
            try:
                with open(session.extract_file(path), "rb") as source:
                    payload = source.read(1024 * 1024 + 1)
                if len(payload) > 1024 * 1024:
                    continue
                title = (parse_smart_pianosoft_disk_title(payload) if name == "pdisk.mng"
                         else yamaha_metadata_from_pianodir_bytes(payload).disk_title)
                if title.strip():
                    return title.strip()
            except FloppyOperationCancelled:
                raise
            except (FloppyImageError, OSError, ValueError):
                # Album labels are optional; malformed or inaccessible metadata
                # must not prevent the already-acquired disk from opening.
                continue
        return ""

    def _emit_progress(self, step, total, message):
        self._raise_if_cancelled()
        phase = getattr(message, "read_phase", None)
        if phase is not None:
            self.readPhaseChanged.emit(phase)
        greaseweazle_progress = getattr(message, "greaseweazle_progress", None)
        if greaseweazle_progress is not None:
            self.greaseweazleProgressChanged.emit(greaseweazle_progress)
        if getattr(message, "yamaha_pianosoft_confirmed", False):
            self._confirm_yamaha_pianosoft()
        status = str(message).casefold()
        if "yamaha copy protection?" in status:
            self._note_yamaha_protection()
            self._request_yamaha_consent()
        elif "possible yamaha-protected disk recognized;" in status:
            self._note_yamaha_protection()
        self.progressChanged.emit(int(step or 0), int(total or 0), str(message or ""))
        self._raise_if_cancelled()

    def _looks_cancelled(self, exc):
        text = str(exc or "").strip().lower()
        return "cancelled" in text or "canceled" in text

    def _should_treat_as_cancelled(self, exc):
        return (
            isinstance(exc, FloppyOperationCancelled)
            or self._cancel_requested()
            or self._looks_cancelled(exc)
        )

    def _emit_cancelled(self, exc=None):
        message = str(exc or "").strip() if exc is not None else ""
        self.operationCancelled.emit(message or self.CANCELLED_MESSAGE)


class DiskSessionLoadWorker(_CancellableDiskWorker):
    sessionLoaded = Signal(object, object)
    captureReady = Signal(object)
    loadFailed = Signal(str)
    loadFailedWithDetails = Signal(object)

    def __init__(self, load_kind, source, *, final_total=0, final_message="", parent=None):
        super().__init__(parent)
        self.load_kind = load_kind
        self.source = source
        self.final_total = int(final_total or 0)
        self.final_message = final_message or ""
        self.read_diagnostics = {}
        self.failure_stage = "acquisition"
        self.failure_details = {}

    def _failure_details(self, exc):
        # Read evidence describes acquisition, not the cause of a later failure.
        # Inspect chained exceptions as native/storage errors can be wrapped.
        causes = []
        cause = exc
        while cause is not None and cause not in causes:
            causes.append(cause)
            cause = cause.__cause__ or cause.__context__
        source_path = getattr(self.source, "path", self.source if isinstance(self.source, str) else "")
        local_copy_failure = (
            any(isinstance(error, FloppyWorkingCopyError) for error in causes)
            or self.read_diagnostics.get("failure_scope") == "local_working_copy"
        )
        source_access_denied = not local_copy_failure and any(
            (getattr(error, "errno", None) in {errno.EACCES, errno.EPERM}
             or getattr(error, "winerror", None) == 5)
            and (
                (source_path and getattr(error, "filename", None) == source_path)
                or (self.load_kind == "floppy_usb" and self.failure_stage == "acquisition"
                    and isinstance(error, FloppyImageError)
                    and getattr(error, "winerror", None) == 5)
            )
            for error in causes
        )
        if any(isinstance(error, (ImportError, FloppyDependencyError)) for error in causes):
            category = "dependency"
        elif source_access_denied:
            category = "source_access"
        elif (local_copy_failure
              or any(isinstance(error, OSError) and (
                  error.errno in {errno.ENOSPC, errno.EACCES, errno.EPERM, errno.EROFS,
                                  errno.ENOENT, errno.EDQUOT}
                  or getattr(error, "winerror", None) in {2, 3, 5, 39, 112}
              ) for error in causes)):
            category = "local_storage"
        elif (self.failure_stage in {"acquisition", "listing"}
              and isinstance(exc, FloppyImageError)):
            category = "media_filesystem"
        else:
            category = "application"
        return {
            "type": "floppy_read" if category == "media_filesystem" else category,
            "failure_stage": self.failure_stage,
            "exception_type": type(exc).__name__,
            "recoverable": category == "media_filesystem",
            "message": str(exc), "source": self.source,
            "read_diagnostics": self.read_diagnostics,
            "traceback": traceback.format_exc(),
        }

    def _remember_read_diagnostics(self, source):
        value = getattr(source, "read_diagnostics", None)
        if isinstance(value, dict) and value:
            self.read_diagnostics = dict(value)

    def run(self):
        session = None
        capture = None
        self.read_diagnostics = {}
        self.failure_stage = "acquisition"
        self.failure_details = {}
        try:
            if self.load_kind == "image":
                session = FloppyImageSession.load(
                    self.source,
                    progress_callback=self._emit_progress,
                    cancel_callback=self._cancel_requested,
                )
            elif self.load_kind == "floppy_usb":
                session = FloppyImageSession.load_floppy(
                    self.source,
                    progress_callback=self._emit_progress,
                    cancel_callback=self._cancel_requested,
                )
            elif self.load_kind == "floppy_gw":
                session = FloppyImageSession.load_greaseweazle(
                    self.source,
                    progress_callback=self._emit_progress,
                    cancel_callback=self._cancel_requested,
                )
            elif self.load_kind == "floppy_gw_capture_only":
                source = self.source
                if isinstance(source, dict):
                    source = source.get("gw_source")
                capture = FloppyImageSession.capture_greaseweazle_archival(
                    source,
                    progress_callback=self._emit_progress,
                    cancel_callback=self._cancel_requested,
                )
                self.failure_stage = "consent"
                self._confirm_yamaha_capture(capture.capture_path, capture.sector_map)
                if self.final_message:
                    self._emit_progress(self.final_total, self.final_total, self.final_message)
                self._raise_if_cancelled()
                self.captureReady.emit(
                    {
                        "capture": capture,
                        "recover_after_capture": bool(
                            isinstance(self.source, dict)
                            and self.source.get("recover_after_capture")
                        ),
                    }
                )
                capture = None
                return
            elif self.load_kind == "floppy_gw_capture":
                session = FloppyImageSession.load_greaseweazle_capture(
                    self.source["gw_source"],
                    self.source["capture_path"],
                    self.source["disk_format"],
                    progress_callback=self._emit_progress,
                    cancel_callback=self._cancel_requested,
                )
            else:
                raise ValueError(f"Unsupported disk session load kind: {self.load_kind}")

            self._remember_read_diagnostics(session)
            self.readPhaseChanged.emit("organize")
            if self.final_message:
                self._emit_progress(self.final_total, self.final_total, self.final_message)

            self._raise_if_cancelled()
            self.failure_stage = "listing"
            listing = session.list_entries()
            self.failure_stage = "consent"
            self._confirm_yamaha_session(session, listing)
            self._raise_if_cancelled()
            self.failure_stage = "handoff"
            self.sessionLoaded.emit(session, listing)
            session = None
        except FloppyOperationCancelled as exc:
            self._remember_read_diagnostics(exc)
            if session is not None:
                session.cleanup()
            if capture is not None:
                capture.cleanup()
            self._emit_cancelled(exc)
        except Exception as exc:
            self._remember_read_diagnostics(exc)
            self.failure_details = self._failure_details(exc)
            if session is not None:
                session.cleanup()
            if capture is not None:
                capture.cleanup()
            if self._should_treat_as_cancelled(exc):
                self._emit_cancelled(exc)
                return
            if not self.failure_details["recoverable"]:
                self.loadFailedWithDetails.emit(self.failure_details)
                return
            if isinstance(exc, BlankDiskImageError):
                details = {
                    **self.failure_details,
                    "type": "blank_disk_image",
                    "message": str(exc),
                    "sector_map": exc.sector_map,
                    "disk_format": exc.disk_format,
                    "source_path": exc.source_path,
                    "source": self.source,
                }
                if self.read_diagnostics:
                    details["read_diagnostics"] = self.read_diagnostics
                self.loadFailedWithDetails.emit(details)
                return
            if isinstance(exc, GreaseweazleConversionError):
                details = {
                    **self.failure_details,
                    "type": "greaseweazle_conversion",
                    "message": str(exc),
                    "sector_map": exc.sector_map,
                    "disk_format": exc.disk_format,
                    "capture_path": exc.capture_path,
                    "reason": exc.reason,
                    "suggested_format": exc.suggested_format,
                    "source": self.source,
                }
                details.update(getattr(exc, "details", {}) or {})
                if self.read_diagnostics:
                    details["read_diagnostics"] = self.read_diagnostics
                self.loadFailedWithDetails.emit(details)
                return
            self.loadFailedWithDetails.emit(self.failure_details)


class BulkExtractionWorker(_CancellableDiskWorker):
    extractionFinished = Signal(object)
    extractionFailed = Signal(str)
    detailedProgressChanged = Signal(object)

    def __init__(
        self,
        source_directory,
        output_directory,
        *,
        convert_eseq=False,
        preserve_volume_controls=False,
        include_eseq_sources=False,
        long_midi_filenames=False,
        trim_title_spaces=False,
        use_album_names=True,
        generate_yamaha_catalogs=False,
        preserve_yamaha_catalogs=False,
        keep_original_catalogs=False,
        language_code=None,
        job_record_path=None,
        resume=False,
        parent=None,
    ):
        super().__init__(parent)
        self.source_directory = source_directory
        self.output_directory = output_directory
        self.convert_eseq = bool(convert_eseq)
        self.preserve_volume_controls = bool(preserve_volume_controls)
        self.include_eseq_sources = bool(include_eseq_sources)
        self.long_midi_filenames = bool(long_midi_filenames)
        self.trim_title_spaces = bool(trim_title_spaces)
        self.use_album_names = bool(use_album_names)
        self.generate_yamaha_catalogs = bool(generate_yamaha_catalogs)
        self.preserve_yamaha_catalogs = bool(preserve_yamaha_catalogs)
        self.keep_original_catalogs = bool(keep_original_catalogs)
        self.language_code = language_code
        self.job_record_path = job_record_path
        self.resume = bool(resume)

    def _emit_detailed_progress(self, detail):
        self._raise_if_cancelled()
        self.detailedProgressChanged.emit(dict(detail or {}))
        self._raise_if_cancelled()

    def run(self):
        try:
            result = bulk_extract_images(
                self.source_directory,
                self.output_directory,
                convert_eseq=self.convert_eseq,
                preserve_volume_controls=self.preserve_volume_controls,
                include_eseq_sources=self.include_eseq_sources,
                long_midi_filenames=self.long_midi_filenames,
                trim_title_spaces=self.trim_title_spaces,
                use_album_names=self.use_album_names,
                generate_yamaha_catalogs=self.generate_yamaha_catalogs,
                preserve_yamaha_catalogs=self.preserve_yamaha_catalogs,
                keep_original_catalogs=self.keep_original_catalogs,
                language_code=self.language_code,
                job_record_path=self.job_record_path,
                resume=self.resume,
                progress_callback=self._emit_progress,
                progress_detail_callback=self._emit_detailed_progress,
                cancel_callback=self._cancel_requested,
            )
            self._raise_if_cancelled()
            self.extractionFinished.emit(result)
        except FloppyOperationCancelled as exc:
            self._emit_cancelled(exc)
        except Exception as exc:
            if self._should_treat_as_cancelled(exc):
                self._emit_cancelled(exc)
                return
            self.extractionFailed.emit(str(exc))


class EmulatorImageBuildWorker(_CancellableDiskWorker):
    buildFinished = Signal(object)
    buildFailed = Signal(str)
    buildRecoveryAvailable = Signal(object)
    overwriteRequested = Signal(object)
    previewRequested = Signal(object)
    CANCELLED_MESSAGE = "Emulator image creation cancelled."

    def __init__(
        self,
        source_directory,
        output_directory,
        *,
        prefix,
        starting_number,
        safety_margin_bytes,
        album_title,
        disk_format,
        output_ext,
        output_content="eseq",
        catalog_number="",
        require_midi_type0=False,
        preserve_catalog_midi=False,
        generate_yamaha_catalogs=False,
        preserve_yamaha_catalogs=False,
        include_subfolders=True,
        include_backups=False,
        expected_song_count=None,
        disk_layout="fill",
        shuffle=False,
        include_song_lists=False,
        language_code=None,
        parent=None,
    ):
        super().__init__(parent)
        self.source_directory = source_directory
        self.output_directory = output_directory
        self.prefix = prefix
        self.starting_number = int(starting_number)
        self.safety_margin_bytes = int(safety_margin_bytes)
        self.album_title = album_title
        self.catalog_number = catalog_number
        self.disk_format = disk_format
        self.output_ext = output_ext
        self.output_content = output_content
        self.require_midi_type0 = bool(require_midi_type0)
        self.preserve_catalog_midi = bool(preserve_catalog_midi)
        self.generate_yamaha_catalogs = bool(generate_yamaha_catalogs)
        self.preserve_yamaha_catalogs = bool(preserve_yamaha_catalogs)
        self.include_subfolders = bool(include_subfolders)
        self.include_backups = bool(include_backups)
        self.expected_song_count = expected_song_count
        self.disk_layout = disk_layout
        self.shuffle = bool(shuffle)
        self.include_song_lists = bool(include_song_lists)
        self.language_code = language_code
        self._overwrite_response = False
        self._overwrite_response_event = threading.Event()
        self._preview_response = None
        self._preview_response_event = threading.Event()

    def cancel(self):
        super().cancel()
        self._overwrite_response_event.set()
        self._preview_response_event.set()

    def resolve_preview_request(self, decision):
        self._preview_response = decision
        self._preview_response_event.set()

    def _request_preview(self, preview):
        self._raise_if_cancelled()
        self._preview_response = None
        self._preview_response_event.clear()
        self.previewRequested.emit(preview)
        while not self._preview_response_event.wait(0.1):
            self._raise_if_cancelled()
        self._raise_if_cancelled()
        return self._preview_response

    def resolve_overwrite_request(self, approved):
        self._overwrite_response = bool(approved)
        self._overwrite_response_event.set()

    def _request_overwrite_confirmation(self, existing_paths):
        self._raise_if_cancelled()
        self._overwrite_response = False
        self._overwrite_response_event.clear()
        # Preserve the tuple-compatible emulator request's retirement details.
        self.overwriteRequested.emit(existing_paths or ())
        while not self._overwrite_response_event.wait(0.1):
            self._raise_if_cancelled()
        self._raise_if_cancelled()
        return self._overwrite_response

    def run(self):
        try:
            result = build_emulator_disk_images(
                self.source_directory,
                self.output_directory,
                prefix=self.prefix,
                starting_number=self.starting_number,
                safety_margin_bytes=self.safety_margin_bytes,
                album_title=self.album_title,
                catalog_number=self.catalog_number,
                disk_format=self.disk_format,
                output_ext=self.output_ext,
                output_content=self.output_content,
                require_midi_type0=self.require_midi_type0,
                preserve_catalog_midi=self.preserve_catalog_midi,
                generate_yamaha_catalogs=self.generate_yamaha_catalogs,
                preserve_yamaha_catalogs=self.preserve_yamaha_catalogs,
                include_subfolders=self.include_subfolders,
                include_backups=self.include_backups,
                expected_song_count=self.expected_song_count,
                disk_layout=self.disk_layout,
                shuffle=self.shuffle,
                include_song_lists=self.include_song_lists,
                overwrite_callback=self._request_overwrite_confirmation,
                review_callback=self._request_preview,
                language_code=self.language_code,
                progress_callback=self._emit_progress,
                cancel_callback=self._cancel_requested,
            )
            self._raise_if_cancelled()
            self.buildFinished.emit(result)
        except Exception as exc:
            rollback_errors = tuple(getattr(exc, "rollback_errors", ()) or ())
            recovery_directory = getattr(exc, "recovery_directory", "") or ""
            retained_paths = tuple(getattr(exc, "retained_paths", ()) or ())
            cancelled = self._should_treat_as_cancelled(exc)
            # Recovery must take precedence over cancellation, including when
            # the builder raises FloppyOperationCancelled after a safe rollback.
            # Send a snapshot so the GUI keeps the paths after worker cleanup.
            if rollback_errors or recovery_directory or retained_paths:
                self.buildRecoveryAvailable.emit({
                    "cancelled": cancelled,
                    "message": str(exc),
                    "rollback_errors": rollback_errors,
                    "recovery_directory": recovery_directory,
                    "retained_paths": retained_paths,
                })
                return
            if cancelled:
                self._emit_cancelled(exc)
                return
            self.buildFailed.emit(str(exc))


class DiskImageCaptureWorker(_CancellableDiskWorker):
    captureFinished = Signal(object)
    captureFailed = Signal(str)
    captureRecoveryAvailable = Signal(object)

    def __init__(self, source_kind, source, output_path, *, disk_format=None, exact_failure=None,
                 random_suffixes=True, replace_existing=False, parent=None):
        super().__init__(parent)
        self.source_kind = source_kind
        self.source = source
        self.output_path = output_path
        self.disk_format = disk_format
        self.exact_failure = exact_failure
        self.random_suffixes = bool(random_suffixes)
        self.replace_existing = bool(replace_existing)

    def run(self):
        try:
            if self.source_kind == "floppy_usb":
                output_path = capture_floppy_drive_image(
                    self.source,
                    self.output_path,
                    disk_format=self.disk_format,
                    progress_callback=self._emit_progress,
                    cancel_callback=self._cancel_requested,
                    before_publish=self._confirm_yamaha_capture,
                    replace_existing=self.replace_existing,
                )
            elif self.source_kind == "floppy_usb_recovery":
                recovery_result = capture_logical_floppy_image(
                    self.source, self.output_path, disk_format=self.disk_format,
                    exact_failure=self.exact_failure,
                    random_suffixes=self.random_suffixes,
                    progress_callback=self._emit_progress, cancel_callback=self._cancel_requested,
                    before_publish=self._confirm_yamaha_capture,
                    replace_existing=self.replace_existing,
                )
                output_path = recovery_result["output_path"]
            elif self.source_kind == "floppy_gw":
                capture_result = capture_greaseweazle_floppy_image(
                    self.source,
                    self.output_path,
                    progress_callback=self._emit_progress,
                    cancel_callback=self._cancel_requested,
                    before_publish=self._confirm_yamaha_capture,
                    replace_existing=self.replace_existing,
                )
                if isinstance(capture_result, tuple):
                    output_path, sector_map = capture_result
                else:
                    output_path = capture_result
                    sector_map = {}
            elif self.source_kind == "image_convert":
                self._confirm_yamaha_capture(self.source, {})
                output_path, sector_map = convert_greaseweazle_image_file(
                    self.source,
                    self.output_path,
                    self.disk_format,
                    progress_callback=self._emit_progress,
                    cancel_callback=self._cancel_requested,
                    before_publish=self._confirm_yamaha_capture,
                    replace_existing=self.replace_existing,
                )
            else:
                raise ValueError(f"Unsupported disk image capture source kind: {self.source_kind}")

            self._raise_if_cancelled()
            sector_map = locals().get("sector_map", {})
            self.captureFinished.emit(
                {
                    "output_path": output_path,
                    "source_kind": self.source_kind,
                    "source": self.source,
                    "disk_format": self.disk_format,
                    "sector_map": sector_map,
                    **locals().get("recovery_result", {}),
                }
            )
        except FloppyOperationCancelled as exc:
            self._emit_cancelled(exc)
        except FloppyCaptureReadError as exc:
            if self._should_treat_as_cancelled(exc):
                self._emit_cancelled(exc)
            else:
                self.captureRecoveryAvailable.emit({"message": str(exc), "diagnostics": exc.diagnostics})
        except Exception as exc:
            if self._should_treat_as_cancelled(exc):
                self._emit_cancelled(exc)
                return
            self.captureFailed.emit(str(exc))


class DiskSessionRecoveryWorker(_CancellableDiskWorker):
    sessionRecovered = Signal(object, object)
    recoveryFailed = Signal(str)

    def __init__(self, load_kind, source, *, final_total=100, final_message="", parent=None):
        super().__init__(parent)
        self.load_kind = load_kind
        self.source = source
        self.final_total = int(final_total or 100)
        self.final_message = final_message or ""
        self.recovery_diagnostics = {}

    @staticmethod
    def _diagnostics_payload(value):
        if value is None:
            return {}
        if isinstance(value, dict):
            return dict(value)
        to_dict = getattr(value, "to_dict", None)
        if callable(to_dict):
            try:
                payload = to_dict()
            except Exception:
                return {}
            return dict(payload) if isinstance(payload, dict) else {}
        return {}

    def run(self):
        session = None
        try:
            session = FloppyImageSession.recover(
                self.load_kind,
                self.source,
                progress_callback=self._emit_progress,
                cancel_callback=self._cancel_requested,
            )
            self.recovery_diagnostics = self._diagnostics_payload(
                getattr(session, "recovery_diagnostics", None)
            )
            self.readPhaseChanged.emit("organize")
            if self.final_message:
                self._emit_progress(self.final_total, self.final_total, self.final_message)
            self._raise_if_cancelled()
            listing = session.list_entries()
            self._confirm_yamaha_session(session, listing)
            self._raise_if_cancelled()
            self.sessionRecovered.emit(session, listing)
            session = None
        except FloppyOperationCancelled as exc:
            if session is not None:
                session.cleanup()
            cancellation_diagnostics = self._diagnostics_payload(
                getattr(exc, "diagnostics", None)
            )
            if cancellation_diagnostics:
                self.recovery_diagnostics = cancellation_diagnostics
            self._emit_cancelled(exc)
        except Exception as exc:
            if session is not None:
                session.cleanup()
            failure_diagnostics = self._diagnostics_payload(
                getattr(exc, "diagnostics", None)
            )
            if failure_diagnostics:
                self.recovery_diagnostics = failure_diagnostics
            if self._should_treat_as_cancelled(exc):
                self._emit_cancelled(exc)
                return
            self.recoveryFailed.emit(str(exc))


class DiskSessionFormatWorker(_CancellableDiskWorker):
    sessionFormatted = Signal(object, object)
    formatFailed = Signal(str)

    def __init__(
        self,
        source_kind,
        source,
        *,
        disk_format=None,
        eseq_disk=False,
        volume_label="YAMAHA",
        parent=None,
    ):
        super().__init__(parent)
        self.source_kind = source_kind
        self.source = source
        self.disk_format = disk_format
        self.eseq_disk = bool(eseq_disk)
        self.volume_label = volume_label or "YAMAHA"

    def run(self):
        session = None
        try:
            if self.source_kind == "floppy_usb":
                session = FloppyImageSession.format_usb_floppy(
                    self.source,
                    self.disk_format,
                    eseq_disk=self.eseq_disk,
                    volume_label=self.volume_label,
                    progress_callback=self._emit_progress,
                    cancel_callback=self._cancel_requested,
                )
            elif self.source_kind == "floppy_gw":
                session = FloppyImageSession.format_greaseweazle_floppy(
                    self.source,
                    eseq_disk=self.eseq_disk,
                    volume_label=self.volume_label,
                    progress_callback=self._emit_progress,
                    cancel_callback=self._cancel_requested,
                )
            else:
                raise ValueError(f"Unsupported disk session format kind: {self.source_kind}")

            listing = session.list_entries()
            self.sessionFormatted.emit(session, listing)
            session = None
        except FloppyOperationCancelled as exc:
            if session is not None:
                session.cleanup()
            self._emit_cancelled(exc)
        except Exception as exc:
            if session is not None:
                session.cleanup()
            if self._should_treat_as_cancelled(exc):
                self._emit_cancelled(exc)
                return
            self.formatFailed.emit(str(exc))


class DiskSessionCommitWorker(_CancellableDiskWorker):
    commitFinished = Signal(object)
    commitFailed = Signal(str)

    def __init__(self, session, operations, parent=None):
        super().__init__(parent)
        self.session = session
        self.operations = dict(operations or {})

    def run(self):
        try:
            self.session.commit_to_source(
                **self.operations,
                progress_callback=self._emit_progress,
                cancel_callback=self._cancel_requested,
            )
            listing = self.session.list_entries()
            self.commitFinished.emit(listing)
        except FloppyOperationCancelled as exc:
            self._emit_cancelled(exc)
        except Exception as exc:
            if self._should_treat_as_cancelled(exc):
                self._emit_cancelled(exc)
                return
            self.commitFailed.emit(str(exc))


class DiskSessionWriteTargetWorker(_CancellableDiskWorker):
    writeFinished = Signal()
    writeFailed = Signal(str)

    def __init__(self, session, target_kind, target, operations, parent=None, file_level=False, verify_after_write=False,
                 temporary_directory=None):
        super().__init__(parent)
        self.session = session
        self.target_kind = target_kind
        self.target = target
        self.operations = dict(operations or {})
        self.file_level = bool(file_level)
        self.verify_after_write = bool(verify_after_write)
        self.temporary_directory = temporary_directory

    def run(self):
        try:
            self.session.write_to_floppy_target(
                self.target_kind,
                self.target,
                **self.operations,
                file_level=self.file_level,
                verify_after_write=self.verify_after_write,
                progress_callback=self._emit_progress,
                cancel_callback=self._cancel_requested,
            )
            self.writeFinished.emit()
        except FloppyOperationCancelled as exc:
            self._emit_cancelled(exc)
        except Exception as exc:
            if self._should_treat_as_cancelled(exc):
                self._emit_cancelled(exc)
                return
            self.writeFailed.emit(str(exc))
        finally:
            if self.temporary_directory is not None:
                self.temporary_directory.cleanup()
                self.temporary_directory = None
