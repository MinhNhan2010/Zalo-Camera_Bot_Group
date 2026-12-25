"""Cooldown suppression, mute snoozing, arm/disarm schedule, and persistent quota guard."""

from __future__ import annotations

from datetime import datetime
import time
from typing import Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import QuotaConfig, ScheduleConfig
from .state_store import StateStore, is_within_schedule


class AlertGate:
    """Protect monthly Zalo Bot quota via schedule, mute, quota guard, and cooldowns."""

    def __init__(
        self,
        default_cooldown_seconds: int = 60,
        per_camera_cooldowns: dict[str, int] | None = None,
        *,
        state_store: StateStore | None = None,
        schedule: ScheduleConfig | None = None,
        quota: QuotaConfig | None = None,
        clock: Callable[[], float] = time.monotonic,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._default_cooldown = max(0, int(default_cooldown_seconds))
        self._per_camera = {
            k.lower(): max(0, int(v)) for k, v in (per_camera_cooldowns or {}).items()
        }
        self._store = state_store or StateStore()
        self._schedule = schedule or ScheduleConfig()
        self._quota = quota or QuotaConfig()
        self._clock = clock
        self._now_fn = now_fn
        self._last_sent: dict[tuple[str, str], float] = {}
        self._muted_until: dict[str, float] = {}
        self.started_at: float = time.time()

    @property
    def messages_sent(self) -> int:
        return int(self._store.data.get("messages_sent", 0))

    @messages_sent.setter
    def messages_sent(self, value: int) -> None:
        self._store.data["messages_sent"] = int(value)
        self._store.save()

    @property
    def photos_sent(self) -> int:
        return int(self._store.data.get("photos_sent", 0))

    @photos_sent.setter
    def photos_sent(self, value: int) -> None:
        self._store.data["photos_sent"] = int(value)
        self._store.save()

    @property
    def files_sent(self) -> int:
        return int(self._store.data.get("files_sent", 0))

    @files_sent.setter
    def files_sent(self, value: int) -> None:
        self._store.data["files_sent"] = int(value)
        self._store.save()

    @property
    def alerts_suppressed(self) -> int:
        return int(self._store.data.get("alerts_suppressed", 0))

    @alerts_suppressed.setter
    def alerts_suppressed(self, value: int) -> None:
        self._store.data["alerts_suppressed"] = int(value)
        self._store.save()

    @property
    def monthly_total(self) -> int:
        self._store.roll_month_if_needed(self._current_now().strftime("%Y-%m"))
        return self.messages_sent + self.photos_sent + self.files_sent

    def _current_now(self) -> datetime:
        if self._now_fn is not None:
            return self._now_fn()
        try:
            tz = ZoneInfo(self._schedule.timezone)
        except ZoneInfoNotFoundError:
            tz = ZoneInfo("UTC")
        return datetime.now(tz)

    def set_arm_mode(self, mode: str) -> str:
        """Set security arm mode to 'armed', 'disarmed', or 'auto'."""
        cleaned = mode.strip().lower()
        if cleaned not in ("armed", "disarmed", "auto"):
            raise ValueError(f"Unsupported arm mode: '{mode}'")
        self._store.data["arm_mode"] = cleaned
        self._store.save()
        return cleaned

    @property
    def arm_mode(self) -> str:
        return str(self._store.data.get("arm_mode") or "auto")

    def is_armed(self) -> tuple[bool, str]:
        """Return (armed, mode_description)."""
        mode = self.arm_mode
        if mode == "armed":
            return True, "armed (thủ công)"
        if mode == "disarmed":
            return False, "disarmed (thủ công)"
        if not self._schedule.enabled:
            return True, "auto (luôn bật)"
        now = self._current_now()
        active = is_within_schedule(
            now, self._schedule.active_start, self._schedule.active_end
        )
        window = f"{self._schedule.active_start}-{self._schedule.active_end}"
        return active, f"auto ({'trong' if active else 'ngoài'} khung {window})"

    def record_sent(self, kind: str) -> None:
        """Increment persistent monthly counter for message/photo/file."""
        self._store.roll_month_if_needed(self._current_now().strftime("%Y-%m"))
        key = {
            "message": "messages_sent",
            "photo": "photos_sent",
            "file": "files_sent",
        }.get(kind)
        if not key:
            return
        self._store.data[key] = int(self._store.data.get(key, 0)) + 1
        self._store.save()

    def quota_usage_pct(self) -> float:
        """Return percentage of monthly_limit consumed (0 if unlimited)."""
        limit = int(self._quota.monthly_limit or 0)
        if limit <= 0:
            return 0.0
        return (self.monthly_total / limit) * 100.0

    def should_emit_quota_warning(self) -> bool:
        """Return True once when usage crosses warn_threshold_pct."""
        limit = int(self._quota.monthly_limit or 0)
        if limit <= 0:
            return False
        self._store.roll_month_if_needed(self._current_now().strftime("%Y-%m"))
        if self._store.data.get("warned_80"):
            return False
        if self.quota_usage_pct() >= self._quota.warn_threshold_pct:
            self._store.data["warned_80"] = True
            self._store.save()
            return True
        return False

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
        level: str = "warning",
        cooldown_override: int | None = None,
        bypass_mute: bool = False,
        bypass_schedule: bool = False,
    ) -> tuple[bool, str, float]:
        """Check schedule, mute, quota guard, and per-camera cooldown.

        Returns (allowed, reason, remaining_seconds).
        Reason: 'ok' | 'disarmed' | 'muted' | 'quota_exceeded' | 'economy_mode' | 'cooldown'.
        """
        chat_key = str(chat_id)
        cam_key = camera_id.lower()
        lvl = (level or "warning").strip().lower()
        is_critical = lvl == "critical"

        if not bypass_schedule:
            armed, _ = self.is_armed()
            if not armed:
                self.alerts_suppressed = self.alerts_suppressed + 1
                return False, "disarmed", 0.0

        if not bypass_mute:
            mute_rem = self.muted_remaining(chat_key)
            if mute_rem > 0:
                self.alerts_suppressed = self.alerts_suppressed + 1
                return False, "muted", mute_rem

        usage_pct = self.quota_usage_pct()
        if self._quota.monthly_limit > 0:
            if usage_pct >= 100.0 and not is_critical:
                self.alerts_suppressed = self.alerts_suppressed + 1
                return False, "quota_exceeded", 0.0
            if usage_pct >= self._quota.economy_threshold_pct and not is_critical:
                self.alerts_suppressed = self.alerts_suppressed + 1
                return False, "economy_mode", 0.0

        cd = self.cooldown_for(cam_key, cooldown_override)
        if (
            self._quota.monthly_limit > 0
            and usage_pct >= self._quota.economy_threshold_pct
        ):
            cd = cd * 2

        now = self._clock()
        if cd > 0:
            last = self._last_sent.get((chat_key, cam_key))
            if last is not None and (now - last) < cd:
                rem = max(0.0, cd - (now - last))
                self.alerts_suppressed = self.alerts_suppressed + 1
                return False, "cooldown", rem

        self._last_sent[(chat_key, cam_key)] = now
        return True, "ok", 0.0

    def snapshot_stats(self) -> dict[str, int | float | str]:
        """Return runtime and persistent monthly counters for /health and /status."""
        armed, arm_desc = self.is_armed()
        return {
            "month": str(self._store.data.get("month") or ""),
            "uptime_seconds": max(0, int(time.time() - self.started_at)),
            "messages_sent": self.messages_sent,
            "photos_sent": self.photos_sent,
            "files_sent": self.files_sent,
            "monthly_total": self.monthly_total,
            "monthly_limit": int(self._quota.monthly_limit or 0),
            "quota_usage_pct": round(self.quota_usage_pct(), 1),
            "alerts_suppressed": self.alerts_suppressed,
            "armed": armed,
            "arm_mode": self.arm_mode,
            "arm_desc": arm_desc,
        }
