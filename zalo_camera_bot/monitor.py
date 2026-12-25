"""Background camera online/offline health monitor."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import logging

from .cameras import CameraAdapter, CameraRegistry, CapturedMedia

_LOGGER = logging.getLogger(__name__)

StatusChangeCallback = Callable[
    [CameraAdapter, bool, str, CapturedMedia | None], Awaitable[None]
]


@dataclass(slots=True)
class CameraHealthState:
    online: bool = True
    consecutive_failures: int = 0
    last_error: str = ""


class CameraHealthMonitor:
    """Periodically probe cameras and notify on ONLINE <-> OFFLINE transitions."""

    def __init__(
        self,
        registry: CameraRegistry,
        on_status_change: StatusChangeCallback,
        *,
        interval_seconds: int = 180,
        failure_threshold: int = 2,
    ) -> None:
        self._registry = registry
        self._on_status_change = on_status_change
        self.interval_seconds = max(10, int(interval_seconds))
        self.failure_threshold = max(1, int(failure_threshold))
        self.states: dict[str, CameraHealthState] = {}
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(
                self._run_loop(), name="zalo_camera_health_monitor"
            )

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def check_once(self) -> None:
        """Probe all enabled cameras once and trigger callbacks on transitions."""
        for adapter in self._registry.list_cameras():
            cam_id = adapter.config.id
            state = self.states.setdefault(cam_id, CameraHealthState())
            try:
                media = await adapter.capture_snapshot()
            except Exception as err:  # noqa: BLE001
                state.consecutive_failures += 1
                state.last_error = str(err)
                if state.online and state.consecutive_failures >= self.failure_threshold:
                    state.online = False
                    _LOGGER.warning("Camera '%s' went OFFLINE: %s", cam_id, err)
                    await self._on_status_change(adapter, False, str(err), None)
            else:
                was_offline = not state.online
                state.consecutive_failures = 0
                state.last_error = ""
                state.online = True
                if was_offline:
                    _LOGGER.info("Camera '%s' is back ONLINE", cam_id)
                    await self._on_status_change(adapter, True, "", media)

    async def _run_loop(self) -> None:
        while True:
            try:
                await self.check_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error in CameraHealthMonitor")
            await asyncio.sleep(self.interval_seconds)

    def summary(self) -> dict[str, dict[str, object]]:
        """Return camera health summary for /status and /health."""
        out: dict[str, dict[str, object]] = {}
        for adapter in self._registry.list_cameras():
            st = self.states.get(adapter.config.id, CameraHealthState())
            out[adapter.config.id] = {
                "online": st.online,
                "consecutive_failures": st.consecutive_failures,
                "last_error": st.last_error,
            }
        return out
