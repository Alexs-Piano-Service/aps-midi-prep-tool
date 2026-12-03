"""Mark IV outputs preserve competing files and report retained partial copies."""

import builtins
import errno
import json
from pathlib import Path
import threading

import pytest

from aps_midi_prep_tool_app.eseq_converter import convert_midi_bytes_to_eseq_bytes
from aps_midi_prep_tool_app.helpers import atomic_file
from aps_midi_prep_tool_app.markiv_backup import backup
from aps_midi_prep_tool_app.markiv_backup.library import scan_library
from test_markiv_usb_export import _midi


OPERATIONS = ('archive', 'solo', 'eseq', 'PSONG.MNG', 'PDISK.MNG')


def _matches(path, operation):
    path = Path(path)
    return path.name == operation if operation.endswith('.MNG') else path.suffix.lower() == '.mid'


def _run(tmp_path, operation, cancel=None):
    source = tmp_path / 'source' / 'songs/user/1'
    source.mkdir(parents=True)
    payload = _midi()
    if operation == 'eseq':
        payload = convert_midi_bytes_to_eseq_bytes(payload)
    original = source / ('Song.FIL' if operation == 'eseq' else 'Song.mid')
    original.write_bytes(payload)
    atomic_file.os.utime(original, ns=(1600000000123456700, 1600000000123456700))
    result = backup.run_backup(
        scan_library(tmp_path / 'source'), tmp_path / 'output', cancel=cancel,
        archival_mode=operation == 'archive', generate_yamaha_catalogs=operation.endswith('.MNG'),
    )
    assert original.read_bytes() == payload
    return result


def _force_copy(monkeypatch, operation):
    link = atomic_file.os.link

    def no_links(source, destination):
        if _matches(destination, operation):
            raise OSError(errno.EOPNOTSUPP, 'Test filesystem has no hard links')
        return link(source, destination)

    monkeypatch.setattr(atomic_file.os, 'link', no_links)


@pytest.mark.parametrize('operation', OPERATIONS)
def test_markiv_publication_works_on_filesystems_without_hard_links(tmp_path, monkeypatch, operation):
    _force_copy(monkeypatch, operation)
    result = _run(tmp_path, operation)
    assert result.status == 'complete', result.errors
    assert backup.verify_backup(result.folder) == []
    assert not list(result.folder.rglob('*.partial'))
    if operation == 'archive':
        copied, = result.folder.rglob('*.mid')
        assert copied.stat().st_mtime_ns == (tmp_path / 'source/songs/user/1/Song.mid').stat().st_mtime_ns


@pytest.mark.parametrize('operation', OPERATIONS)
@pytest.mark.parametrize('mutation', ('edit', 'replace'))
@pytest.mark.parametrize('fail_publication', (False, True))
def test_competing_file_after_exclusive_creation_is_neither_overwritten_nor_deleted(
        tmp_path, monkeypatch, operation, mutation, fail_publication):
    _force_copy(monkeypatch, operation)
    competing = {}

    class CompetingWriter:
        def __init__(self, handle, path):
            self.handle, self.path = handle, Path(path)

        def __getattr__(self, name):
            return getattr(self.handle, name)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            result = self.handle.__exit__(*args)
            # Race after APS has exclusively created and closed its file,
            # before readback. Replacing a closed handle also works on Windows.
            before = self.path.stat()
            payload = b'\x7f' * before.st_size
            if mutation == 'replace':
                replacement = self.path.with_name('.competing-output')
                replacement.write_bytes(payload)
                replacement.replace(self.path)
            else:
                self.path.write_bytes(payload)
                atomic_file.os.utime(self.path, ns=(before.st_atime_ns, before.st_mtime_ns))
            competing[self.path] = payload
            if fail_publication:
                raise OSError('Synthetic publication failure after exclusive creation')
            return result

    def open_file(path, mode='r', *args, **kwargs):
        handle = builtins.open(path, mode, *args, **kwargs)
        if mode == 'xb' and _matches(path, operation):
            return CompetingWriter(handle, path)
        return handle

    monkeypatch.setattr(atomic_file, 'open', open_file, raising=False)
    result = _run(tmp_path, operation)

    assert result.status == 'incomplete'
    assert len(competing) == 1
    destination, payload = next(iter(competing.items()))
    assert destination.read_bytes() == payload
    assert any(str(destination) in error for error in result.errors)
    manifest = json.loads((result.folder / 'manifest.json').read_text())
    rows = manifest['files'] + manifest['derivatives']
    row, = [row for row in rows if result.folder / row['destination'] == destination]
    assert row['status'] == 'failed'
    assert str(destination) in row['error']
    assert not list(result.folder.rglob('*.partial'))


@pytest.mark.parametrize('operation', ('archive', 'solo', 'eseq'))
@pytest.mark.parametrize('cancelled', (False, True))
def test_failed_copy_reports_quarantined_bytes_in_the_manifest(
        tmp_path, monkeypatch, operation, cancelled):
    _force_copy(monkeypatch, operation)
    cancel = threading.Event()
    copied_prefixes = []

    class InterruptedWriter:
        def __init__(self, handle):
            self.handle = handle

        def __getattr__(self, name):
            return getattr(self.handle, name)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def write(self, data):
            written = data if cancelled else data[:3]
            copied_prefixes.append(written)
            self.handle.write(written)
            self.handle.flush()
            if cancelled:
                cancel.set()
                return len(written)
            raise OSError(errno.ENOSPC, 'Synthetic full destination')

    def open_file(path, mode='r', *args, **kwargs):
        handle = builtins.open(path, mode, *args, **kwargs)
        return InterruptedWriter(handle) if mode == 'xb' and _matches(path, operation) else handle

    monkeypatch.setattr(atomic_file, 'open', open_file, raising=False)
    result = _run(tmp_path, operation, cancel)

    assert result.status == ('cancelled' if cancelled else 'incomplete')
    captured, = result.folder.rglob('.aps_rollback_*/captured')
    assert captured.read_bytes() == b''.join(copied_prefixes)
    recovery = json.loads((captured.parent / 'recovery.json').read_text())
    assert not Path(recovery['destination']).exists()
    assert any(str(captured) in error for error in result.errors)
    manifest = json.loads((result.folder / 'manifest.json').read_text())
    assert any(str(captured) in error for error in manifest['errors'])
    assert not list(result.folder.rglob('*.partial'))
