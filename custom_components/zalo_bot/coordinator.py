"""Shared per-bot coordinator handling polling, webhooks, and camera commands."""

from __future__ import annotations

import asyncio
from collections import deque
import hmac
import logging
from typing import Any

from aiohttp import web
from homeassistant.components import webhook as ha_webhook
from homeassistant.components.camera import async_get_image
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .api import (
    ZaloBotApiClient,
    ZaloBotApiError,
    ZaloBotAuthError,
    ZaloBotError,
    normalize_updates,
    parse_incoming_message,
)
from .const import (
    CONF_CHAT_ID,
    CONF_ENABLE_CAMERA_COMMANDS,
    CONF_ENABLE_POLLING,
    CONF_MODE,
    CONF_WEBHOOK_SECRET,
    CONF_WEBHOOK_URL,
    DEFAULT_POLL_TIMEOUT,
    DOMAIN,
    EVENT_ZALO_BOT_MESSAGE,
    MODE_POLLING,
    MODE_WEBHOOK,
    WEBHOOK_SECRET_HEADER,
)
from .cooldown import CooldownManager

_LOGGER = logging.getLogger(__name__)


def _entry_opt(entry: ConfigEntry, key: str, default: Any = None) -> Any:
    return entry.options.get(key, entry.data.get(key, default))


def _entry_mode(entry: ConfigEntry) -> str:
    mode = _entry_opt(entry, CONF_MODE)
    if mode in (MODE_POLLING, MODE_WEBHOOK):
        return mode
    return MODE_POLLING


