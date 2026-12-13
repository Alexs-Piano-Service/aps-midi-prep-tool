"""Provenance and catalog recovery during interruption and resume."""

import io
import json
from pathlib import Path

import mido
import pytest

from aps_midi_prep_tool_app import bulk_extraction_catalogs, floppy_image
from aps_midi_prep_tool_app.bulk_extraction import bulk_extract_images
from aps_midi_prep_tool_app.bulk_extraction_job import read_extraction_job
from aps_midi_prep_tool_app.eseq_converter import convert_midi_bytes_to_eseq_bytes
from aps_midi_prep_tool_app.floppy_image import FloppyImageSession, FloppyOperationCancelled
from aps_midi_prep_tool_app.midi_metadata import read_first_title_from_midi
from aps_midi_prep_tool_app.smart_pianosoft import parse_smart_pianosoft_song_catalog
from test_bulk_extraction import FakeImageSession
from test_bulk_yamaha_catalogs import _midi, _pianodir, _run


def _note(data):
    return next(message.note for message in mido.MidiFile(file=io.BytesIO(data)).tracks[0]
                if message.type == "note_on")


def _write_disk(tmp_path, image, files):
    floppy_image.create_blank_floppy_image(image, floppy_image.DISK_FORMAT_BY_KEY["ibm.720"])
    for name, payload in files.items():
        path = tmp_path / name
        path.write_bytes(payload)
        floppy_image._copy_host_file_into_image(image, str(path), name)


@pytest.mark.parametrize("restore_before_return", [False, True])
def test_different_disk_loaded_after_job_scan_cannot_supply_a_resumed_song(tmp_path, restore_before_return):
    source, output = tmp_path / "images", tmp_path / "output"
    source.mkdir()
    image = source / "disk.img"
    checkpoint = output / "job.json"
    original = _midi("Original")
    substitute = original.replace(b"\x90\x3c", b"\x90\x45").replace(b"\x80\x3c", b"\x80\x45")
    assert (_note(original), _note(substitute)) == (60, 69)
    _write_disk(tmp_path, image, {"TAKE.MID": original})
    disk = image.read_bytes()
    assert original in disk

    def substitute_session(path, **kwargs):
        image.write_bytes(disk.replace(original, substitute))
        session = FloppyImageSession.load(path, **kwargs)
        if restore_before_return:
            image.write_bytes(disk)
        return session

    first = bulk_extract_images(source, output, job_record_path=checkpoint, session_loader=substitute_session)
    assert any("Source image changed" in error for error in first.errors)
    assert not list(output.rglob("*.MID"))
    assert not read_extraction_job(checkpoint)["images"][image.name]["entries"]
    image.write_bytes(disk)
    resumed = bulk_extract_images(source, output, job_record_path=checkpoint, resume=True)
    assert not resumed.errors and not resumed.files_reused
    assert _note((Path(resumed.output_directories[0]) / "TAKE.MID").read_bytes()) == 60
    assert not checkpoint.exists()


def test_late_input_mismatch_retires_outputs_without_deleting_them(tmp_path):
    source, output = tmp_path / "images", tmp_path / "output"
    source.mkdir()
    image = source / "disk.img"
    image.write_bytes(b"first")
    checkpoint = output / "job.json"

    class ChangedSession(FakeImageSession):
        def extract_file(self, path):
            image.write_bytes(b"another disk")
            return super().extract_file(path)

    first = bulk_extract_images(
        source, output, job_record_path=checkpoint, generate_yamaha_catalogs=True,
        session_loader=lambda path, **kwargs: ChangedSession(path, {"TAKE.MID": _midi("Wrong")}),
    )
    assert any("Source image changed" in error for error in first.errors)
    record = read_extraction_job(checkpoint)["images"][image.name]
    assert not record["entries"] and not record.get("catalogs")
    image.write_bytes(b"first")
    resumed = bulk_extract_images(
        source, output, job_record_path=checkpoint, resume=True, generate_yamaha_catalogs=True,
        session_loader=lambda path, **kwargs: FakeImageSession(path, {"TAKE.MID": _midi("Right")}),
    )
    assert not resumed.errors and not resumed.files_reused
    assert (Path(first.output_directories[0]) / "TAKE.MID").read_bytes() == _midi("Wrong")
    assert (Path(resumed.output_directories[0]) / "TAKE.MID").read_bytes() == _midi("Right")
    assert not checkpoint.exists()


