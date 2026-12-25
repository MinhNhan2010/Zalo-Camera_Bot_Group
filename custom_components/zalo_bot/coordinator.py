"""Shared per-bot coordinator handling polling, webhooks, stats, and camera commands."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from datetime import datetime
import hmac
import logging
from typing import Any

from aiohttp import web
from homeassistant.components import webhook as ha_webhook
from homeassistant.components.camera import async_get_image
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import (
    ZaloBotApiClient,
    ZaloBotApiError,
    ZaloBotAuthError,
    ZaloBotError,
    detect_image_mime,
    normalize_updates,
    parse_incoming_message,
)
from .collage import compose_collage
from .const import (
    CONF_CHAT_ID,
    CONF_ENABLE_CAMERA_COMMANDS,
    CONF_ENABLE_POLLING,
    CONF_MODE,
    CONF_VISION_API_KEY,
    CONF_VISION_BASE_URL,
    CONF_VISION_MODEL,
    CONF_WEBHOOK_SECRET,
    CONF_WEBHOOK_URL,
    DEFAULT_POLL_TIMEOUT,
    DEFAULT_VISION_BASE_URL,
    DEFAULT_VISION_MODEL,
    DOMAIN,
    EVENT_ZALO_BOT_MESSAGE,
    MODE_POLLING,
    MODE_WEBHOOK,
    WEBHOOK_SECRET_HEADER,
)
from .cooldown import CooldownManager
from .vision import VisionAnalyzer, VisionError

_LOGGER = logging.getLogger(__name__)


def _entry_opt(entry: ConfigEntry, key: str, default: Any = None) -> Any:
    return entry.options.get(key, entry.data.get(key, default))


def _entry_mode(entry: ConfigEntry) -> str:
    mode = _entry_opt(entry, CONF_MODE)
    if mode in (MODE_POLLING, MODE_WEBHOOK):
        return mode
    return MODE_POLLING


def _current_month() -> str:
    return datetime.now().strftime("%Y-%m")


class ZaloBotCoordinator:
    """Manage a single inbound transport, monthly quota stats, and commands per bot_id."""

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

        self.stats_month: str = _current_month()
        self.messages_sent: int = 0
        self.photos_sent: int = 0
        self.files_sent: int = 0
        self._stats_listeners: list[Callable[[], None]] = []
        self._store: Any = self._init_store()
        self._stats_loaded: bool = False

    def _init_store(self) -> Any:
        try:
            from homeassistant.helpers.storage import Store

            return Store(self.hass, 1, f"{DOMAIN}_{self.bot_id}_stats")
        except Exception:  # noqa: BLE001
            return None

    @property
    def monthly_sent_total(self) -> int:
        self._roll_month_if_needed()
        return self.messages_sent + self.photos_sent + self.files_sent

    def add_stats_listener(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Subscribe to monthly counter updates."""
        self._stats_listeners.append(callback)

        def _unsub() -> None:
            if callback in self._stats_listeners:
                self._stats_listeners.remove(callback)

        return _unsub

    def _roll_month_if_needed(self) -> None:
        now_month = _current_month()
        if self.stats_month != now_month:
            self.stats_month = now_month
            self.messages_sent = 0
            self.photos_sent = 0
            self.files_sent = 0

    async def async_load_stats(self) -> None:
        """Load persisted monthly counters from HA Store once."""
        if self._stats_loaded or self._store is None:
            self._stats_loaded = True
            return
        self._stats_loaded = True
        try:
            data = await self._store.async_load()
            if isinstance(data, dict) and data.get("month") == _current_month():
                self.stats_month = data["month"]
                self.messages_sent = int(data.get("messages_sent", 0))
                self.photos_sent = int(data.get("photos_sent", 0))
                self.files_sent = int(data.get("files_sent", 0))
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Could not load HA stats store for %s: %s", self.bot_id, err)

    async def async_record_sent(self, kind: str) -> None:
        """Increment monthly send count, notify sensors, and persist via Store."""
        self._roll_month_if_needed()
        if kind == "message":
            self.messages_sent += 1
        elif kind == "photo":
            self.photos_sent += 1
        elif kind == "file":
            self.files_sent += 1

        for listener in list(self._stats_listeners):
            try:
                listener()
            except Exception:  # noqa: BLE001
                pass

        if self._store is not None:
            try:
                await self._store.async_save(
                    {
                        "month": self.stats_month,
                        "messages_sent": self.messages_sent,
                        "photos_sent": self.photos_sent,
                        "files_sent": self.files_sent,
                    }
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Could not persist HA stats for %s: %s", self.bot_id, err)

    def get_entry_chat_id(self, entry: ConfigEntry) -> str:
        """Return effective chat_id for an attached config entry."""
        return str(_entry_opt(entry, CONF_CHAT_ID, ""))

    def build_vision_analyzer(self, entry: ConfigEntry) -> VisionAnalyzer | None:
        """Build a VisionAnalyzer for an entry when vision_api_key is configured."""
        api_key = str(_entry_opt(entry, CONF_VISION_API_KEY, "")).strip()
        if not api_key:
            return None
        base_url = str(
            _entry_opt(entry, CONF_VISION_BASE_URL, DEFAULT_VISION_BASE_URL)
        ).strip()
        model = str(_entry_opt(entry, CONF_VISION_MODEL, DEFAULT_VISION_MODEL)).strip()
        session = async_get_clientsession(self.hass)
        return VisionAnalyzer(
            session,
            api_key=api_key,
            base_url=base_url or DEFAULT_VISION_BASE_URL,
            model=model or DEFAULT_VISION_MODEL,
        )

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
        await self.async_load_stats()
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
        """Stop polling and unregister local webhook handler."""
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
            return web.json_response({"ok": False, "error": "forbidden"}, status=403)

        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            return web.json_response({"ok": False, "error": "invalid_json"}, status=400)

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
                _LOGGER.debug("Zalo Bot polling API error for %s: %s", self.bot_id, err)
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

        cam_entries = [
            entry
            for entry in matching_entries
            if bool(_entry_opt(entry, CONF_ENABLE_CAMERA_COMMANDS, False))
        ]
        if parsed["command"] and cam_entries:
            await self._handle_camera_command(parsed, cam_entries[0])

    async def _handle_camera_command(
        self, parsed: dict[str, Any], entry: ConfigEntry
    ) -> None:
        """Respond to built-in Home Assistant camera commands inside Zalo Groups."""
        chat_id = parsed["chat_id"]
        command = parsed["command"]
        args = parsed["args"].strip()

        if command == "/id":
            await self.client.send_message(
                chat_id,
                f"Chat ID: {chat_id}\nLoại: {parsed['chat_type'] or 'UNKNOWN'}",
            )
            await self.async_record_sent("message")
            return

        if command == "/help":
            await self.client.send_message(
                chat_id,
                "Lệnh Camera Home Assistant (v2.1):\n"
                "/cams - Liệt kê camera đang có\n"
                "/snap [entity_id] - Chụp ảnh camera (hoặc camera đầu tiên)\n"
                "/cam [entity_id] - Giống /snap\n"
                "/all - Ghép ảnh lưới tất cả camera\n"
                "/hoi <camera> <câu hỏi> - Hỏi AI Vision (cần cấu hình API Key)\n"
                "/id - Xem Chat ID nhóm\n"
                "/help - Xem hướng dẫn",
            )
            await self.async_record_sent("message")
            return

        cameras = self.hass.states.async_all("camera")
        if command == "/cams":
            if not cameras:
                await self.client.send_message(
                    chat_id, "Không tìm thấy camera.* nào trong Home Assistant."
                )
                await self.async_record_sent("message")
                return
            lines = ["Danh sách Camera Home Assistant:"]
            for state in cameras:
                friendly = state.attributes.get("friendly_name", state.entity_id)
                lines.append(f"- {state.entity_id} ({friendly}) [{state.state}]")
            await self.client.send_message(chat_id, "\n".join(lines))
            await self.async_record_sent("message")
            return

        if command == "/all":
            if not cameras:
                await self.client.send_message(
                    chat_id, "Không tìm thấy camera.* nào trong Home Assistant."
                )
                await self.async_record_sent("message")
                return
            await self.client.try_send_chat_action(chat_id, "typing")
            tiles: list[tuple[str, bytes | None]] = []
            for state in cameras:
                label = str(state.attributes.get("friendly_name", state.entity_id))
                try:
                    img = await async_get_image(self.hass, state.entity_id, timeout=15)
                    tiles.append((label, img.content))
                except Exception:  # noqa: BLE001
                    tiles.append((label, None))
            ts = datetime.now().strftime("%H:%M:%S %d/%m/%Y")
            try:
                collage = await asyncio.to_thread(
                    compose_collage, tiles, timestamp_text=ts
                )
                await self.client.send_photo(
                    chat_id,
                    photo_bytes=collage,
                    filename="ha_cameras_collage.jpg",
                    caption=f"📸 Tổng quan {len(tiles)} camera Home Assistant\nThời gian: {ts}",
                )
                await self.async_record_sent("photo")
            except Exception as err:  # noqa: BLE001
                await self.client.send_message(
                    chat_id, f"Không thể ghép ảnh lưới camera: {err}"
                )
                await self.async_record_sent("message")
            return

        if command in ("/hoi", "/ask"):
            analyzer = self.build_vision_analyzer(entry)
            if analyzer is None:
                await self.client.send_message(
                    chat_id,
                    "Chưa cấu hình AI Vision API Key trong tùy chọn tích hợp Zalo Bot.",
                )
                await self.async_record_sent("message")
                return
            if not cameras or not args:
                await self.client.send_message(
                    chat_id, "Cú pháp: /hoi <camera> <câu hỏi>"
                )
                await self.async_record_sent("message")
                return
            parts = args.split(None, 1)
            target_id = self._resolve_camera_entity_id(cameras, parts[0])
            if target_id and len(parts) > 1:
                question = parts[1].strip()
            else:
                target_id = str(cameras[0].entity_id)
                question = args
            await self.client.try_send_chat_action(chat_id, "typing")
            try:
                image = await async_get_image(self.hass, target_id, timeout=15)
                mime, filename = detect_image_mime(
                    image.content, f"{target_id.replace('.', '_')}.jpg"
                )
                answer = await analyzer.ask_image(
                    image.content, mime, question, camera_name=target_id
                )
                await self.client.send_photo(
                    chat_id,
                    photo_bytes=image.content,
                    filename=filename,
                    caption=f"🤖 [{target_id}] {question}\n{answer}",
                )
                await self.async_record_sent("photo")
            except (VisionError, Exception) as err:  # noqa: BLE001
                await self.client.send_message(
                    chat_id, f"Lỗi /hoi camera {target_id}: {err}"
                )
                await self.async_record_sent("message")
            return

        if command in ("/snap", "/cam"):
            if not cameras:
                await self.client.send_message(
                    chat_id, "Không tìm thấy camera.* nào trong Home Assistant."
                )
                await self.async_record_sent("message")
                return

            target_id = self._resolve_camera_entity_id(cameras, args)
            if not target_id:
                await self.client.send_message(
                    chat_id,
                    f"Không tìm thấy camera '{args}'. Dùng /cams để xem danh sách.",
                )
                await self.async_record_sent("message")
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
                await self.async_record_sent("photo")
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Failed to capture HA camera %s: %s", target_id, err)
                await self.client.send_message(
                    chat_id, f"Lỗi chụp camera {target_id}: {err}"
                )
                await self.async_record_sent("message")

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
