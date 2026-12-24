"""Cooldown suppression, group mute snoozing, and runtime metrics."""

from __future__ import annotations

import time
from typing import Callable


class AlertGate:
    """Protect monthly Zalo Bot quota via cooldowns and temporary /mute snoozes."""

    def __init__(
        self,
        default_cooldown_seconds: int = 60,
        per_camera_cooldowns: dict[str, int] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._default_cooldown = max(0, int(default_cooldown_seconds))
        self._per_camera = {
            k.lower(): max(0, int(v)) for k, v in (per_camera_cooldowns or {}).items()
        }
        self._clock = clock
        self._last_sent: dict[tuple[str, str], float] = {}
        self._muted_until: dict[str, float] = {}

        self.started_at: float = time.time()
        self.messages_sent: int = 0
        self.photos_sent: int = 0
        self.files_sent: int = 0
        self.alerts_suppressed: int = 0

    def cooldown_for(self, camera_id: str, override: int | None = None) -> int:
        """Return effective cooldown seconds for a camera."""
        if override is not None:
            return max(0, int(override))
        return self._per_camera.get(camera_id.lower(), self._default_cooldown)

    def mute(self, chat_id: str, minutes: float) -> float:
        """Mute alerts for chat_id for the specified number of minutes."""
        duration = max(1.0, float(minutes) * 60.0)
        until = self._clock() + duration
        self._muted_until[str(chat_id)] = until
        return duration

    def unmute(self, chat_id: str) -> bool:
        """Clear mute for chat_id. Return True if it was muted."""
        return self._muted_until.pop(str(chat_id), None) is not None

    def muted_remaining(self, chat_id: str) -> float:
        """Return remaining mute seconds for chat_id (0 if active)."""
        until = self._muted_until.get(str(chat_id))
        if until is None:
            return 0.0
        rem = until - self._clock()
        if rem <= 0:
            self._muted_until.pop(str(chat_id), None)
            return 0.0
        return rem

    def is_muted(self, chat_id: str) -> bool:
        """Return True if alerts are currently muted in chat_id."""
        return self.muted_remaining(chat_id) > 0

    def check_alert(
        self,
        chat_id: str,
        camera_id: str,
        *,
        cooldown_override: int | None = None,
        bypass_mute: bool = False,
    ) -> tuple[bool, str, float]:
        """Check whether an alert may be sent and mark timestamp if allowed.

        Returns (allowed, reason, remaining_seconds).
        Reason is one of: "ok", "muted", "cooldown".
        """
        chat_key = str(chat_id)
        cam_key = camera_id.lower()

        if not bypass_mute:
            mute_rem = self.muted_remaining(chat_key)
            if mute_rem > 0:
                self.alerts_suppressed += 1
                return False, "muted", mute_rem

        cd = self.cooldown_for(cam_key, cooldown_override)
        now = self._clock()
        if cd > 0:
            last = self._last_sent.get((chat_key, cam_key))
            if last is not None and (now - last) < cd:
                rem = max(0.0, cd - (now - last))
                self.alerts_suppressed += 1
                return False, "cooldown", rem

        self._last_sent[(chat_key, cam_key)] = now
        return True, "ok", 0.0

    def snapshot_stats(self) -> dict[str, int | float]:
        """Return runtime counters for /health and /status."""
        return {
            "uptime_seconds": max(0, int(time.time() - self.started_at)),
            "messages_sent": self.messages_sent,
            "photos_sent": self.photos_sent,
            "files_sent": self.files_sent,
            "alerts_suppressed": self.alerts_suppressed,
        }