@pytest.mark.parametrize("long_names", [True, False])
@pytest.mark.parametrize("trim", [True, False])
def test_without_destination_catalogs_eseq_titles_and_order_follow_each_pianodir(tmp_path, long_names, trim):
    files = {}
    for album, order in (("FIRST", "BA"), ("SECOND", "AB")):
        for name in "AB":
            files[f"{album}/{name}.FIL"] = convert_midi_bytes_to_eseq_bytes(_midi(f"Header {name}"))
        files[f"{album}/PIANODIR.FIL"] = _pianodir([
            (f"{name}.FIL", f"{album} {name}") for name in order
        ])
    result = _run(tmp_path, files, generate_yamaha_catalogs=False, preserve_yamaha_catalogs=False,
                  convert_eseq=True, long_midi_filenames=long_names, trim_title_spaces=trim)
    assert not result.errors
    folder = Path(result.output_directories[0])
    assert not list(folder.rglob("*.MNG"))
    for album, order in (("FIRST", "BA"), ("SECOND", "AB")):
        for number, name in enumerate(order, 1):
            filename = f"{number:02d} - {album} {name}.mid" if long_names else f"{name}.mid"
            assert read_first_title_from_midi(folder / album / filename) == f"{album} {name}"


def _stop_after_disk(detail):
    if detail["stage"] == "finished":
        raise FloppyOperationCancelled("Pause at disk boundary")


@pytest.mark.parametrize("catalog_edit", [None, "earlier", "during_publication"])
def test_resume_after_song_edit_rebuilds_only_the_previous_job_catalog(tmp_path, monkeypatch, catalog_edit):
    files = {"TAKE.MID": _midi("Title")}
    checkpoint = tmp_path / "output/job.json"
    with pytest.raises(FloppyOperationCancelled):
        _run(tmp_path, files, job_record_path=checkpoint, progress_detail_callback=_stop_after_disk)
    root = tmp_path / "output/disk"
    original = root / "TAKE.MID"
    original.write_bytes(b"User edit")
    catalog = root / "PSONG.MNG"
    previous = catalog.read_bytes()
    other = b"Independent catalog revision"
    if catalog_edit == "earlier":
        catalog.write_bytes(other)
    with monkeypatch.context() as patch:
        if catalog_edit == "during_publication":
            write = bulk_extraction_catalogs.atomic_write_bytes

            def change_after_plan(destination, payload, **kwargs):
                if Path(destination) == catalog:
                    catalog.write_bytes(other)
                return write(destination, payload, **kwargs)

            patch.setattr(bulk_extraction_catalogs, "atomic_write_bytes", change_after_plan)
        result = _run(tmp_path, files, job_record_path=checkpoint, resume=True)
    assert original.read_bytes() == b"User edit"
    fresh, = [path for path in root.glob("*.MID") if path != original]
    assert fresh.read_bytes() == files["TAKE.MID"]
    if catalog_edit:
        assert result.errors and catalog.read_bytes() == other
        assert checkpoint.exists()
        catalog.write_bytes(previous)
        result = _run(tmp_path, files, job_record_path=checkpoint, resume=True)
        assert result.files_reused == 1
    assert not result.errors
    song, = parse_smart_pianosoft_song_catalog(catalog.read_bytes())
    assert song.filename == fresh.name and song.title == "Title"
    assert not checkpoint.exists()


def test_replaced_catalog_is_checkpointed_before_another_interruption(tmp_path):
    files = {"SONG.MID": _midi()}
    checkpoint = tmp_path / "output/job.json"
    options = dict(job_record_path=checkpoint, progress_detail_callback=_stop_after_disk)
    with pytest.raises(FloppyOperationCancelled):
        _run(tmp_path, files, **options)
    folder = tmp_path / "output/disk"
    prior = (folder / "PSONG.MNG").read_bytes()
    (folder / "SONG.MID").write_bytes(b"Keep this user edit")
    with pytest.raises(FloppyOperationCancelled):
        _run(tmp_path, files, **options, resume=True)
    assert (folder / "PSONG.MNG").read_bytes() != prior
    result = _run(tmp_path, files, job_record_path=checkpoint, resume=True)
    assert not result.errors and result.images_skipped == 1 and result.files_reused == 1
    assert (folder / "SONG.MID").read_bytes() == b"Keep this user edit"
    assert not checkpoint.exists()


