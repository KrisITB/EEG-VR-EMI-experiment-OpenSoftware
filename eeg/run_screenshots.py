"""Run screengrab persistence and automated white-screen validation.

The conductor captures one PNG per stimulus epoch (plus a session-start grab
after immersive entry) so the operator can traverse what was on the headset
display at each point of the run and confirm it matches the expected condition.

This module is the only place that decodes image bytes, keeping the conductor
and runtime free of image-library imports. ``Pillow`` is used when available
(it is pulled in by the ``mne``/``matplotlib`` stack already declared in
``requirements.txt``); a small stdlib decoder handles the synthetic-emulator
PNGs if Pillow is absent. Validation is best-effort: a decode or import failure
produces a ``passed: false`` entry with a reason instead of raising.
"""

from __future__ import annotations

import functools
import io
import re
import struct
import zlib
from pathlib import Path
from typing import Optional

import numpy as np

SCREENSHOTS_DIR_NAME = "screenshots"

# Pillow is pulled in by the mne/matplotlib stack already declared in
# requirements.txt. Import it eagerly at module load so the (relatively heavy)
# first import does not happen inside a timed stimulus epoch; fall back to the
# stdlib decoder below if it is unavailable.
try:
    from PIL import Image as _PIL_IMAGE  # type: ignore
except Exception:  # pragma: no cover - PIL is a hard transitive dependency
    _PIL_IMAGE = None

WHITE_EXPECTED_BRIGHTNESS_PERCENT = 100
WHITE_MEAN_TOLERANCE = 25.0
WHITE_STD_MAX = 25.0
IMMERSIVE_UNIFORM_STD_MAX = 25.0
# The white check looks at the two lens areas only. The Quest 2 screengrab is one frame holding both
# eyes side by side; each eye's image is a rounded square on a black background, so the corners of
# the frame and the gap between the eyes are always black and would pull any whole-frame mean far
# below white. The two regions are ellipses given as FRACTIONS of the image width and height (never
# pixels), so any image size with the same layout gives the same region; with the native layout
# (each eye about as wide as the frame is tall) they are near-circles. Fitted to stored screengrabs at
# 3664x1920 and 458x240, where the two sizes agree to three decimals: left eye x 0.004-0.492, right
# eye x 0.506-0.996, both y 0.008-0.982.
LENS_CENTRES_X = (0.248, 0.752)
LENS_CENTRE_Y = 0.495
LENS_HALF_WIDTH = 0.243
LENS_HALF_HEIGHT = 0.487
# The region keeps to 90 % of the fitted radius. The lens edge is soft (anti-aliased, and its
# exact position moves a little with the headset's eye-relief and eye-distance setting), and the
# check must read solid white, not the rim. The margin keeps the mask inside the white by at least
# a tenth of the radius; each region covers about 64 % of its eye's bounding box.
LENS_MASK_MARGIN = 0.90
# a saved Run screenshot is the whole frame at one-eighth of its width and height, 8-bit grayscale.
SCREENSHOT_SHRINK_FACTOR = 8
STORED_FORMAT_SHRUNK = "png_gray8_one_eighth"
STORED_FORMAT_SHRINK_FAILED = "original_full_size_shrink_failed"
_FILENAME_SAFE = re.compile(r"[^A-Za-z0-9_.-]+")


def _safe_label(value: object) -> str:
    text = str(value if value is not None else "")
    cleaned = _FILENAME_SAFE.sub("_", text).strip("._-")
    return cleaned or "unknown"


def build_screenshot_filename(
    *,
    sequence_index: Optional[int],
    label: str,
    condition: Optional[str],
    lsl_timestamp: Optional[float],
) -> str:
    """Build a deterministic, sortable PNG filename for one run screengrab."""
    if sequence_index is not None:
        prefix = f"epoch_{int(sequence_index):03d}"
    else:
        prefix = _safe_label(label or "session_start")
    cond = _safe_label(condition) if condition else "NA"
    ts = f"{float(lsl_timestamp):.3f}" if lsl_timestamp is not None else "na"
    return f"{prefix}_{cond}_{ts}.png"


_RUN_DIR_NAME = re.compile(r"^run_(\d+)$")
_ATTEMPT_DIR_NAME = re.compile(r"^attempt_(\d+)$")
_NAME_PART_UNSAFE = re.compile(r"[^A-Za-z0-9]+")
CAMPAIGN_ID_PREFIX_LENGTH = 8
NO_CAMPAIGN_NAME_PART = "none"


