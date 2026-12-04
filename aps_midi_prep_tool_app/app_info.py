APP_NAME = "APS MIDI Prep Tool"
APP_VERSION = "0.9.2"


def display_version(version):
    """Add the release name to visible text, preserving numeric version IDs."""
    return f"{version} (Ankylosaurus)" if version.lstrip("vV").startswith("0.9.") else version


APP_DISPLAY_VERSION = display_version(APP_VERSION)
APP_TITLE_WITH_VERSION = f"{APP_NAME} v{APP_DISPLAY_VERSION}"
APP_WEBSITE = "https://www.alexanderpeppe.com/"
UPDATE_CHECK_URL = "https://www.alexanderpeppe.com/aps-midi-prep-tool-data/update.json"
BUG_REPORT_URL = "https://www.alexanderpeppe.com/aps-midi-prep-tool-data/bug-report.php"
# Public compatibility token for the legacy reporting protocol; not an
# installation credential. The receiving server must enforce its own controls.
BUG_REPORT_PUBLIC_TOKEN = "6ea29fb50dec1b43041c9131a8001575c5e80db4e148c82723d742270c2bbee1"
FEEDBACK_URL = "https://www.alexanderpeppe.com/aps-midi-prep-tool-data/feedback.php"
SOUNDFONT_CATALOG_URL = "https://www.alexanderpeppe.com/aps-midi-prep-tool-data/soundfonts.json"

SETTINGS_ORG = "AlexPianoServiceLLC"
SETTINGS_APP = "APSMidiPrepTool"
LEGACY_SETTINGS_APP = "APSMidiTitleEditor"

COPYRIGHT_YEAR = "2026"
COPYRIGHT_HOLDER = "Alex's Piano Service LLC"
APP_AUTHOR = "Alexander Peppe"
APP_COMPANY = "Alex's Piano Service LLC"
APP_COMPANY_ADDRESS = "432 Elm St., Biddeford, ME 04005"
APP_LICENSE = "Apache License 2.0"
APP_COPYRIGHT_NOTICE = f"Copyright {COPYRIGHT_YEAR} {COPYRIGHT_HOLDER}"

THIRD_PARTY_COMPATIBILITY_NAMES = (
    "Yamaha",
    "Disklavier",
    "PianoSoft",
    "Electone",
    "Clavinova",
    "PianoDisc",
    "Nalbantov",
    "Greaseweazle",
    "Akai",
    "MPC",
)
THIRD_PARTY_COMPATIBILITY_NAMES_TEXT = ", ".join(THIRD_PARTY_COMPATIBILITY_NAMES)
APP_THIRD_PARTY_NOTICE = (
    "APS MIDI Prep Tool is an independent compatibility and preservation utility. "
    f"It is not affiliated with, sponsored by, or endorsed by {THIRD_PARTY_COMPATIBILITY_NAMES_TEXT}, "
    "or any other third-party company or product mentioned in the app or documentation. "
    "Third-party names are used only to identify compatible formats, media, instruments, "
    "and workflows. Trademarks and product names belong to their respective owners."
)
APP_LAWFUL_USE_NOTICE = (
    "Use the tool only with disks, files, and recordings you own or are authorized to "
    "preserve, convert, repair, or modify. Do not use it to distribute copyrighted music, "
    "commercial player-piano libraries, proprietary software, or other material you do "
    "not have the right to share."
)
APP_COMPACT_LEGAL_NOTICE = (
    "Independent compatibility utility; not affiliated with or endorsed by third-party "
    "product makers. Use only with material you own or are authorized to work with."
)
