"""Album directory failures belong in the usual Save As error dialog."""

import errno
from pathlib import Path

import pytest

from aps_midi_prep_tool_app import main_window
from test_save_as_overwrite import _choose_destination, _item, _load, _pending, _stage_title, window


@pytest.mark.parametrize("failure", ("existing_file", "permission"))
def test_album_directory_failure_reports_error_and_keeps_pending_edits(window, tmp_path, monkeypatch, failure):
    first, second = _load(window, tmp_path)
    originals = {path: path.read_bytes() for path in (first, second)}
    _stage_title(window, first, monkeypatch)
    window._stage_inspected_midi_action(_item(window, first), "type0")
    window.album_subfolder_checkbox.setChecked(True)
    window.imagePianodirTitleEdit.setText("Export album")
    output = tmp_path / "export"
    output.mkdir()
    album = Path(window._destination_with_album_subfolder(str(output)))
    assert album.parent == output
    if failure == "existing_file":
        album.write_bytes(b"An existing file with the album name")
    else:
        make_directory = main_window.os.makedirs

        def deny_album(path, *args, **kwargs):
            if Path(path) == album:
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            return make_directory(path, *args, **kwargs)

        monkeypatch.setattr(main_window.os, "makedirs", deny_album)
    pending = _pending(window)
    staged = Path(window.pendingRegularConversions[str(first)]["temp_path"])
    staged_bytes = staged.read_bytes()
    questions = _choose_destination(monkeypatch, output, yes=True)

    window.save_as_changes()

    assert not questions
    assert len(window._test_errors) == 1
    args, _kwargs = window._test_errors[0]
    assert args[:2] == ("Save As Failed", "Some pending changes could not be saved")
    assert len(args[2]) == 1
    # OSError already quotes its filename; repr() of the recorded call would
    # escape Windows backslashes a second time.
    assert repr(str(album)) in args[2][0]
    assert _pending(window) == pending and staged.read_bytes() == staged_bytes
    assert {path: path.read_bytes() for path in originals} == originals
    if failure == "existing_file":
        assert album.read_bytes() == b"An existing file with the album name"
    else:
        assert not album.exists()
    assert not (first.parent / "backup").exists()
