"""Named settings for the Pre-run "Headset immersive check".

MOVED, NOT CHANGED: these are the exact values the experiment already used
(``is_white_scene``'s old default arguments, and the stimulus colour the
protocol conductor shows). Naming them in one place lets the check and the
tests refer to the same numbers. ``tests/test_headset_immersive_check.py``
fails if the conductor's stimulus visual state ever differs from
``STIMULUS_DISPLAY_COLOUR``.
"""

from __future__ import annotations

#: The stimulus visual state the experiment shows in the headset.
STIMULUS_DISPLAY_COLOUR = "WHITE"

#: A pixel counts as "white" at or above this 0-255 grey level.
WHITE_BRIGHTNESS_PASS_MARK = 235

#: The scene counts as white when at least this fraction of pixels are white.
WHITE_FRACTION_PASS_MARK = 0.6
