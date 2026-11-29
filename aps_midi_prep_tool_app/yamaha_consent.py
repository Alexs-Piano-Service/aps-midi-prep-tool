"""A cancellable handoff from media workers to the user's consent dialog."""

import threading

from .read_progress import YAMAHA_PIANOSOFT_CATALOG_NAMES


class YamahaConsentRequest:
    def __init__(self):
        self.approved = False
        self._ready = threading.Event()
        self._lock = threading.Lock()

    def resolve(self, approved):
        # Cancellation wins if it resolved the request while the dialog was open.
        with self._lock:
            if not self._ready.is_set():
                self.approved = bool(approved)
                self._ready.set()

    def wait(self, timeout=None):
        return self._ready.wait(timeout)


def listing_confirms_yamaha_pianosoft(listing):
    """Recognize actual Yamaha catalog files without reading their contents."""
    return any(
        entry.path.casefold() in YAMAHA_PIANOSOFT_CATALOG_NAMES
        for entry in getattr(listing, "entries", ()) if not entry.is_directory and not entry.directory
    )


def session_has_possible_yamaha_protection(session, listing):
    """Recognize physical protection evidence without reading song fingerprints."""
    if any((report.get("sector_map") or {}).get("expected_yamaha_protection", 0)
           for report in (getattr(session, "gw_sector_reports", ()) or ())):
        return True
    if not getattr(session, "source_boot_sector_repaired", False):
        return False
    return any(
        entry.path.rsplit("/", 1)[-1].casefold() in {"pianodir.fil", "psong.mng"}
        for entry in listing.entries if not entry.is_directory and not entry.directory
    )


def session_requires_yamaha_consent(session, listing):
    """Recognize protection or complete Smart fingerprints before handing off a read."""
    if session_has_possible_yamaha_protection(session, listing):
        return True
    entries = {entry.path.rsplit("/", 1)[-1].casefold(): entry.path
               for entry in listing.entries if not entry.is_directory and not entry.directory}
    if "psong.mng" not in entries:
        return False
    from .smart_pianosoft import parse_smart_pianosoft_song_catalog
    from .smart_pianosoft_midi import validate_sps_fingerprints

    try:
        with open(session.extract_file(entries["psong.mng"]), "rb") as source:
            songs = parse_smart_pianosoft_song_catalog(source.read())
        if not songs:
            return False
        for song in songs:
            path = entries.get(song.filename.casefold())
            if path is None:
                return False
            validate_sps_fingerprints(session.extract_file(path))
    except ValueError:
        return False
    return True
