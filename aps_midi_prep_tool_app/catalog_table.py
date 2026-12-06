"""Table presentation of existing and planned Yamaha MIDI catalogs."""

import os
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont

from .directory_rows import FileTableItem, pin_directory_rows, style_directory_row, without_table_sorting
from .floppy_image import FloppyImageError
from .preparation_profiles import requires_yamaha_midi_catalogs
from .yamaha_catalog_delivery import (
    CATALOG_NAMES, image_catalog_payloads, regular_catalog_payloads,
)


CATALOG_PREVIEW_ROLE = Qt.UserRole + 74
_READ_ERRORS = (OSError, ValueError, FloppyImageError)


def is_catalog_preview_row(window, row):
    item = window.table.item(row, 3)
    data = getattr(item, "data", None)
    return bool(data is not None and data(CATALOG_PREVIEW_ROLE))


def is_yamaha_catalog_row(window, row):
    if is_catalog_preview_row(window, row):
        return True
    item = window.table.item(row, 1)
    return bool(item is not None and os.path.basename(item.text()).upper() in CATALOG_NAMES)


def catalog_rows_removable(window):
    return not requires_yamaha_midi_catalogs(window._preparation_profile())


def _path_key(path, image_mode):
    path = str(path).replace("\\", "/")
    if not image_mode:
        path = os.path.abspath(path)
    return os.path.normpath(path).replace("\\", "/").casefold()


def _item(window, row, column):
    item = window.table.item(row, column)
    if item is None:
        item = FileTableItem("")
        window.table.setItem(row, column, item)
    return item


@without_table_sorting
def style_yamaha_catalog_row(window, row, status="Present"):
    """Style a catalog without changing its source identity or staged state."""
    filename = _item(window, row, 3)
    filename.setFlags(Qt.ItemIsSelectable | Qt.ItemIsEnabled)
    maintained = window._lt("{filename} is maintained automatically.", filename=filename.text())
    remove = _item(window, row, 0)
    remove.setText("X" if catalog_rows_removable(window) else "")
    remove.setTextAlignment(Qt.AlignCenter)
    remove.setFlags(Qt.ItemIsSelectable | Qt.ItemIsEnabled)
    remove.setToolTip(window._lt("Remove this file from the list.")
                      if catalog_rows_removable(window) else maintained)
    title = _item(window, row, 4)
    title.setText(window._lt(status))
    font = QFont(getattr(window, "title_monospace_font", title.font()))
    font.setItalic(True)
    title.setFont(font)
    title.setFlags(Qt.ItemIsSelectable | Qt.ItemIsEnabled)
    # The visible status is never a song title. An empty raw value also keeps
    # preparation's three-way merge from treating a later status refresh as an
    # explicit title edit when the destination changes.
    title.setData(window.TITLE_RAW_ROLE, "")
    title.setData(window.TITLE_EDITED_ROLE, None)
    title.setToolTip(maintained)
    compatibility = _item(window, row, 5)
    compatibility.setText("")
    compatibility.setFlags(Qt.ItemIsSelectable | Qt.ItemIsEnabled)
    compatibility.setToolTip(window._lt("Not applicable."))
    kind = _item(window, row, 6)
    kind.setText("DIR")
    kind.setTextAlignment(Qt.AlignCenter)
    kind.setFlags(Qt.ItemIsSelectable | Qt.ItemIsEnabled)
    kind.setToolTip(window._lt("MNG catalog"))
    if is_catalog_preview_row(window, row):
        filename.setToolTip(maintained)
        for column in (2,):
            item = _item(window, row, column)
            item.setText("")
            item.setFlags(Qt.ItemIsSelectable | Qt.ItemIsEnabled)
            item.setToolTip(maintained)
    style_directory_row(window.table, row)


def _catalog_material(window, path, image_mode, image_sources):
    """Return source presence, current bytes, and whether writing is pending."""
    if image_mode:
        source = image_sources.get(_path_key(path, True))
        if source is None:
            return False, None, False
        present = source in window.imageEntriesByPath
        pending = source in window.pendingImageAdditions or source in window.pendingImageReplacements
        try:
            material = window._pending_or_extracted_image_path(source)
            payload = Path(material).read_bytes() if material else None
        except _READ_ERRORS:
            payload = None
        return present, payload, pending
    present = os.path.isfile(path)
    pending = path in getattr(window, "pendingYamahaCatalogPayloads", {})
    try:
        payload = Path(window._regular_source_material_path(path)).read_bytes() if present else None
    except _READ_ERRORS:
        payload = None
    return present, payload, pending


