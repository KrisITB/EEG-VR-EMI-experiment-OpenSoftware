"""Which D-78 hypothesis families are exploratory (D-178).

Pure: no imports. :mod:`eeg.analysis.confirmatory_families` re-exports the name unchanged, and
the report process reads it from here without loading ``eeg.analysis``.
"""

from __future__ import annotations

#: D-178 (human researcher, category 1, PM pm397): the two third-harmonic families are demoted from
#: confirmatory to exploratory. They are still computed and reported, labelled exploratory, and are
#: in no confirmatory Holm family. Reasons (his text): the converter's sinc filter weakens the third
#: harmonics by 40-83 dB, and at the declared rates the 5th harmonic of 72 Hz lies 0.01 Hz from the
#: 3rd harmonic of 120 Hz (outside the harmonic 1-4 control screen), so 72 Hz is not a clean control
#: for the 120 Hz third harmonic.
EXPLORATORY_FAMILY_IDS: tuple[str, ...] = ("H2a.3", "H2b.3")

__all__ = ["EXPLORATORY_FAMILY_IDS"]
