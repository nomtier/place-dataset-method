"""Deterministic Unicode-to-ASCII mapping used by provider classification.

The bundled tables are copied from ``deunicode`` 1.6.2 under its BSD-3-Clause
license. Reading the same compact pointer format keeps Python classification
identical to the established Rust implementation without requiring a compiled
extension or platform-specific wheel.
"""

from __future__ import annotations

from functools import cache
from importlib.resources import files

_DATA_ROOT = files("place_dataset_method").joinpath("data/deunicode")
_MAPPING = _DATA_ROOT.joinpath("mapping.txt").read_bytes()
_POINTERS = _DATA_ROOT.joinpath("pointers.bin").read_bytes()
_POINTER_SIZE = 3
_UNKNOWN = b"[?]"


@cache
def _transliterate_character(character: str) -> bytes:
    """Decode one Unicode character from the compact deunicode tables."""

    offset = ord(character) * _POINTER_SIZE
    if offset + _POINTER_SIZE > len(_POINTERS):
        return _UNKNOWN
    first, second, length = _POINTERS[offset : offset + _POINTER_SIZE]
    if length <= 2:
        return bytes((first, second))[:length]
    mapping_offset = first | (second << 8)
    mapping_end = mapping_offset + length
    if mapping_end > len(_MAPPING):
        return _UNKNOWN
    return _MAPPING[mapping_offset:mapping_end]


def deunicode(value: str) -> str:
    """Return the exact ASCII transliteration for one Unicode string."""

    return b"".join(_transliterate_character(character) for character in value).decode(
        "ascii"
    )
