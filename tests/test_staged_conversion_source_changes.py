"""Save must not publish a cached performance over an externally revised song."""

import copy
from pathlib import Path

import pytest

from aps_midi_prep_tool_app import main_window
from test_save_as_overwrite import window, _load, _item, _song, _stage_title, _performance, _midi


@pytest.mark.parametrize("backup", [False, True])
@pytest.mark.parametrize("revision", ["edit", "replace", "missing"])
def test_save_preserves_external_revision_and_pending_conversion(window, tmp_path, backup, revision):
    source, _ = _load(window, tmp_path)
    window.backup_checkbox.setChecked(backup)
    window._stage_inspected_midi_action(_item(window, source), "type0")
    pending = copy.deepcopy(window.pendingRegularConversions)
    staged = Path(pending[str(source)]["temp_path"])
    staged_bytes = staged.read_bytes()
    revised = _song("Revised performance", 79)
    if revision == "replace":
        replacement = source.with_suffix(".new")
        replacement.write_bytes(revised)
        replacement.replace(source)
    elif revision == "edit":
        source.write_bytes(revised)
    else:
        source.unlink()

    window.save_pending_changes()

    assert source.read_bytes() == revised if revision != "missing" else not source.exists()
    assert window.pendingRegularConversions == pending
    assert staged.read_bytes() == staged_bytes
    assert not (source.parent / "backup").exists()
    assert window._test_errors and "source" in str(window._test_errors).lower()
    assert "All changes have been saved" not in window.status_label.text()


def test_followup_conversion_and_undo_keep_original_source_expectation(window, tmp_path, monkeypatch):
    source, _ = _load(window, tmp_path)
    window._stage_inspected_midi_action(_item(window, source), "type0")
    expected = window.pendingRegularConversions[str(source)]["source_sha256"]
    revised = _song("New performance", 79)
    source.write_bytes(revised)
    monkeypatch.setattr(window, "_choose_piano_overlap_for_conversion", lambda *_args: "smart")
    window._stage_inspected_midi_action(_item(window, source), "piano")
    assert window.pendingRegularConversions[str(source)]["source_sha256"] == expected
    window.undo_last_staged_batch()
    assert window.pendingRegularConversions[str(source)]["source_sha256"] == expected
    window.save_pending_changes()
    assert source.read_bytes() == revised
    assert window.pendingRegularConversions and window._test_errors


def test_change_during_conversion_is_detected_at_save(window, tmp_path, monkeypatch):
    source, _ = _load(window, tmp_path)
    revised = _song("New performance", 79)
    convert = main_window.convert_midi_file_to_type0_path

    def convert_then_revise(*args, **kwargs):
        result = convert(*args, **kwargs)
        source.write_bytes(revised)
        return result

    monkeypatch.setattr(main_window, "convert_midi_file_to_type0_path", convert_then_revise)
    window._stage_inspected_midi_action(_item(window, source), "type0")
    window.save_pending_changes()
    assert source.read_bytes() == revised
    assert window.pendingRegularConversions and window._test_errors


def test_save_rechecks_source_after_backup(window, tmp_path, monkeypatch):
    source, _ = _load(window, tmp_path)
    window._stage_inspected_midi_action(_item(window, source), "type0")
    revised = _song("New performance", 79)

    def revise_during_save(_path):
        source.write_bytes(revised)

    monkeypatch.setattr(window, "_create_backup_if_enabled", revise_during_save)
    window.save_pending_changes()
    assert source.read_bytes() == revised
    assert window.pendingRegularConversions and window._test_errors


def test_save_rechecks_source_after_final_output_is_staged(window, tmp_path, monkeypatch):
    source, _ = _load(window, tmp_path)
    window._stage_inspected_midi_action(_item(window, source), "type0")
    revised = _song("New performance", 79)
    publish = main_window.atomic_write_bytes

    def revise_before_publication(path, payload, **kwargs):
        if Path(path) == source:
            check = kwargs["before_replace"]

            def revise_then_check(destination):
                source.write_bytes(revised)
                check(destination)

            kwargs["before_replace"] = revise_then_check
        return publish(path, payload, **kwargs)

    monkeypatch.setattr(main_window, "atomic_write_bytes", revise_before_publication)
    window.save_pending_changes()
    assert source.read_bytes() == revised
    assert window.pendingRegularConversions and window._test_errors
    assert not list(source.parent.glob(".aps_*"))


def test_conflict_preflight_keeps_other_song_and_existing_backup(window, tmp_path):
    first, second = _load(window, tmp_path)
    first_original = first.read_bytes()
    for source in (first, second):
        window._stage_inspected_midi_action(_item(window, source), "type0")
    backup = first.parent / "backup"
    backup.mkdir()
    saved_backup = backup / second.name
    saved_backup.write_bytes(b"Existing backup")
    revised = _song("New performance", 79)
    second.write_bytes(revised)
    window.save_pending_changes()
    assert first.read_bytes() == first_original and second.read_bytes() == revised
    assert saved_backup.read_bytes() == b"Existing backup"
    assert len(window.pendingRegularConversions) == 2


def test_missing_source_expectation_refuses_to_overwrite(window, tmp_path):
    source, _ = _load(window, tmp_path)
    original = source.read_bytes()
    window._stage_inspected_midi_action(_item(window, source), "type0")
    del window.pendingRegularConversions[str(source)]["source_sha256"]
    window.save_pending_changes()
    assert source.read_bytes() == original
    assert window.pendingRegularConversions and window._test_errors


def test_recovery_export_keeps_staged_performance_and_revised_source(window, tmp_path):
    source, _ = _load(window, tmp_path)
    original = source.read_bytes()
    window._stage_inspected_midi_action(_item(window, source), "type0")
    revised = _song("New performance", 79)
    source.write_bytes(revised)
    output = tmp_path / "Recovered.mid"
    assert window._write_listed_file_to_path(str(source), None, str(output)) is None
    assert _performance(output.read_bytes()) == _performance(original)
    assert source.read_bytes() == revised


@pytest.mark.parametrize("backup", [False, True])
def test_unchanged_conversion_still_saves(window, tmp_path, backup):
    source, _ = _load(window, tmp_path)
    original = source.read_bytes()
    window.backup_checkbox.setChecked(backup)
    window._stage_inspected_midi_action(_item(window, source), "type0")
    window.save_pending_changes()
    assert not window._test_errors and not window.pendingRegularConversions
    assert _midi(source.read_bytes()).type == 0
    assert _performance(source.read_bytes()) == _performance(original)
    if backup:
        assert (source.parent / "backup" / source.name).read_bytes() == original


def test_title_only_save_preserves_revised_performance(window, tmp_path, monkeypatch):
    source, _ = _load(window, tmp_path)
    _stage_title(window, source, monkeypatch)
    revised = _song("New performance", 79)
    source.write_bytes(revised)
    window.save_pending_changes()
    assert not window._test_errors
    assert _performance(source.read_bytes()) == _performance(revised)
