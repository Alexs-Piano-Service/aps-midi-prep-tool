"""Structured read evidence carried by the existing three-argument callback."""


YAMAHA_PIANOSOFT_CATALOG_NAMES = frozenset({"pianodir.fil", "pdisk.mng", "psong.mng"})


class ReadProgressMessage(str):
    """Remain a normal status string for non-UI progress consumers."""

    def __new__(cls, message, phase=None, *, yamaha_pianosoft_confirmed=False,
                greaseweazle_progress=None):
        if phase not in (None, "inspect", "read", "organize"):
            raise ValueError(f"Unknown disk read phase: {phase}")
        result = super().__new__(cls, message)
        result.read_phase = phase
        result.yamaha_pianosoft_confirmed = bool(yamaha_pianosoft_confirmed)
        result.greaseweazle_progress = greaseweazle_progress
        return result
