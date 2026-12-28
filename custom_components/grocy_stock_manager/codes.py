"""Scannable on-screen codes for products that have no manufacturer barcode."""

from __future__ import annotations

import io
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime

import segno

DEFAULT_HOUSE_CODE_PREFIX = "HOUSE-"
MAX_CODE_LENGTH = 128

# Only short numeric suffixes take part in numbering, so a code such as
# HOUSE-5000112572933 or HOUSE-BEANS never drags the sequence somewhere odd.
_MAX_NUMBER_DIGITS = 6
_MIN_NUMBER_WIDTH = 2


@dataclass(frozen=True, slots=True)
class HouseCode:
    """One allocated house code."""

    code: str
    number: int
    prefix: str


def next_house_code(
    used_codes: Iterable[str],
    prefix: str = DEFAULT_HOUSE_CODE_PREFIX,
) -> HouseCode:
    """Return the first numbered code after the highest one already in use.

    Numbers are never reused: a gap left by a deleted product stays a gap, so
    a printed label can never come back to life as a different product.
    """
    pattern = re.compile(
        rf"{re.escape(prefix)}(\d{{1,{_MAX_NUMBER_DIGITS}}})",
        re.IGNORECASE,
    )
    highest = 0
    for used in used_codes:
        match = pattern.fullmatch(used.strip())
        if match is not None:
            highest = max(highest, int(match.group(1)))
    number = highest + 1
    return HouseCode(
        code=f"{prefix}{number:0{_MIN_NUMBER_WIDTH}d}",
        number=number,
        prefix=prefix,
    )


def render_qr_svg(text: str) -> bytes:
    """Render text as a QR code that a scanner can read off a screen.

    The image always has a white background and the standard four-module quiet
    zone, so it stays readable on a dark dashboard.
    """
    code = segno.make(text, error="m", micro=False)
    buffer = io.BytesIO()
    code.save(
        buffer,
        kind="svg",
        scale=10,
        border=4,
        dark="#000000",
        light="#ffffff",
        xmldecl=False,
        nl=False,
    )
    return buffer.getvalue()


@dataclass(frozen=True, slots=True)
class ShownCode:
    """The code currently offered for scanning."""

    code: str
    label: str | None
    shown_at: datetime
    svg: bytes


class CodeDisplay:
    """Hold the one code the image entity is showing."""

    def __init__(self) -> None:
        self._current: ShownCode | None = None
        self._listeners: list[Callable[[], None]] = []

    @property
    def current(self) -> ShownCode | None:
        """Return the code on show, if any."""
        return self._current

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call the listener whenever the shown code changes."""
        self._listeners.append(listener)

        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    def show(self, shown: ShownCode) -> None:
        """Replace the shown code and tell every listener."""
        self._current = shown
        for listener in tuple(self._listeners):
            listener()