def build_screenshot_name(
    *,
    run_dir: Path,
    campaign_id: Optional[str],
    sequence_index: Optional[int],
    label: str,
) -> Optional[str]:
    """The name of a NEW screengrab: ``campaign-<id8>_run-003_attempt-05_epoch-051.png``.

    One ``.`` only (the extension); key-value parts joined by ``_``, values joined by ``-``.
    ``<id8>`` is the first 8 characters of the campaign id (``none`` when the attempt has no
    campaign). The epoch number is 1-based, as the operator sees it ("epoch 51/96"); the
    manifest's ``label`` and ``sequence_index`` stay 0-based. A grab with no sequence index
    (the session start) reads ``session-start``. Returns None when the run folder is not
    ``.../run_NNN/attempt_NN``: the caller then keeps the older name. Files already on disk are
    never renamed; every reader takes both patterns, because none parses a name.
    """

    run_match = _RUN_DIR_NAME.match(Path(run_dir).parent.name)
    attempt_match = _ATTEMPT_DIR_NAME.match(Path(run_dir).name)
    if run_match is None or attempt_match is None:
        return None
    campaign = _NAME_PART_UNSAFE.sub("", str(campaign_id or ""))[:CAMPAIGN_ID_PREFIX_LENGTH].lower()
    if sequence_index is not None:
        which = f"epoch-{int(sequence_index) + 1:03d}"
    else:
        which = _NAME_PART_UNSAFE.sub("-", str(label or "session_start")).strip("-").lower() or "session-start"
    return (
        f"campaign-{campaign or NO_CAMPAIGN_NAME_PART}"
        f"_run-{int(run_match.group(1)):03d}"
        f"_attempt-{int(attempt_match.group(1)):02d}"
        f"_{which}.png"
    )


