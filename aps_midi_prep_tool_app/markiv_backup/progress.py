# Copyright 2026 Alex's Piano Service LLC.
# SPDX-License-Identifier: Apache-2.0
"""Structured progress context shared by Mark IV preparation phases."""

from pathlib import PurePosixPath


class ProgressContext:
    """Associate an item with its planned album, including archived sources.

    Destination prefixes identify albums independently of repeated display
    titles and of source paths rewritten when reading an earlier backup.
    """

    def __init__(self, plan):
        self.albums = sorted(
            ((PurePosixPath(album.destination).parts, album.name)
             for album in plan.albums if album.destination),
            key=lambda entry: len(entry[0]), reverse=True,
        )

    def _item(self, item):
        if item is None:
            return {'album_name': '', 'file_name': ''}
        parts = PurePosixPath(item.destination).parts
        album = next((name for prefix, name in self.albums
                      if len(parts) > len(prefix) and parts[:len(prefix)] == prefix), '')
        return {'album_name': album,
                'file_name': PurePosixPath(item.original_source or item.source).name}

    def song(self, item, phase, index, total, completed):
        result = self._item(item)
        title = item.metadata.get('title') if item is not None else ''
        result.update(phase=phase, song_index=index, song_total=total,
                      songs_completed=completed,
                      song_name=(title.strip() if isinstance(title, str) else '') or result['file_name'])
        return result

    def file(self, item, phase, index, total, completed):
        return {**self._item(item), 'phase': phase, 'file_index': index,
                'file_total': total, 'files_completed': completed}