def test_checkpoint_classifies_each_output_separately_and_rejects_malformed_flags(tmp_path):
    files = {"SONG.MID": convert_midi_bytes_to_eseq_bytes(_midi("Performance"))}
    checkpoint = tmp_path / "output/job.json"
    options = dict(convert_eseq=True, include_eseq_sources=True, job_record_path=checkpoint)
    with pytest.raises(FloppyOperationCancelled):
        _run(tmp_path, files, **options, progress_detail_callback=_stop_after_disk)
    saved = read_extraction_job(checkpoint)
    outputs = saved["images"]["disk.img"]["entries"]["SONG.MID"]["outputs"]
    assert {output["converted"]: output["is_midi"] for output in outputs} == {True: True, False: False}
    assert all(output["path"].upper().endswith(".MID") for output in outputs)
    before = checkpoint.read_bytes()
    outputs[0]["is_midi"] = "yes"
    checkpoint.write_text(json.dumps(saved))
    with pytest.raises(ValueError, match="malformed output record"):
        read_extraction_job(checkpoint)
    checkpoint.write_bytes(before)
    result = _run(tmp_path, files, **options, resume=True)
    assert not result.errors and result.images_skipped == 1 and result.files_reused == 2
    assert not checkpoint.exists()


@pytest.mark.parametrize("legacy", [False, True])
def test_mislabeled_non_midi_does_not_block_other_disks_on_resume(tmp_path, legacy):
    source, output = tmp_path / "images", tmp_path / "output"
    source.mkdir()
    for name in ("a.img", "b.img"):
        (source / name).write_bytes(b"disk")
    checkpoint = output / "job.json"
    files = {"a.img": {"TAKE.MID": b"Not an SMF"}, "b.img": {"OTHER.MID": _midi("Another")}}
    options = dict(job_record_path=checkpoint, generate_yamaha_catalogs=True,
                   session_loader=lambda path, **kwargs: FakeImageSession(path, files[Path(path).name]))
    with pytest.raises(FloppyOperationCancelled):
        bulk_extract_images(source, output, **options, progress_detail_callback=_stop_after_disk)
    saved = json.loads(checkpoint.read_bytes())
    take, = saved["images"]["a.img"]["entries"]["TAKE.MID"]["outputs"]
    if legacy:
        take.pop("is_midi", None)
        checkpoint.write_text(json.dumps(saved))
    else:
        assert take["is_midi"] is False
    assert read_extraction_job(checkpoint)["images"]["a.img"]["catalogs_complete"]
    result = bulk_extract_images(source, output, **options, resume=True)
    assert not result.errors and result.images_skipped == 1
    assert (output / "a/TAKE.MID").read_bytes() == b"Not an SMF"
    assert not list((output / "a").glob("*.MNG"))
    assert (output / "b/OTHER.MID").read_bytes() == files["b.img"]["OTHER.MID"]
    assert (output / "b/PSONG.MNG").exists()
    assert not checkpoint.exists()


@pytest.mark.parametrize("generate", [False, True])
def test_duplicate_optional_fat_catalog_does_not_hide_readable_songs(tmp_path, generate):
    source, output = tmp_path / "images", tmp_path / "output"
    source.mkdir()
    image = source / "disk.img"
    _write_disk(tmp_path, image, {"PSONG.MNG": b"first", "OTHER.MNG": b"second",
                                  "SONG.MID": _midi("Recovered")})
    data = image.read_bytes()
    assert b"OTHER   MNG" in data
    damaged = data.replace(b"OTHER   MNG", b"PSONG   MNG")
    image.write_bytes(damaged)
    result = bulk_extract_images(source, output, generate_yamaha_catalogs=generate)
    assert any("PSONG.MNG" in error for error in result.errors)
    assert (output / "disk/SONG.MID").read_bytes() == _midi("Recovered")
    assert image.read_bytes() == damaged


@pytest.mark.parametrize("catalog", ["PDISK.MNG", "PIANODIR.FIL", "PSONG.MNG"])
def test_catalog_cancellation_stops_immediately(tmp_path, catalog):
    source = tmp_path / "images"
    source.mkdir()
    (source / "disk.img").write_bytes(b"disk")

    class CancelledSession(FakeImageSession):
        def extract_file(self, path):
            if path == catalog:
                raise FloppyOperationCancelled("Stop reading catalogs")
            return super().extract_file(path)

    with pytest.raises(FloppyOperationCancelled, match="Stop reading catalogs"):
        bulk_extract_images(
            source, tmp_path / "output",
            session_loader=lambda path, **kwargs: CancelledSession(path, {
                catalog: b"", "SONG.MID": _midi(),
            }),
        )
    assert not list((tmp_path / "output").rglob("*.MID"))
