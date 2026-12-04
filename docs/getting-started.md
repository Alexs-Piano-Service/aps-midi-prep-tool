# Getting started

[All user guides](README.md) · [Project overview](../README.md)

Open songs or a disk image, make your edits, then save. Start by exporting to a
new folder so you can compare your results with the originals.

## Download and open the app

Choose a package for your operating system from the
[latest release](https://github.com/Alexs-Piano-Service/aps-midi-prep-tool/releases/latest).
Download an app package; GitHub's **Source code** archives are for developers.
You don't need to install Python to use a packaged release.

| Package, when offered | How to open it |
| --- | --- |
| Windows standalone `APSMIDIPrepTool.exe` | Save the EXE in a folder on your computer or USB drive, then open it. |
| Windows installer (`Setup.exe`) | Run the installer, then open the installed app. |
| Windows portable ZIP | Extract the whole ZIP to a folder before opening the EXE inside. Keep its accompanying files together. |
| Linux AppImage | Save the AppImage, allow it to run as a program in your file manager's permissions, then open it. |

Menu names in these guides use English. Change the app's language under
**Settings → Language**. To see the introduction again, choose
**Help → Show Welcome Screen**.

## Choose your piano first

Start with **Preparing for...** above the song list. Choose your piano and
**Delivery** method, then **Apply**. The app uses those settings to prepare
songs you open afterward.

Choose **I'm not sure** if you don't know your controller. You can change the
destination after loading songs and check its settings under **Details**.
See [Preparing for your piano](preparation-profiles.md) for help choosing.

## Open your songs

MIDI and Yamaha E-SEQ are song formats. IMG and HFE are disk-image formats,
which hold a disk's songs and catalog together.

| What you have | What to choose |
| --- | --- |
| A physical floppy | Click the **Read Floppy** button at the top of the main window, select your drive, and choose **Read**. |
| A floppy image such as IMG or HFE | Click **Open Image**, choose the image with **Browse...**, then choose **Open**. |
| A folder of MIDI or Yamaha E-SEQ songs | Click **Open MIDI Folder** and select the folder. Despite its name, it also reads supported E-SEQ songs. |
| Individual songs | Drag the files into the main window. |
| A ZIP containing songs | Drag the ZIP into the main window; APS extracts supported files, including songs in subfolders. |

**Read Floppy** and **Open Image** apply your **Preparing for** choice. Their
options let you adjust descriptive filenames and title spacing where the chosen
piano allows it. Drive and recovery controls appear only in **Read Floppy**.

Open one disk image at a time, separately from loose song files. A ZIP containing
multiple images, or an image alongside songs, is rejected without importing
anything. Extract it first, then open one image or select the songs separately.

Songs opened from a ZIP are temporary: save them to a permanent folder before
clearing the list or closing the app. The ZIP stays unchanged. The app removes
temporary files when the song list, undo history, and image session no longer
need them. All retained ZIP contents share a 1 GiB / 10,000-file limit.

If a floppy drive is missing, connect it, insert a disk, and choose **Refresh**.
If the selected drive disappears, explicitly select a drive again before
continuing. See [floppy and image recovery](disk-recovery.md) for damaged media.

## Review your songs

Check the prepared song list. Click a **Title** or double-click a **Filename** to
edit it. **Edit → Review Changes...** shows changes to titles, filenames, formats,
and playback order, along with conversion details.

For manual preparation, the destination row's **Custom** button turns
off automatic preparation while keeping your preferences and staged changes.
Use the **Edit** menu for individual title, filename, and conversion tools.

**Edit → Undo** (**Ctrl+Z**) reverses the latest staged action. **Edit → Undo All**
discards staged changes since the current files were loaded or last saved.
These commands do not reverse changes already written to disk.

## Choose how to save

Use **Save As** to export copies to a new folder or **Save As Image** to create
an IMG/HFE image. Both let you keep the originals separate.

| Command | Result |
| --- | --- |
| **Save** | Applies pending edits to the current source where supported. Songs imported from a ZIP prompt for a destination folder. |
| **Save As** | Exports songs to a folder. Choose a new folder to keep the source files separate. |
| **File → Save As ZIP...** | Exports copies to a ZIP archive. |
| **Save As Image** | Creates an IMG/HFE disk image with the prepared songs. |
| **Disk → Save Files to Floppy...** | Saves listed files to a formatted physical floppy. |
| **Disk → Write Current Image to Floppy...** | Writes the loaded image or floppy session to a physical disk. |

If a **Save As** folder already contains output files, the app asks before
replacing them, including when you choose the source folder. Check that prompt
before confirming. **View → Show Save Destination** displays the current save
location above the list.

For an E-SEQ image, ordinary **Save** preserves unrelated files. **Save As** and
**Save As Image** produce a clean delivery set and regenerate its song catalog;
they are not complete archival copies of every file in the source image.

Main-list edits and conversions wait until you save. Standalone disk repair,
formatting, and writing act through their own dialogs; review the destination
there before starting. Boot-sector repair changes the selected image in place.
Backups are optional for all formats, including HFE, and are created only when
**Create a backup before repairing** is checked.

After saving, try the result on your piano: a verified copy still needs a
playback check. If a folder save fails or you cancel it, keep the session open
and choose **Save** again to retry unfinished work. See
[Review, save, verify, and resume](preparation-reliability.md).

## Customize the interface

- **Settings → Language** offers English, Spanish, French, German, Italian,
  Brazilian Portuguese, Bulgarian, Dutch, Polish, Japanese, Korean, and
  Simplified Chinese.
- **Settings → Font Size → Large** increases text and spacing by 20%.
- **Settings → Keyboard Shortcuts...** shows and changes shortcuts; menu labels
  omit the shortcut combinations.
- **View → Show Preparation Controls** hides or shows the destination row.
  Hiding it leaves preparation active. **Settings → Preparing for...** remains
  available.
- **View → Show Save Destination** shows the save location; it is hidden by
  default. View menu checkmarks indicate which areas are visible.

These preferences are remembered across launches. For presets that travel with
a USB copy, see [Startup configuration](startup-configuration.md).

## Get help or update

Use **Help → Check for Updates...** to check for a newer release. Supported
standalone Windows EXEs and Linux AppImages can **Update and restart** from the
notice. See [Self-updates and recovery](self-updates.md) for details.

Use **Help → Report a Bug...** for problems or **Help → Send Feedback...** for
suggestions. Include the action, the exact error, and the version shown under
**Help → About APS MIDI Prep Tool**.

[All user guides](README.md) · [Protect your originals](../README.md#protect-your-originals)
