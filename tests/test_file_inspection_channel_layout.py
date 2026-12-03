"""Channel rearrangement keeps Qt layout items alive until their owner closes."""

import pytest
import shiboken6
from PySide6.QtWidgets import QWidgetItem

from test_file_inspection_actions import application, dialog_factory


@pytest.mark.parametrize("tracked_items", [False, True], ids=["native-items", "destructor-notifications"])
def test_channel_refresh_preserves_layout_items(dialog_factory, tracked_items):
    dialog = dialog_factory([])
    grid = dialog.channel_grid
    controls = {
        channel: (
            dialog.channel_checkboxes[channel], dialog.channel_program_combos[channel],
            dialog.channel_level_sliders[channel], dialog.channel_level_labels[channel],
        )
        for channel in range(1, 17)
    }
    retained = {}
    for widgets in controls.values():
        for widget in widgets:
            index = grid.indexOf(widget)
            item = grid.itemAt(index)
            if tracked_items:
                # A Python-created item has a destructor hook. This makes an
                # accidental C++ deletion observable even if the allocator
                # immediately reuses its address for the replacement item.
                position = grid.getItemPosition(index)
                grid.takeAt(index)
                shiboken6.delete(item)
                item = QWidgetItem(widget)
                grid.addItem(item, *position)
            retained[widget] = item

    count = grid.count()
    for channels in ((1, 5), tuple(range(1, 17)), (2, 8, 10, 14, 16), (16,), ()):
        dialog.current_channel_info = {channel: {} for channel in channels}
        dialog.all_notes = []
        # Refresh twice as loading/activating an inspection can do. Neither a
        # move nor an unchanged position may destroy an item's native object.
        for _ in range(2):
            dialog._update_channel_controls()
            assert grid.count() == count
            assert all(shiboken6.isValid(item) for item in retained.values())
            assert all(grid.itemAt(grid.indexOf(widget)) is item
                       for widget, item in retained.items())

        split = (len(channels) + 1) // 2 if len(channels) > 4 else len(channels)
        for index, channel in enumerate(channels):
            row = index % split + 1
            column = 5 if index >= split else 0
            for offset, widget in enumerate(controls[channel]):
                assert grid.getItemPosition(grid.indexOf(widget)) == (row, column + offset, 1, 1)
        for channel, widgets in controls.items():
            assert all(widget.isHidden() == (channel not in channels) for widget in widgets)