class ZaloBotCoordinator:
    """Manage a single inbound transport (polling or webhook) per bot_id."""

    def __init__(
        self,
        hass: HomeAssistant,
        bot_id: str,
        client: ZaloBotApiClient,
    ) -> None:
        self.hass = hass
        self.bot_id = bot_id
        self.client = client
        self.bot_name: str = ""
        self.entries: dict[str, ConfigEntry] = {}
        self.cooldowns = CooldownManager()
        self.poll_task: asyncio.Task[None] | None = None
        self.webhook_id: str | None = None
        self._active_mode: str | None = None
        self._active_webhook_secret: str = ""
        self._seen_ids: deque[str] = deque(maxlen=500)
        self._bg_tasks: set[asyncio.Task[None]] = set()

    def get_entry_chat_id(self, entry: ConfigEntry) -> str:
        """Return effective chat_id for an attached config entry."""
        return str(_entry_opt(entry, CONF_CHAT_ID, ""))

    async def async_ensure_bot_info(self) -> None:
        """Lazily fetch bot display name for accurate @Bot Name parsing."""
        if self.bot_name:
            return
        try:
            info = await self.client.get_me()
            self.bot_name = str(
                info.get("account_name")
                or info.get("display_name")
                or info.get("name")
                or ""
            )
        except ZaloBotError as err:
            _LOGGER.debug("Could not fetch getMe for bot %s: %s", self.bot_id, err)

    async def async_attach_entry(self, entry: ConfigEntry) -> None:
        """Attach a config entry and synchronize the single bot listener."""
        self.entries[entry.entry_id] = entry
        await self.async_ensure_bot_info()
        await self.async_reconfigure()

    async def async_detach_entry(self, entry_id: str) -> bool:
        """Detach a config entry; return True if coordinator has no entries left."""
        self.entries.pop(entry_id, None)
        if not self.entries:
            await self.async_shutdown()
            return True
        await self.async_reconfigure()
        return False

    async def async_shutdown(self) -> None:
        """Stop polling and unregister local webhook handler.

        Intentionally does NOT call deleteWebhook on Zalo's server so restarts
        and reloads do not lose incoming events during downtime.
        """
        self._stop_polling()
        self._unregister_local_webhook()
        for task in list(self._bg_tasks):
            task.cancel()
        self._bg_tasks.clear()
        self._active_mode = None

    def _desired_transport(self) -> tuple[str | None, str, str]:
        """Determine (mode, webhook_url, webhook_secret) across attached entries."""
        for entry in self.entries.values():
            if _entry_mode(entry) == MODE_WEBHOOK:
                url = str(_entry_opt(entry, CONF_WEBHOOK_URL, "")).strip()
                secret = str(_entry_opt(entry, CONF_WEBHOOK_SECRET, "")).strip()
                return MODE_WEBHOOK, url, secret

        any_polling = any(
            bool(_entry_opt(entry, CONF_ENABLE_POLLING, True))
            for entry in self.entries.values()
        )
        if any_polling:
            return MODE_POLLING, "", ""
        return None, "", ""

    async def async_reconfigure(self) -> None:
        """Ensure exactly one polling loop or webhook route is active."""
        desired_mode, webhook_url, webhook_secret = self._desired_transport()

        if desired_mode == MODE_WEBHOOK:
            self._stop_polling()
            self._active_webhook_secret = webhook_secret
            if self.webhook_id is None:
                self._register_local_webhook()
            if webhook_url and webhook_secret and self._active_mode != MODE_WEBHOOK:
                try:
                    await self.client.set_webhook(webhook_url, webhook_secret)
                except ZaloBotError as err:
                    _LOGGER.warning(
                        "Failed to register Zalo webhook for bot %s: %s",
                        self.bot_id,
                        err,
                    )
            self._active_mode = MODE_WEBHOOK
            return

        self._unregister_local_webhook()
        self._active_webhook_secret = ""

        if desired_mode == MODE_POLLING:
            if self.poll_task is None or self.poll_task.done():
                first_entry = next(iter(self.entries.values()))
                self.poll_task = first_entry.async_create_background_task(
                    self.hass,
                    self._poll_updates_loop(),
                    name=f"zalo_bot_polling_{self.bot_id}",
                )
            self._active_mode = MODE_POLLING
            return

        self._stop_polling()
        self._active_mode = None

    def _stop_polling(self) -> None:
        if self.poll_task is not None:
            if not self.poll_task.done():
                self.poll_task.cancel()
            self.poll_task = None

    def _register_local_webhook(self) -> None:
        webhook_id = f"zalo_bot_{self.bot_id}"
        ha_webhook.async_register(
            self.hass,
            DOMAIN,
            f"Zalo Bot ({self.bot_id})",
            webhook_id,
            self.async_handle_webhook,
        )
        self.webhook_id = webhook_id

    def _unregister_local_webhook(self) -> None:
        if self.webhook_id is not None:
            ha_webhook.async_unregister(self.hass, self.webhook_id)
            self.webhook_id = None

    async def async_handle_webhook(
        self,
        hass: HomeAssistant,  # noqa: ARG002
        webhook_id: str,  # noqa: ARG002
        request: web.Request,
    ) -> web.Response:
        """Handle incoming webhook POST from Zalo Bot Platform."""
        provided_secret = request.headers.get(WEBHOOK_SECRET_HEADER, "")
        expected_secret = self._active_webhook_secret
        if not expected_secret or not hmac.compare_digest(
            provided_secret, expected_secret
        ):
            _LOGGER.warning(
                "Rejected Zalo Bot webhook for bot %s: invalid or missing %s",
                self.bot_id,
                WEBHOOK_SECRET_HEADER,
            )
            return web.json_response(
                {"ok": False, "error": "forbidden"}, status=403
            )

        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            return web.json_response(
                {"ok": False, "error": "invalid_json"}, status=400
            )

        if not isinstance(payload, dict):
            return web.json_response(
                {"ok": False, "error": "invalid_payload"}, status=400
            )

        task = self.hass.async_create_task(self.async_handle_raw_update(payload))
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return web.json_response({"ok": True})

    async def _poll_updates_loop(self) -> None:
        """Continuously long-poll Zalo Bot Platform for this bot_id."""
        offset: int | None = None
        while True:
            try:
                result = await self.client.get_updates(
                    timeout=DEFAULT_POLL_TIMEOUT, offset=offset
                )
                for item in normalize_updates(result):
                    update_id = item.get("update_id")
                    if isinstance(update_id, int):
                        offset = update_id + 1
                    await self.async_handle_raw_update(item)
            except asyncio.CancelledError:
                raise
            except ZaloBotAuthError as err:
                _LOGGER.error(
                    "Stopping Zalo Bot polling for %s due to auth error: %s",
                    self.bot_id,
                    err,
                )
                break
            except ZaloBotApiError as err:
                if err.error_code == 409 or "webhook" in str(err).lower():
                    _LOGGER.warning(
                        "Stopping Zalo Bot polling for %s because a webhook is active: %s",
                        self.bot_id,
                        err,
                    )
                    break
                _LOGGER.debug(
                    "Zalo Bot polling API error for %s: %s", self.bot_id, err
                )
                await asyncio.sleep(5)
            except ZaloBotError as err:
                _LOGGER.debug(
                    "Zalo Bot polling connection error for %s: %s", self.bot_id, err
                )
                await asyncio.sleep(5)
            except Exception:  # noqa: BLE001
                _LOGGER.exception(
                    "Unexpected error in Zalo Bot polling loop for %s", self.bot_id
                )
                await asyncio.sleep(5)

    async def async_handle_raw_update(self, item: dict[str, Any]) -> None:
        """Deduplicate, parse, fire HA event, and run optional camera commands."""
        parsed = parse_incoming_message(item, bot_name=self.bot_name or None)
        if not parsed:
            return

        dedup_key = parsed["message_id"] or (
            f"{parsed['chat_id']}:{parsed.get('date') or ''}:{parsed['text']}"
        )
        if dedup_key in self._seen_ids:
            return
        self._seen_ids.append(dedup_key)

        matching_entries = [
            entry
            for entry in self.entries.values()
            if self.get_entry_chat_id(entry) == parsed["chat_id"]
        ]
        matching_entry_ids = [entry.entry_id for entry in matching_entries]

        event_payload = {
            "bot_id": self.bot_id,
            "config_entry_id": matching_entry_ids[0] if matching_entry_ids else None,
            "matching_entry_ids": matching_entry_ids,
            **parsed,
        }
        self.hass.bus.async_fire(EVENT_ZALO_BOT_MESSAGE, event_payload)

        if parsed["command"] and any(
            bool(_entry_opt(entry, CONF_ENABLE_CAMERA_COMMANDS, False))
            for entry in matching_entries
        ):
            await self._handle_camera_command(parsed)

    async def _handle_camera_command(self, parsed: dict[str, Any]) -> None:
        """Respond to built-in Home Assistant camera commands inside Zalo Groups."""
        chat_id = parsed["chat_id"]
        command = parsed["command"]
        args = parsed["args"].strip()

        if command == "/id":
            await self.client.send_message(
                chat_id,
                f"Chat ID: {chat_id}\nLoại: {parsed['chat_type'] or 'UNKNOWN'}",
            )
            return

        if command == "/help":
            await self.client.send_message(
                chat_id,
                "Lệnh Camera Home Assistant:\n"
                "/cams - Liệt kê camera đang có\n"
                "/snap [entity_id] - Chụp ảnh camera (hoặc camera đầu tiên)\n"
                "/cam [entity_id] - Giống /snap\n"
                "/id - Xem Chat ID nhóm\n"
                "/help - Xem hướng dẫn",
            )
            return

        cameras = self.hass.states.async_all("camera")
        if command == "/cams":
            if not cameras:
                await self.client.send_message(
                    chat_id, "Không tìm thấy camera.* nào trong Home Assistant."
                )
                return
            lines = ["Danh sách Camera Home Assistant:"]
            for state in cameras:
                friendly = state.attributes.get("friendly_name", state.entity_id)
                lines.append(f"- {state.entity_id} ({friendly}) [{state.state}]")
            await self.client.send_message(chat_id, "\n".join(lines))
            return

        if command in ("/snap", "/cam"):
            if not cameras:
                await self.client.send_message(
                    chat_id, "Không tìm thấy camera.* nào trong Home Assistant."
                )
                return

            target_id = self._resolve_camera_entity_id(cameras, args)
            if not target_id:
                await self.client.send_message(
                    chat_id,
                    f"Không tìm thấy camera '{args}'. Dùng /cams để xem danh sách.",
                )
                return

            await self.client.try_send_chat_action(chat_id, "typing")
            try:
                image = await async_get_image(self.hass, target_id, timeout=15)
                filename = f"{target_id.replace('.', '_')}.jpg"
                await self.client.send_photo(
                    chat_id,
                    photo_bytes=image.content,
                    filename=filename,
                    caption=f"Snapshot: {target_id}",
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Failed to capture HA camera %s: %s", target_id, err)
                await self.client.send_message(
                    chat_id, f"Lỗi chụp camera {target_id}: {err}"
                )

    @staticmethod
    def _resolve_camera_entity_id(cameras: list[Any], query: str) -> str | None:
        if not query:
            return str(cameras[0].entity_id)
        lowered = query.lower()
        for state in cameras:
            entity_id = str(state.entity_id)
            if entity_id.lower() == lowered:
                return entity_id
        if not lowered.startswith("camera."):
            prefixed = f"camera.{lowered}"
            for state in cameras:
                entity_id = str(state.entity_id)
                if entity_id.lower() == prefixed:
                    return entity_id
        for state in cameras:
            friendly = str(state.attributes.get("friendly_name", "")).lower()
            if friendly and lowered in friendly:
                return str(state.entity_id)
        return None
