"""Deterministic provider-name normalization used by duplicate matching."""

from __future__ import annotations

import unicodedata

from .transliteration import deunicode


def canonical_source_text(value: str) -> str:
    """Return one trimmed provider string without embedded NUL characters.

    JSON can encode U+0000, but PostgreSQL text and jsonb cannot store it.
    Provider snapshots occasionally use NUL as an accidental field boundary,
    so adapters replace each run and its surrounding whitespace with one space.
    Strict contract validation then rejects any NUL that bypasses an adapter.
    """

    return " ".join(part.strip() for part in value.split("\x00") if part.strip())


def provider_name_key(name: str) -> str:
    """Return one accent-folded, alphanumeric provider-name key.

    The bundled transliteration table keeps matching stable across platforms.
    Control characters become spaces before transliteration, and every other
    non-ASCII or non-alphanumeric boundary collapses to one space.
    """

    transliterated = deunicode(
        "".join(
            " " if unicodedata.category(character) == "Cc" else character
            for character in name
        )
    )
    return " ".join(
        "".join(
            character if character.isascii() and character.isalnum() else " "
            for character in transliterated.casefold()
        ).split()
    )
