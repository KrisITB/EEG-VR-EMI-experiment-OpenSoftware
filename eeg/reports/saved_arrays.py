"""Minimal readers for saved numerical arrays used only for presentation."""

from __future__ import annotations

import ast
import struct
from pathlib import Path


def _nested_values(values: tuple, shape: tuple[int, ...]) -> object:
    iterator = iter(values)

    def build(dimensions: tuple[int, ...]) -> object:
        if len(dimensions) == 1:
            return [next(iterator) for _ in range(dimensions[0])]
        return [build(dimensions[1:]) for _ in range(dimensions[0])]

    return build(shape)


def read_float64_npy(path: Path) -> dict:
    """Read a saved C-order little-endian float64 NumPy array."""

    return _read_npy(path, ("<f8", "=f8"), "<f8", 8, "d")


def read_int16_npy(path: Path) -> dict:
    """Read a saved C-order little-endian int16 NumPy array (e.g. a contributing-Run count)."""

    return _read_npy(path, ("<i2", "=i2"), "<i2", 2, "h")


def _read_npy(
    path: Path, accepted: tuple[str, ...], dtype: str, item_size: int, code: str
) -> dict:

    with path.open("rb") as handle:
        if handle.read(6) != b"\x93NUMPY":
            raise ValueError("invalid_npy_magic")
        major, minor = struct.unpack("BB", handle.read(2))
        if (major, minor) == (1, 0):
            header_size = struct.unpack("<H", handle.read(2))[0]
        elif major in {2, 3}:
            header_size = struct.unpack("<I", handle.read(4))[0]
        else:
            raise ValueError("unsupported_npy_version")
        header = ast.literal_eval(
            handle.read(header_size).decode("utf-8" if major == 3 else "latin1")
        )
        shape = tuple(int(value) for value in header.get("shape", ()))
        if (
            header.get("descr") not in set(accepted)
            or header.get("fortran_order") is not False
            or not shape
            or any(value < 1 for value in shape)
        ):
            raise ValueError("unsupported_npy_contract")
        count = 1
        for value in shape:
            count *= value
        payload = handle.read()
        if len(payload) != count * item_size:
            raise ValueError("invalid_npy_payload")
        values = struct.unpack(f"<{count}{code}", payload)
    return {"dtype": dtype, "shape": list(shape), "values": _nested_values(values, shape)}


__all__ = ["read_float64_npy", "read_int16_npy"]
