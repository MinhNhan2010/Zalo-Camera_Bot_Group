"""Persistent JSON state store (monthly quota counters & arm mode) and schedule helpers."""

from __future__ import annotations

from datetime import datetime
import json
import logging
from pathlib import Path
import tempfile
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_LOGGER = logging.getLogger(__name__)


def current_month_key(tz_name: str = "Asia/Ho_Chi_Minh") -> str:
    """Return current YYYY-MM key in the configured timezone."""
    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        tz = ZoneInfo("UTC")
    return datetime.now(tz).strftime("%Y-%m")


def _parse_hhmm(value: str) -> int:
    parts = value.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid HH:MM time string: '{value}'")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Time out of range: '{value}'")
    return hour * 60 + minute


def is_within_schedule(now: datetime, start_hhmm: str, end_hhmm: str) -> bool:
    """Return True if `now` falls within [start_hhmm, end_hhmm).

    Supports both same-day windows (e.g. 08:00-17:00) and overnight windows
    (e.g. 22:00-06:00).
    """
    start_min = _parse_hhmm(start_hhmm)
    end_min = _parse_hhmm(end_hhmm)
    cur_min = now.hour * 60 + now.minute

    if start_min == end_min:
        return True
    if start_min < end_min:
        return start_min <= cur_min < end_min
    return cur_min >= start_min or cur_min < end_min


class StateStore:
    """Atomic JSON persistence for monthly Zalo Bot quota and arm mode."""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        timezone: str = "Asia/Ho_Chi_Minh",
    ) -> None:
        self.path = Path(path) if path else None
        self.timezone = timezone
        self.data: dict[str, Any] = self._default_state(current_month_key(timezone))
        self.load()

    @staticmethod
    def _default_state(month: str) -> dict[str, Any]:
        return {
            "month": month,
            "messages_sent": 0,
            "photos_sent": 0,
            "files_sent": 0,
            "alerts_suppressed": 0,
            "warned_80": False,
            "arm_mode": "auto",
        }

    def roll_month_if_needed(self, month: str | None = None) -> bool:
        """Reset monthly counters when YYYY-MM advances. Return True if rolled."""
        target = month or current_month_key(self.timezone)
        if self.data.get("month") == target:
            return False
        arm_mode = self.data.get("arm_mode", "auto")
        self.data = self._default_state(target)
        self.data["arm_mode"] = arm_mode if arm_mode in ("auto", "armed", "disarmed") else "auto"
        self.save()
        return True

    def load(self) -> None:
        """Load state from disk if configured and present."""
        if self.path is None or not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                merged = self._default_state(current_month_key(self.timezone))
                merged.update(raw)
                self.data = merged
                self.roll_month_if_needed()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Could not load state file %s: %s", self.path, err)

    def save(self) -> None:
        """Persist state atomically via temp file replace."""
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(self.data, ensure_ascii=False, indent=2)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(self.path.parent),
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp.write(payload)
                tmp_path = Path(tmp.name)
            tmp_path.replace(self.path)
        except OSError as err:
            _LOGGER.warning("Could not save state file %s: %s", self.path, err)
