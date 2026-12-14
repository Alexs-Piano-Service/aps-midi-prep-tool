"""Offer recovery before users open files after an interrupted rename or save."""

from PySide6.QtCore import Qt

from .localized_dialogs import QMessageBox
from .dos83_renamer import find_pending_midi_renames, recover_midi_dos83_transaction
from .helpers.batch_recovery import batch_recovery_details, find_pending_file_batches, recover_file_batch


def _show_recovery_error(parent, title, summary, error):
    dialog = QMessageBox(parent)
    dialog.setIcon(QMessageBox.Warning)
    dialog.setTextFormat(Qt.PlainText)
    dialog.setWindowTitle(title)
    dialog.setText(summary)
    dialog.setDetailedText(str(error))
    dialog.setStandardButtons(QMessageBox.Ok)
    dialog.exec()


def show_batch_recovery_dialogs(parent):
    translate = getattr(parent, "_lt", lambda value: value)
    title = "Recover interrupted save"
    try:
        pending = find_pending_file_batches()
    except Exception as exc:
        _show_recovery_error(parent, title, "Interrupted saves could not be checked.", exc)
        return
    for directory in pending:
        try:
            locations, outputs = batch_recovery_details(directory)
            dialog = QMessageBox(parent)
            dialog.setIcon(QMessageBox.Warning)
            dialog.setTextFormat(Qt.PlainText)
            dialog.setWindowTitle(title)
            dialog.setText("A save was interrupted. Restore the original files and set aside new outputs?")
            dialog.setInformativeText("Recovery copies will be kept until recovery completes. Choosing Later leaves all files in their current locations.")
            dialog.setDetailedText("\n".join(locations + [""] + outputs))
            restore = dialog.addButton(translate("Restore originals"), QMessageBox.AcceptRole)
            later = dialog.addButton(translate("Later"), QMessageBox.RejectRole)
            dialog.setDefaultButton(later)
            dialog.exec()
            if dialog.clickedButton() is not restore:
                continue
            retained = recover_file_batch(directory)
        except Exception as exc:
            _show_recovery_error(
                parent, title, "Recovery could not be completed. Review the details before trying again.",
                f"{directory}\n\n{exc}",
            )
            continue
        result = QMessageBox(parent)
        result.setIcon(QMessageBox.Information)
        result.setTextFormat(Qt.PlainText)
        result.setWindowTitle(title)
        result.setText("The original files were restored. See Details for the recovery copies.")
        result.setDetailedText("\n".join(locations + retained))
        result.setStandardButtons(QMessageBox.Ok)
        result.exec()


def show_rename_recovery_dialogs(parent):
    translate = getattr(parent, "_lt", lambda value: value)
    try:
        pending = find_pending_midi_renames()
    except Exception as exc:
        _show_recovery_error(
            parent, "Rename recovery unavailable",
            "Interrupted renames could not be checked. Review the details before trying again.", exc,
        )
        return
    for directory in pending:
        dialog = QMessageBox(parent)
        dialog.setIcon(QMessageBox.Warning)
        dialog.setTextFormat(Qt.PlainText)
        dialog.setWindowTitle(translate("Recover interrupted rename"))
        dialog.setText(translate("A filename rename was interrupted. Restore the original filenames or finish the planned rename?"))
        dialog.setInformativeText(translate("Recovery copies will be kept until recovery completes. Choosing Later leaves all files in their current locations."))
        dialog.setDetailedText(directory)
        restore = dialog.addButton(translate("Restore originals"), QMessageBox.AcceptRole)
        resume = dialog.addButton(translate("Resume rename"), QMessageBox.ActionRole)
        dialog.addButton(translate("Later"), QMessageBox.RejectRole)
        dialog.setDefaultButton(restore)
        dialog.exec()
        clicked = dialog.clickedButton()
        if clicked is not restore and clicked is not resume:
            continue
        try:
            recover_midi_dos83_transaction(directory, "restore" if clicked is restore else "resume")
        except Exception as exc:
            _show_recovery_error(
                parent, "Rename recovery incomplete",
                "Recovery could not be completed. Review the details before trying again.", exc,
            )
        else:
            QMessageBox.information(parent, translate("Rename recovery complete"), translate("The files are ready to open. Recovery copies have been removed."))
