"""Presentation and sorting for directory files in the main song list."""

import os
from functools import wraps

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QTableWidgetItem

from .ui_utils import is_dark_theme


DIRECTORY_NAMES = {"PIANODIR.FIL", "PDISK.MNG", "PSONG.MNG", "MUSIC.DIR"}
DIRECTORY_ROW_ROLE = Qt.UserRole + 75


class FileTableItem(QTableWidgetItem):
    """Keep directory rows below songs in either native Qt sort direction."""

    def __lt__(self, other):
        directory = bool(self.data(DIRECTORY_ROW_ROLE))
        other_directory = bool(other.data(DIRECTORY_ROW_ROLE))
        if directory != other_directory:
            table = self.tableWidget() or other.tableWidget()
            order = (getattr(table, "_directory_sort_order", None)
                     if table is not None else None)
            if order is None and table is not None:
                order = table.horizontalHeader().sortIndicatorOrder()
            return directory if order == Qt.DescendingOrder else not directory
        # Use Qt's native comparison for platform-specific text ordering and
        # typed display values. Plain copies avoid PySide dispatching the
        # virtual operator back into this override through super().
        return QTableWidgetItem(self) < QTableWidgetItem(other)

    def clone(self):
        return FileTableItem(self)


def without_table_sorting(update):
    """Keep a row's index stable while replacing its labels and sort roles."""
    @wraps(update)
    def wrapped(window, *args, **kwargs):
        table = window.table
        sorting = table.isSortingEnabled()
        table.setSortingEnabled(False)
        try:
            return update(window, *args, **kwargs)
        finally:
            table.setSortingEnabled(sorting)
    return wrapped


def is_directory_row(table, row):
    item = table.item(row, 3)
    return item is not None and bool(item.data(DIRECTORY_ROW_ROLE))


def file_insertion_row(table, filename):
    """Append songs before the directory block without reordering other songs."""
    row = table.rowCount()
    if os.path.basename(filename).upper() not in DIRECTORY_NAMES:
        while row and is_directory_row(table, row - 1):
            row -= 1
    return row


def style_directory_row(table, row):
    filename = table.item(row, 3)
    if filename is None:
        return
    name = os.path.basename(filename.text()).upper()
    if name not in DIRECTORY_NAMES:
        return
    dark = is_dark_theme()
    if name == "PIANODIR.FIL":
        background, foreground = ("#214D2E", "#E9F8EE") if dark else ("#D9F2D9", "#1C1C1C")
    elif name == "MUSIC.DIR":
        background, foreground = ("#594B1C", "#FFF4CB") if dark else ("#FFF1B8", "#1C1C1C")
    else:
        background, foreground = ("#203F60", "#E5F1FF") if dark else ("#DCEBFA", "#1C1C1C")
    for column in range(table.columnCount()):
        item = table.item(row, column)
        # Preview rows must keep their hidden source-path cell empty.
        if item is not None:
            item.setData(DIRECTORY_ROW_ROLE, True)
            item.setBackground(QColor(background))
            item.setForeground(QColor(foreground))


def pin_directory_rows(table):
    """Restore the directory block after a refresh with sorting disabled."""
    rows = list(range(table.rowCount()))
    directories = [row for row in rows if is_directory_row(table, row)]
    if not directories:
        return
    directory_set = set(directories)
    order = [row for row in rows if row not in directory_set] + directories
    if rows == order:
        return
    selected = table.selectedItems()
    current = table.currentItem()
    sorting = table.isSortingEnabled()
    blocked = table.blockSignals(True)
    table.setSortingEnabled(False)
    try:
        heights = [table.rowHeight(row) for row in rows]
        items = [[table.takeItem(row, column) for column in range(table.columnCount())]
                 for row in rows]
        for target, source in enumerate(order):
            for column, item in enumerate(items[source]):
                if item is not None:
                    table.setItem(target, column, item)
            table.setRowHeight(target, heights[source])
        if current is not None:
            table.setCurrentItem(current)
        table.clearSelection()
        for item in selected:
            item.setSelected(True)
    finally:
        table.setSortingEnabled(sorting)
        table.blockSignals(blocked)
