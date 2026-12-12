"""Pure, ADB-free scene judgements for the headset's screen captures.

Two helpers remain, both live:

- :func:`is_white_scene` -- does a capture show the immersive white scene?
  Used by ``vr/immersive_check.py`` (the headset response check's
  white-screen check) and ``QuestService._check_white_scene``.
- :func:`is_display_lit` -- is the display lit at all? Used by ``QuestService._check_display_lit``.

Kept separate from ``vr/quest_control.py`` (which owns ADB/subprocess calls)
so they can be unit-tested directly against a real capture fixture with no
device and no subprocess mocking. The button-location, capture-to-input
mapping, stale-URL and passthrough helpers that used to live here served only
the blind-tap / capture-located immersive entry and were deleted with it
before the freeze.
"""

from __future__ import annotations

import numpy as np
from PIL import Image

from vr.immersive_check_settings import (
    WHITE_BRIGHTNESS_PASS_MARK,
    WHITE_FRACTION_PASS_MARK,
)


def is_white_scene(
    image: Image.Image,
    *,
    eye: str = "left",
    brightness_threshold: int = WHITE_BRIGHTNESS_PASS_MARK,
    min_white_fraction: float = WHITE_FRACTION_PASS_MARK,
) -> dict:
    """Judge whether ``image`` shows the immersive white scene: most pixels
    in the given eye's half are near-white. Returns ``{"white": bool,
    "fraction_white": float, "mean_brightness": float, "eye": str}``."""
    gray = np.asarray(image.convert("L"))
    height, width = gray.shape
    if eye == "left":
        sub = gray[:, : width // 2]
    elif eye == "right":
        sub = gray[:, width // 2 :]
    else:
        sub = gray
    if sub.size == 0:
        return {"white": False, "fraction_white": 0.0, "mean_brightness": 0.0, "eye": eye}
    fraction_white = float((sub >= brightness_threshold).mean())
    mean_brightness = float(sub.mean())
    return {
        "white": fraction_white >= min_white_fraction,
        "fraction_white": fraction_white,
        "mean_brightness": mean_brightness,
        "eye": eye,
    }


def is_display_lit(
    image: Image.Image,
    *,
    dark_pixel_threshold: int = 3,
    max_dark_fraction: float = 0.98,
) -> dict:
    """Judge whether ``image`` shows a LIT display, as distinct from a
    blank/asleep/off one. This is
    deliberately NOT a brightness gate: is explicit that a dim
    passthrough room (m1's capture read ``mean_brightness=6.9``) must still
    count as lit, while a genuinely blank capture from an asleep/off display
    reads as near-uniformly zero. "Lit" is defined as "not all/near-all
    zero pixels" -- the fraction of near-black pixels stays below
    ``max_dark_fraction`` (default 0.98, i.e. at least ~2% of the capture is
    not near-black).

    Returns ``{"lit": bool, "fraction_dark": float, "mean_brightness":
    float}``. Computed over the WHOLE capture (not eye-restricted) unlike
    :func:`is_white_scene`, this runs BEFORE the WebXR page is even open, so
    there is no eye layout yet to restrict to.
    """
    gray = np.asarray(image.convert("L"))
    if gray.size == 0:
        return {"lit": False, "fraction_dark": 1.0, "mean_brightness": 0.0}
    fraction_dark = float((gray <= dark_pixel_threshold).mean())
    mean_brightness = float(gray.mean())
    return {
        "lit": fraction_dark < max_dark_fraction,
        "fraction_dark": fraction_dark,
        "mean_brightness": mean_brightness,
    }
