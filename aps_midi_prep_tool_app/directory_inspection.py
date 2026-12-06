"""Connect directory status rows to source files or temporary catalog previews."""

import hashlib
import os
from pathlib import Path

from .catalog_table import CATALOG_PREVIEW_ROLE, is_catalog_preview_row
from .eseq_pianodir import (
    MUSICDIR_FILENAME, PIANODIR_FILENAME, PIANODIR_ROW_PATH, PianodirTrackEntry,
    build_music_dir_bytes, build_pianodir_bytes,
)
from .floppy_image import FloppyImageError
from .yamaha_catalog_delivery import image_catalog_payloads, regular_catalog_payloads


def _eseq_preview(window, name):
    image_mode = window.is_image_mode()
    entries = []
    for row in window._current_eseq_rows():
        source = window.table.item(row, 1).text()
        material = (window._pending_or_extracted_image_path(source) if image_mode
                    else window._regular_source_material_path(source))
        filename = (window._final_image_path(source) if image_mode
                    else window._regular_row_output_filename(row))
        entries.append(PianodirTrackEntry(
            filename, material, window._row_raw_title(row),
            catalog_title_bytes=window._pianodir_catalog_title_for_source(source),
        ))
    if name == MUSICDIR_FILENAME:
        return build_music_dir_bytes(entries)
    metadata = (window._image_pianodir_metadata_for_save() if image_mode
                else window._regular_pianodir_metadata_for_save())
    return build_pianodir_bytes(entries, metadata=metadata)


def attach_directory_rows(window, items):
    """Associate synthetic rows without adding preview files to staged inputs."""
    table = getattr(window, "table", None)
    if table is None:
        return items
    image_mode = window.is_image_mode()
    by_source = {item["source_path"]: item for item in items}
    planned = None
    for row in range(table.rowCount()):
        source_item = table.item(row, 1)
        source = source_item.text() if source_item is not None else ""
        if source in by_source:
            by_source[source]["row"] = row
            continue
        filename = table.item(row, 3)
        special = source == PIANODIR_ROW_PATH
        if not special and not is_catalog_preview_row(window, row):
            continue
        name = filename.text() if filename is not None else PIANODIR_FILENAME
        if special:
            candidates = [item for item in items
                          if item["display_name"].upper() == name.upper()]
            preferred = getattr(window, "regularPianodirSourcePath", "") if not image_mode else name
            existing = next((item for item in candidates if item["source_path"] == preferred), None)
            existing = existing or (candidates[0] if candidates else None)
            if existing is not None:
                existing["row"] = row
                continue
        else:
            source = filename.data(CATALOG_PREVIEW_ROLE)
            if source in by_source:
                by_source[source]["row"] = row
                continue
        try:
            if special:
                payload = _eseq_preview(window, name.upper())
            else:
                if planned is None:
                    planned = (image_catalog_payloads(window, for_folder_export=window._is_file_output_import())
                               if image_mode else regular_catalog_payloads(window, retain_unlisted=True))
                payload = planned.get(source)
                if payload is None:
                    continue
            identity = hashlib.sha256(str(source).encode("utf-8")).hexdigest()
            path = Path(window._ensure_midi_scratch_dir()) / f"inspection_{identity}_{os.path.basename(name)}"
            path.write_bytes(payload)
        except (OSError, ValueError, FloppyImageError):
            # An unreadable source must not hide the other inspectable files.
            continue
        item = {"kind": "catalog", "display_name": name, "label": name,
                "path": str(path), "source_path": source, "row": row,
                "session_id": id(window.image_session) if image_mode else None,
                "preview": True, "preview_status": table.item(row, 4).text()}
        items.append(item)
        by_source[source] = item
    return items
