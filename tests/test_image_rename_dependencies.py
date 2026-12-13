"""Save interdependent renames without losing the ownership of pending edits."""

import pytest

from aps_midi_prep_tool_app import floppy_image as image
from test_image_edit_integrity import _make_image
from test_save_as_overwrite import _song, _title, window


@pytest.mark.parametrize("parent", ["", "SONGS/"])
@pytest.mark.parametrize("target", ["D.MID", "A.MID"])
def test_rename_chain_or_swap_preserves_records_and_edits(tmp_path, parent, target):
    a, b, reserved = (parent + name for name in ("A.MID", "B.MID", "APSR0000.TMP"))
    files = {a: _song("First", 61), b: _song("Second", 63), reserved: b"untouched"}
    source = _make_image(tmp_path, files)
    replacement = tmp_path / "new.mid"
    replacement.write_bytes(_song("Replacement", 70))
    session = image.FloppyImageSession.load(source)
    try:
        session.commit_to_source(renames={b: parent + target, a: b}, replacements={a: str(replacement)})
        assert image._fat12_edit_payloads(source) == {
            parent + target: files[b], b: replacement.read_bytes(), reserved: files[reserved],
        }
    finally:
        session.cleanup()


def test_save_rejects_shared_original_and_addition_identity(tmp_path):
    source = _make_image(tmp_path, {"A.MID": _song("First", 61)})
    untouched = source.read_bytes()
    addition = tmp_path / "added.mid"
    addition.write_bytes(_song("Second", 62))
    session = image.FloppyImageSession.load(source)
    try:
        with pytest.raises(image.FloppyImageError, match="conflicts with a pending rename"):
            session.commit_to_source(renames={"A.MID": "D.MID"}, additions={"A.MID": str(addition)},
                                     title_edits={"A.MID": "Edited"})
        assert source.read_bytes() == untouched
    finally:
        session.cleanup()


@pytest.mark.parametrize("edit", ["title", "replace"])
def test_staged_addition_cannot_claim_original_edit_key(tmp_path, window, edit):
    source = _make_image(tmp_path, {"A.MID": _song("First", 61)})
    session = image.FloppyImageSession.load(source)
    window._activate_disk_session(session, session.list_entries(), prepare_destination=False)
    window.disengage_preparation_profile()
    replacement = tmp_path / "replacement.mid"
    replacement.write_bytes(_song("Edited", 70))
    if edit == "replace":
        window.pendingImageReplacements["A.MID"] = str(replacement)
    else:
        window.pendingImageTitleEdits["A.MID"] = "Edited"
    added = tmp_path / "X.MID"
    added.write_bytes(_song("Second", 62))
    window.queue_image_additions([str(added)])
    assert window._stage_image_filename_change(window._find_image_row_for_active_path("A.MID"), "D.MID")
    row = window._find_image_row_for_active_path("X.MID")
    assert not window._stage_image_filename_change(row, "a.MID")
    assert len(window._test_errors) == 1 and "already exists" in window._test_errors[0][0][2]
    assert window.table.item(row, 1).text() == "X.MID"

    # Dropping another recording under the old source name also needs a distinct key.
    second = tmp_path / "A.MID"
    second.write_bytes(_song("Third", 63))
    window.queue_image_additions([str(second)])
    renames, deletes, additions, replacements, titles, _ = window._collect_image_operations()
    assert len(additions) == 2 and "A.MID" not in additions
    session.commit_to_source(renames=renames, deletes=deletes, additions=additions,
                             replacements=replacements, title_edits=titles)
    payloads = image._fat12_edit_payloads(source)
    assert payloads["X.MID"] == added.read_bytes()
    assert second.read_bytes() in payloads.values()
    assert _title(payloads["D.MID"]).strip() == "Edited"
    if edit == "replace":
        assert payloads["D.MID"] == replacement.read_bytes()
