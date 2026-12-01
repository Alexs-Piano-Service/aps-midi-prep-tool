"""Ordinary Save must retain new conversion destinations owned by another writer."""

import copy
from pathlib import Path

import pytest
from PySide6.QtCore import QTimer

from aps_midi_prep_tool_app.eseq_converter import convert_midi_bytes_to_eseq_bytes
from aps_midi_prep_tool_app.midi_metadata import read_eseq_title_from_file
from test_save_as_overwrite import _item, _load, _midi, _song, _stage_title, _title, window


@pytest.mark.parametrize("backups", (False, True))
@pytest.mark.parametrize("kind,edit_title", (("midi", False), ("midi", True), ("eseq", True)))
def test_save_keeps_competing_conversion_output_and_pending_song(
    window, tmp_path, monkeypatch, backups, kind, edit_title,
):
    first, second = _load(window, tmp_path)
    originals = {path: path.read_bytes() for path in (first, second)}
    window.backup_checkbox.setChecked(backups)
    if kind == "midi":
        for source in (first, second):
            window._stage_inspected_midi_action(_item(window, source), "type0")
    else:
        window._convert_all_regular_rows("midi", "eseq", confirm=False)
    assert set(window.pendingRegularConversions) == {str(first), str(second)}
    destinations = []
    for source in (first, second):
        destination = source.with_name(source.stem + ("_NEW.MID" if kind == "midi" else "_NEW.FIL"))
        destinations.append(destination)
        window._stage_regular_row_pending_rename(_item(window, source)["row"], str(source), destination.name)
        if edit_title:
            _stage_title(window, source, monkeypatch, title=f"Edited song {source.stem}")
    pending_conversion = copy.deepcopy(window.pendingRegularConversions[str(second)])
    pending_rename = copy.deepcopy(window.pendingRegularRenames[str(second)])
    pending_title = window.pendingEdits.get(str(second))
    staged = Path(pending_conversion["temp_path"])
    staged_bytes = staged.read_bytes()
    competing = _song("Another recording", 81)
    if kind == "eseq":
        competing = convert_midi_bytes_to_eseq_bytes(competing)
    events = []
    timer = QTimer(window)
    timer.setInterval(0)

    def competing_writer():
        # Delivered by Save's ordinary event processing after its first output.
        if destinations[0].exists():
            timer.stop()
            destinations[1].write_bytes(competing)
            events.append("created")

    timer.timeout.connect(competing_writer)
    timer.start()
    try:
        window.save_pending_changes()
    finally:
        timer.stop()

    assert events == ["created"]
    assert destinations[1].read_bytes() == competing
    assert len(window._test_errors) == 1 and "Save Failed" in repr(window._test_errors)
    assert "All changes have been saved" not in window.status_label.text()
    assert window.pendingRegularConversions == {str(second): pending_conversion}
    assert window.pendingRegularRenames == {str(second): pending_rename}
    assert window.pendingEdits == ({str(second): pending_title} if edit_title else {})
    assert staged.read_bytes() == staged_bytes
    assert {path: path.read_bytes() for path in originals} == originals
    assert [window.table.item(row, 1).text() for row in window._regular_file_rows()] == [
        str(destinations[0]), str(second),
    ]
    if kind == "midi":
        assert _midi(destinations[0].read_bytes()).type == 0
        assert _title(destinations[0].read_bytes()) == ("Edited song A" if edit_title else "Song A")
    else:
        assert read_eseq_title_from_file(destinations[0]) == "Edited song A"
    if backups:
        assert (second.parent / "backup" / second.name).read_bytes() == originals[second]
    else:
        assert not (second.parent / "backup").exists()
    assert not list(first.parent.glob(".aps_*"))

    # The user can choose another filename and finish the retained conversion.
    retry = second.with_name("RETRY.MID" if kind == "midi" else "RETRY.FIL")
    window._stage_regular_row_pending_rename(_item(window, second)["row"], str(second), retry.name)
    window._test_errors.clear()
    window.save_pending_changes()
    assert not window._test_errors
    assert retry.is_file() and destinations[1].read_bytes() == competing
    assert not window.pendingRegularConversions and not window.pendingRegularRenames and not window.pendingEdits

