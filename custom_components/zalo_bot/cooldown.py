"""Cooldown tracking and Zalo UTF-16 rich text alert helpers."""

from __future__ import annotations

import time
from typing import Any, Callable

from .const import (
    ALERT_LEVEL_CRITICAL,
    ALERT_LEVEL_INFO,
    ALERT_LEVEL_NOTICE,
    ALERT_LEVEL_OK,
    ALERT_LEVEL_WARNING,
)

ALERT_COLOR_MAP: dict[str, str] = {
    ALERT_LEVEL_CRITICAL: "c_db342e",
    ALERT_LEVEL_WARNING: "c_f27806",
    ALERT_LEVEL_NOTICE: "c_f7b503",
    ALERT_LEVEL_INFO: "c_15a85f",
    ALERT_LEVEL_OK: "c_15a85f",
}


class CooldownManager:
    """In-memory cooldown tracker keyed by arbitrary scope tuples."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._last_sent: dict[tuple[str, ...], float] = {}

    def check_and_mark(
        self, key: tuple[str, ...], cooldown_seconds: float
    ) -> tuple[bool, float]:
        """Return (allowed, remaining_seconds) and record send time if allowed."""
        if cooldown_seconds <= 0:
            self._last_sent[key] = self._clock()
            return True, 0.0

        now = self._clock()
        last = self._last_sent.get(key)
        if last is not None:
            elapsed = now - last
            if elapsed < cooldown_seconds:
                return False, max(0.0, cooldown_seconds - elapsed)

        self._last_sent[key] = now
        return True, 0.0

    def remaining(self, key: tuple[str, ...], cooldown_seconds: float) -> float:
        """Return seconds remaining before key is allowed again."""
        if cooldown_seconds <= 0:
            return 0.0
        last = self._last_sent.get(key)
        if last is None:
            return 0.0
        return max(0.0, cooldown_seconds - (self._clock() - last))

    def reset(self, key: tuple[str, ...] | None = None) -> None:
        """Clear one cooldown key or all tracked keys."""
        if key is None:
            self._last_sent.clear()
        else:
            self._last_sent.pop(key, None)


def utf16_len(text: str) -> int:
    """Return string length measured in UTF-16 code units for Zalo text_styles."""
    return len(text.encode("utf-16-le")) // 2


def build_alert_message(
    title: str | None,
    message: str,
    alert_level: str | None = None,
) -> tuple[str, list[dict[str, Any]] | None]:
    """Build raw text and Zalo text_styles for a styled alert message.

    Uses UTF-16 code unit offsets so surrogate-pair emojis (e.g. 🚨) do not
    shift style boundaries on Zalo clients.
    """
    level = (alert_level or "").strip().lower()
    color_code = ALERT_COLOR_MAP.get(level)

    if title and message:
        full_text = f"{title}\n{message}"
        header = title
    elif title:
        full_text = title
        header = title
    else:
        full_text = message
        header = message.split("\n", 1)[0]

    if not color_code or not header:
        return full_text, None

    styles = [
        {
            "start": 0,
            "len": utf16_len(header),
            "st": ["b", "f_18", color_code],
        }
    ]
    return full_text, styles