def refresh_yamaha_catalog_rows(window):
    """Show the writer's catalog plan using rows that cannot become sources.

    Preview rows deliberately have no hidden source-path item. Existing file
    iterators therefore continue to operate only on actual loaded sources.
    """
    table = window.table
    image_mode = window.is_image_mode()
    try:
        payloads = (image_catalog_payloads(
            window, for_folder_export=window._is_file_output_import(),
        ) if image_mode else regular_catalog_payloads(window, retain_unlisted=True))
    except _READ_ERRORS:
        # The save workflow reports invalid/unreadable source metadata. A
        # presentation refresh must not interrupt editing with that error.
        payloads = {}
    planned = {_path_key(path, image_mode): (path, payload) for path, payload in payloads.items()}

    image_sources = {}
    if image_mode:
        for path in set(window.imageEntriesByPath) | set(window.pendingImageAdditions):
            if path in window.pendingImageDeletes or os.path.basename(path).upper() not in CATALOG_NAMES:
                continue
            image_sources[_path_key(window._final_image_path(path), True)] = path

    sorting_enabled = table.isSortingEnabled()
    table.setSortingEnabled(False)
    try:
        actual = {}
        previews = {}
        duplicate_previews = []
        for row in range(table.rowCount()):
            if is_catalog_preview_row(window, row):
                path = table.item(row, 3).data(CATALOG_PREVIEW_ROLE)
                key = _path_key(path, image_mode)
                if key in previews:
                    duplicate_previews.append(row)
                else:
                    previews[key] = row
                continue
            source = table.item(row, 1)
            if source is None or os.path.basename(source.text()).upper() not in CATALOG_NAMES:
                continue
            path = window._final_image_path(source.text()) if image_mode else source.text()
            actual[_path_key(path, image_mode)] = (row, path)

        obsolete = duplicate_previews + [row for key, row in previews.items()
                                         if key not in planned or key in actual]
        for row in sorted(obsolete, reverse=True):
            table.removeRow(row)

        # Row positions may change when obsolete previews disappear. Retain
        # their items when the plan is unchanged so refreshes preserve selection.
        actual = {}
        previews = {}
        for row in range(table.rowCount()):
            if is_catalog_preview_row(window, row):
                path = table.item(row, 3).data(CATALOG_PREVIEW_ROLE)
                previews[_path_key(path, image_mode)] = row
                continue
            source = table.item(row, 1)
            if source is None or os.path.basename(source.text()).upper() not in CATALOG_NAMES:
                continue
            path = window._final_image_path(source.text()) if image_mode else source.text()
            actual[_path_key(path, image_mode)] = (row, path)

        for key, (row, path) in actual.items():
            present, source_payload, pending = _catalog_material(window, path, image_mode, image_sources)
            output = planned.get(key)
            status = "Present"
            if not present and (output is not None or pending):
                status = "Missing - will generate on save"
            elif pending or (output is not None and source_payload is not None and output[1] != source_payload):
                status = "Present - will refresh on save"
            style_yamaha_catalog_row(window, row, status)

        for key, (path, payload) in sorted(planned.items()):
            if key in actual:
                continue
            row = previews.get(key)
            if row is None:
                row = table.rowCount()
                table.insertRow(row)
                filename = FileTableItem(os.path.basename(path))
                filename.setData(CATALOG_PREVIEW_ROLE, path)
                table.setItem(row, 3, filename)
            present, source_payload, pending = _catalog_material(window, path, image_mode, image_sources)
            status = "Missing - will generate on save"
            if present:
                status = ("Present - will refresh on save"
                          if pending or (source_payload is not None and source_payload != payload) else "Present")
            style_yamaha_catalog_row(window, row, status)
        pin_directory_rows(table)
    finally:
        table.setSortingEnabled(sorting_enabled)