def _gray8_png(gray: np.ndarray) -> bytes:
    """Encode an ``(H, W)`` uint8 array as an 8-bit grayscale PNG (stdlib only)."""

    height, width = gray.shape
    raw = b"".join(b"\x00" + gray[row].tobytes() for row in range(height))

    def chunk(kind: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(payload, zlib.crc32(kind)) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def shrink_screenshot_png(png_bytes: bytes) -> tuple[bytes, int, int]:
    """whole frame at 1/8 width and height (each at least 1 pixel), 8-bit grayscale PNG.

    Returns ``(png, width, height)``. Raises on an undecodable image; the caller keeps the original.
    Each output pixel is the mean of its 8x8 block (area average), via Pillow when available.
    """

    if _PIL_IMAGE is not None:
        with _PIL_IMAGE.open(io.BytesIO(png_bytes)) as img:
            gray = img.convert("L")
            size = (max(1, gray.width // SCREENSHOT_SHRINK_FACTOR), max(1, gray.height // SCREENSHOT_SHRINK_FACTOR))
            small = gray.resize(size, _PIL_IMAGE.BOX)
        out = io.BytesIO()
        small.save(out, format="PNG")
        return out.getvalue(), size[0], size[1]
    arr = _decode_png_rgb(png_bytes)
    if arr is None or arr.size == 0:
        raise ValueError("screenshot could not be decoded")
    gray = arr[..., :3].astype(np.float64).mean(axis=2) if arr.ndim == 3 else arr.astype(np.float64)
    f = SCREENSHOT_SHRINK_FACTOR
    new_h, new_w = max(1, gray.shape[0] // f), max(1, gray.shape[1] // f)
    small = np.empty((new_h, new_w), dtype=np.uint8)
    for y in range(new_h):
        y0, y1 = y * f, min(gray.shape[0], (y + 1) * f) if gray.shape[0] >= f else gray.shape[0]
        for x in range(new_w):
            x0, x1 = x * f, min(gray.shape[1], (x + 1) * f) if gray.shape[1] >= f else gray.shape[1]
            small[y, x] = int(round(float(gray[y0:y1, x0:x1].mean())))
    return _gray8_png(small), new_w, new_h


def screenshot_file_saved(entry: dict) -> bool:
    """True when the entry's file was written: no ``write_failed`` and (if the key is present) a filename."""

    if entry.get("write_failed"):
        return False
    return "filename" not in entry or bool(entry.get("filename"))


def save_run_screenshot(
    run_dir: Path,
    png_bytes: bytes,
    *,
    sequence_index: Optional[int],
    label: str,
    condition: Optional[str],
    visual_state: Optional[str],
    refresh_rate_hz: Optional[int],
    lsl_timestamp: Optional[float],
    synthetic: bool,
    expected_brightness_percent: int = WHITE_EXPECTED_BRIGHTNESS_PERCENT,
    campaign_id: Optional[str] = None,
) -> dict:
    """Persist one screengrab PNG under ``run_dir/screenshots/`` and validate it.

    Returns a manifest entry dict (without the run-relative ``path`` filled in
    by the caller). Never raises: capture/validation failures are recorded as
    ``passed: false`` with a ``reason``.
    """
    entry: dict = {
        "sequence_index": sequence_index,
        "label": str(label),
        "condition": condition,
        "visual_state": visual_state,
        "refresh_rate_hz": refresh_rate_hz,
        "lsl_timestamp": lsl_timestamp,
        "synthetic": bool(synthetic),
        "filename": None,
        "bytes": len(png_bytes) if png_bytes else 0,
        "validation": {
            "expected_state": str(visual_state or "WHITE"),
            "expected_brightness_percent": int(expected_brightness_percent),
            "passed": False,
            "reason": "not_validated",
        },
    }
    if not png_bytes:
        entry["validation"]["reason"] = "no_png_bytes"
        return entry

    screenshots_dir = run_dir / SCREENSHOTS_DIR_NAME
    screenshots_dir.mkdir(parents=True, exist_ok=True)
    filename = build_screenshot_name(
        run_dir=run_dir, campaign_id=campaign_id, sequence_index=sequence_index, label=label
    ) or build_screenshot_filename(
        sequence_index=sequence_index,
        label=label,
        condition=condition,
        lsl_timestamp=lsl_timestamp,
    )
    destination = screenshots_dir / filename
    # Avoid collisions if the same timestamp is captured twice.
    counter = 1
    while destination.exists():
        destination = screenshots_dir / f"{destination.stem}_{counter}{destination.suffix}"
        counter += 1
        if counter > 999:
            break
    # the automatic check runs on the full-size, full-colour image FIRST; only then is the
    # image shrunk for storage. The result is stored with the entry.
    validation = validate_white_screen(
        png_bytes,
        visual_state=visual_state,
        expected_brightness_percent=expected_brightness_percent,
    )
    stored, stored_format = png_bytes, STORED_FORMAT_SHRINK_FAILED
    try:
        stored, stored_width, stored_height = shrink_screenshot_png(png_bytes)
        stored_format = STORED_FORMAT_SHRUNK
        entry["stored_width"], entry["stored_height"] = stored_width, stored_height
    except Exception:  # noqa: BLE001 -- never lose the evidence: keep the original and say so
        pass
    try:
        destination.write_bytes(stored)
    except OSError as exc:
        # the check's result is stored even when the file cannot be written.
        entry["validation"] = validation
        entry["write_failed"] = f"{type(exc).__name__}: {exc}"
        return entry

    entry["filename"] = destination.name
    entry["original_bytes"] = len(png_bytes)
    entry["bytes"] = len(stored)
    entry["stored_format"] = stored_format
    entry["validation"] = validation
    return entry


@functools.lru_cache(maxsize=4)
def lens_mask(height: int, width: int) -> np.ndarray:
    """Boolean ``(height, width)`` mask of the two lens regions, built once per image size.

    Pixel centres are compared with the fractional centres and semi-axes above, so the same
    fractions apply at every size. The cached array is read-only.
    """

    ys = (np.arange(height, dtype=np.float64) + 0.5) / height
    xs = (np.arange(width, dtype=np.float64) + 0.5) / width
    ry = LENS_HALF_HEIGHT * LENS_MASK_MARGIN
    rx = LENS_HALF_WIDTH * LENS_MASK_MARGIN
    dy = ((ys - LENS_CENTRE_Y) / ry) ** 2
    mask = np.zeros((height, width), dtype=bool)
    for cx in LENS_CENTRES_X:
        dx = ((xs - cx) / rx) ** 2
        mask |= (dy[:, None] + dx[None, :]) <= 1.0
    mask.setflags(write=False)
    return mask


def lens_region_description() -> dict:
    """The region's fractions and margin, recorded with every check so the region is traceable."""

    return {
        "name": "two_lens_ellipses_by_fraction",
        "centres_x": list(LENS_CENTRES_X),
        "centre_y": LENS_CENTRE_Y,
        "half_width": LENS_HALF_WIDTH,
        "half_height": LENS_HALF_HEIGHT,
        "margin": LENS_MASK_MARGIN,
    }


def validate_white_screen(
    png_bytes: bytes,
    *,
    visual_state: Optional[str] = "WHITE",
    expected_brightness_percent: int = WHITE_EXPECTED_BRIGHTNESS_PERCENT,
    roi: Optional[tuple[int, int, int, int]] = None,
) -> dict:
    """Validate a headset screengrab against the expected solid visual state.

    For the H1 white-screen protocol the per-epoch screengrab should be a
    uniformly near-white frame. The check computes the per-channel mean and
    standard deviation over the two lens regions (or an explicit crop) and reports ``passed`` when
    the mean is within ``WHITE_MEAN_TOLERANCE`` of the brightness-scaled target
    and the std is below ``WHITE_STD_MAX`` (no outliers / non-uniform content).

    Parameters
    ----------
    png_bytes : bytes
        Raw PNG bytes from the Quest screencap or synthetic emulator.
    visual_state : str, optional
        Expected visual state. Only ``WHITE`` is validated as near-white; any
        other state (e.g. ``BLACK``) is reported as ``not_applicable``.
    expected_brightness_percent : int, optional
        Headset brightness the white frame was captured at (1-100). The target
        mean is ``255 * brightness / 100``.
    roi : tuple, optional
        ``(x0, y0, x1, y1)`` crop inside the image; ``None`` uses the two lens regions
        (``lens_mask``), never the whole frame.
    """
    expected_state = str(visual_state or "WHITE").strip().upper()
    result: dict = {
        "expected_state": expected_state,
        "expected_brightness_percent": int(expected_brightness_percent),
        "roi": list(roi) if roi else None,
        "mean_rgb": None,
        "std_rgb": None,
        "passed": False,
        "reason": "not_validated",
    }
    if expected_state != "WHITE":
        result["reason"] = "not_applicable"
        result["passed"] = True
        return result

    arr = _decode_png_rgb(png_bytes)
    if arr is None:
        result["reason"] = "decode_failed"
        return result
    if arr.size == 0:
        result["reason"] = "empty_image"
        return result

    height, width = arr.shape[:2]
    if roi is not None:
        x0, y0, x1, y1 = roi
        x0 = max(0, min(int(x0), width))
        x1 = max(0, min(int(x1), width))
        y0 = max(0, min(int(y0), height))
        y1 = max(0, min(int(y1), height))
        if x1 <= x0 or y1 <= y0:
            result["reason"] = "empty_roi"
            return result
        pixels = arr[y0:y1, x0:x1, :].reshape(-1, arr.shape[-1])
    else:
        mask = lens_mask(height, width)
        pixels = arr[mask]
        result["region"] = lens_region_description()
        result["region_pixels"] = int(pixels.shape[0])
        if pixels.shape[0] == 0:
            result["reason"] = "empty_region"
            return result

    mean_rgb = [float(round(v, 3)) for v in pixels.mean(axis=0)]
    std_rgb = [float(round(v, 3)) for v in pixels.std(axis=0)]
    result["mean_rgb"] = mean_rgb
    result["std_rgb"] = std_rgb

    brightness = max(1, min(100, int(expected_brightness_percent))) / 100.0
    target = 255.0 * brightness
    mean_max = max(mean_rgb) if mean_rgb else 0.0
    std_max = max(std_rgb) if std_rgb else 0.0
    if abs(mean_max - target) > WHITE_MEAN_TOLERANCE:
        result["reason"] = f"mean_below_target:target={target:.1f},got={mean_max:.1f}"
        return result
    if std_max > WHITE_STD_MAX:
        result["reason"] = f"non_uniform:std={std_max:.1f}"
        return result
    result["reason"] = "ok"
    result["passed"] = True
    return result


def detect_immersive_confirmed(
    png_bytes: bytes,
    *,
    uniform_std_max: float = IMMERSIVE_UNIFORM_STD_MAX,
    roi: Optional[tuple[int, int, int, int]] = None,
) -> dict:
    """Detect whether a screengrab shows a uniform immersive scene vs browser UI.

    After each verified DevTools immersive-entry attempt, a probe screengrab
    is analysed here (extra evidence only; the page-reported WebXR session
    decides). A **uniformly-coloured** frame (all-white
    *or* all-black — the WebXR client may show either before the first
    condition) is consistent with immersive entry; **non-uniform** content (high
    per-channel std from browser chrome, text, and buttons) means the Oculus
    Browser 2D page is still visible.

    Parameters
    ----------
    png_bytes : bytes
        Raw PNG bytes from the Quest screencap or synthetic emulator.
    uniform_std_max : float, optional
        Maximum per-channel standard deviation for the frame to be considered
        uniform (immersive). Default ``25.0`` — same threshold as the per-epoch
        white-screen validation.
    roi : tuple, optional
        ``(x0, y0, x1, y1)`` crop; ``None`` uses the full frame.

    Returns
    -------
    dict
        ``{confirmed, reason, mean_rgb, std_rgb, roi}``.
    """
    result: dict = {
        "confirmed": False,
        "reason": "not_checked",
        "mean_rgb": None,
        "std_rgb": None,
        "roi": list(roi) if roi else None,
    }
    arr = _decode_png_rgb(png_bytes)
    if arr is None:
        result["reason"] = "decode_failed"
        return result
    if arr.size == 0:
        result["reason"] = "empty_image"
        return result

    height, width = arr.shape[:2]

    if roi is not None:
        x0, y0, x1, y1 = roi
        x0 = max(0, min(int(x0), width))
        x1 = max(0, min(int(x1), width))
        y0 = max(0, min(int(y0), height))
        y1 = max(0, min(int(y1), height))
        if x1 <= x0 or y1 <= y0:
            result["reason"] = "empty_roi"
            return result
        boxes = [(x0, y0, x1, y1)]
        result["roi"] = [x0, y0, x1, y1]
    else:
        # Sample a central box within each stereo eye-half (middle 50% of each
        # half's width, middle 50% of the height). A Quest screencap is a
        # side-by-side stereo buffer: measuring the *full* frame lets the black
        # lens borders/corners and the dead seam between the eyes inflate std,
        # so even a genuinely uniform (white or black) immersive scene reads as
        # "non-uniform". Eye-center boxes skip those regions. For a mono
        # synthetic emulator frame the two boxes are just two windows on the
        # same uniform fill, so this stays correct there too.
        half = width // 2
        boxes = [
            (half // 4, height // 4, half - half // 4, (3 * height) // 4),
            (half + half // 4, height // 4, width - half // 4, (3 * height) // 4),
        ]
        result["roi"] = [list(b) for b in boxes]

    region_stats: list[dict] = []
    pooled = []
    for (bx0, by0, bx1, by1) in boxes:
        if bx1 <= bx0 or by1 <= by0:
            continue
        crop = arr[by0:by1, bx0:bx1, :]
        if crop.size == 0:
            continue
        flat = crop.reshape(-1, crop.shape[-1])
        r_mean = [float(round(v, 3)) for v in flat.mean(axis=0)]
        r_std = [float(round(v, 3)) for v in flat.std(axis=0)]
        region_stats.append({"box": [bx0, by0, bx1, by1], "mean_rgb": r_mean, "std_rgb": r_std})
        pooled.append(flat)

    if not pooled:
        result["reason"] = "empty_roi"
        return result

    all_flat = np.concatenate(pooled, axis=0)
    result["mean_rgb"] = [float(round(v, 3)) for v in all_flat.mean(axis=0)]
    result["std_rgb"] = [float(round(v, 3)) for v in all_flat.std(axis=0)]
    if len(region_stats) > 1:
        result["regions"] = region_stats

    # Every evaluated region must be uniform: use the worst (max) per-channel
    # std across regions so a single uniform eye can't false-confirm while the
    # other eye still shows browser chrome.
    worst = max((max(rs["std_rgb"]) if rs["std_rgb"] else 0.0) for rs in region_stats)
    if worst <= float(uniform_std_max):
        result["reason"] = "uniform_scene"
        result["confirmed"] = True
        return result
    result["reason"] = "non_uniform_browser_content"
    return result


def _decode_png_rgb(png_bytes: bytes) -> Optional[np.ndarray]:
    """Decode a PNG into an ``(H, W, 3)`` uint8 array.

    Tries Pillow first (handles all PNG variants), then falls back to a small
    stdlib decoder for the 8-bit truecolor PNGs the synthetic emulator emits.
    """
    if _PIL_IMAGE is not None:
        try:
            import io

            with _PIL_IMAGE.open(io.BytesIO(png_bytes)) as img:
                return np.asarray(img.convert("RGB"), dtype=np.uint8)
        except Exception:
            pass
    return _decode_png_rgb_stdlib(png_bytes)


def _decode_png_rgb_stdlib(png_bytes: bytes) -> Optional[np.ndarray]:
    """Minimal 8-bit truecolor/RGBA PNG decoder (handles all 5 filter types)."""
    try:
        if not png_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            return None
        offset = 8
        width = height = bit_depth = color_type = None
        idat = bytearray()
        palette: Optional[bytes] = None
        while offset < len(png_bytes):
            chunk_len = struct.unpack(">I", png_bytes[offset:offset + 4])[0]
            chunk_type = png_bytes[offset + 4:offset + 8]
            payload = png_bytes[offset + 8:offset + 8 + chunk_len]
            offset += 12 + chunk_len
            if chunk_type == b"IHDR":
                width, height, bit_depth, color_type, *_ = struct.unpack(">IIBBBBB", payload)
            elif chunk_type == b"IDAT":
                idat.extend(payload)
            elif chunk_type == b"PLTE":
                palette = bytes(payload)
            elif chunk_type == b"IEND":
                break
        if width is None or height is None or bit_depth != 8:
            return None

        raw = zlib.decompress(bytes(idat))
        if color_type == 2:  # RGB
            channels = 3
        elif color_type == 6:  # RGBA
            channels = 4
        elif color_type == 0:  # Grayscale
            channels = 1
        elif color_type == 3 and palette is not None:  # Indexed
            channels = 1
        else:
            return None

        stride = 1 + width * channels
        out = np.zeros((height, width, 3), dtype=np.uint8)
        prev_row = np.zeros((width, channels), dtype=np.int32)
        for y in range(height):
            row_start = y * stride
            filter_type = raw[row_start]
            scanline = np.frombuffer(
                raw[row_start + 1:row_start + 1 + width * channels], dtype=np.uint8
            ).astype(np.int32).reshape(width, channels)
            recon = _defilter_row(filter_type, scanline, prev_row, channels)
            prev_row = recon
            if channels == 3:
                out[y] = recon.astype(np.uint8)
            elif channels == 4:
                out[y] = recon[:, :3].astype(np.uint8)
            elif channels == 1:
                gray = recon[:, 0:1].astype(np.uint8)
                out[y] = np.repeat(gray, 3, axis=1)
            elif color_type == 3 and palette is not None:
                idx = recon[:, 0].astype(np.uint8)
                rgb = np.frombuffer(palette, dtype=np.uint8).reshape(-1, 3)
                out[y] = rgb[idx]
        return out
    except Exception:
        return None


def _defilter_row(filter_type: int, scanline: np.ndarray, prev_row: np.ndarray, channels: int) -> np.ndarray:
    """Reverse a PNG row filter (types 0-4) and return the reconstructed row."""
    if filter_type == 0:
        return scanline
    if filter_type == 1:  # Sub
        for i in range(channels, scanline.size):
            scanline.flat[i] = (scanline.flat[i] + scanline.flat[i - channels]) & 0xFF
        return scanline
    if filter_type == 2:  # Up
        return (scanline + prev_row) & 0xFF
    if filter_type == 3:  # Average
        for i in range(scanline.size):
            left = scanline.flat[i - channels] if i >= channels else 0
            up = int(prev_row.flat[i])
            scanline.flat[i] = (scanline.flat[i] + ((left + up) // 2)) & 0xFF
        return scanline
    if filter_type == 4:  # Paeth
        for i in range(scanline.size):
            left = int(scanline.flat[i - channels]) if i >= channels else 0
            up = int(prev_row.flat[i])
            up_left = int(prev_row.flat[i - channels]) if i >= channels else 0
            p = left + up - up_left
            pa, pb, pc = abs(p - left), abs(p - up), abs(p - up_left)
            predictor = left if pa <= pb and pa <= pc else (up if pb <= pc else up_left)
            scanline.flat[i] = (scanline.flat[i] + predictor) & 0xFF
        return scanline
    return scanline
