"""Plain text song lists for display, copying, saving and printing."""

from pathlib import PurePosixPath

from .midi_metadata import normalize_title_spacing


def _basename(path):
    return PurePosixPath(str(path).replace("\\", "/")).name


def render_image_song_list(results, *, include_filenames=False, translate=None):
    """Return image contents as readable plain text.

    ``translate`` follows the application's ``translate(text, **values)``
    convention. Title whitespace is cleaned only for this report; source
    metadata and filenames remain unchanged.
    Directory catalog filenames are implementation details and are omitted.
    """
    results = tuple(results)
    if not results:
        return ""

    def tr(text, **values):
        if translate is not None:
            return translate(text, **values)
        return text.format(**values) if values else text

    basename_counts = {}
    for result in results:
        key = _basename(result.source_path).casefold()
        basename_counts[key] = basename_counts.get(key, 0) + 1
    images = []
    for result in results:
        basename = _basename(result.source_path)
        source = result.source_path if basename_counts[basename.casefold()] > 1 else basename
        single_album = normalize_title_spacing(result.folders[0].album_title) if len(result.folders) == 1 else ""
        heading = single_album or basename
        image_label = tr("Image: {path}", path=source)
        lines = [str(heading), image_label]
        if not result.error:
            for folder_index, folder in enumerate(result.folders):
                folder_lines = []
                album_title = normalize_title_spacing(folder.album_title)
                catalog_number = normalize_title_spacing(folder.catalog_number)
                folder_heading = not single_album and bool(album_title or folder.path)
                if album_title and not single_album:
                    folder_lines.append(album_title)
                elif folder.path and not single_album:
                    folder_lines.append(tr("Folder: {path}", path=folder.path))
                if folder.path and (album_title or single_album):
                    folder_lines.append(tr("Folder: {path}", path=folder.path))
                if catalog_number:
                    folder_lines.append(f"{tr('Catalog Number')}: {catalog_number}")
                if folder.songs:
                    if folder_lines:
                        folder_lines.append("")
                    for index, song in enumerate(folder.songs, 1):
                        title = normalize_title_spacing(song.title) or tr("Untitled")
                        folder_lines.append(f"{index}. {title}")
                        if include_filenames:
                            folder_lines.append(f"   {song.path}")
                if folder.other_files:
                    if folder_lines:
                        folder_lines.append("")
                    folder_lines.append(tr("Other files:"))
                    folder_lines.extend(f"• {path}" for path in folder.other_files)
                if folder_lines:
                    image_metadata = folder_index == 0 and not folder_heading and bool(folder.path or catalog_number)
                    if not image_metadata:
                        lines.append("")
                    lines.extend(folder_lines)
            if not result.songs:
                lines.extend(("", tr("No songs found.")))
        if result.error:
            lines.extend(("", f"{tr('Error')}: {tr(result.error)}"))
        if result.warnings:
            warning_title = tr("Warnings")
            warning_text = [tr(warning) for warning in result.warnings]
            lines.extend(("", f"{warning_title}:", *(f"• {warning}" for warning in warning_text)))
        images.append("\n".join(lines))
    return "\n\n".join(images)
