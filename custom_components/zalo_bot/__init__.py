"""The Zalo Camera Bot integration for Home Assistant."""

from __future__ import annotations

import asyncio
from datetime import datetime
import logging
from typing import Any

import voluptuous as vol
from homeassistant.components.camera import async_get_image
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import (
    ZaloBotApiClient,
    ZaloBotError,
    detect_image_mime,
    extract_bot_id,
    extract_chat_id_from_update,
)
from .collage import compose_collage
from .const import (
    ATTR_ACTION,
    ATTR_ALERT_LEVEL,
    ATTR_CAMERA_ENTITY_ID,
    ATTR_CAMERA_ENTITY_IDS,
    ATTR_CAPTION,
    ATTR_CHAT_ID,
    ATTR_CONFIG_ENTRY_ID,
    ATTR_COOLDOWN_SECONDS,
    ATTR_FILE,
    ATTR_FILE_NAME,
    ATTR_FORCE_UPLOAD,
    ATTR_MESSAGE,
    ATTR_OFFSET,
    ATTR_PARSE_MODE,
    ATTR_PHOTO,
    ATTR_QUESTION,
    ATTR_SECRET_TOKEN,
    ATTR_SEND_CHAT_ACTION,
    ATTR_TIMEOUT,
    ATTR_TITLE,
    ATTR_URL,
    CONF_BOT_TOKEN,
    CONF_CHAT_ID,
    CONF_COOLDOWN_SECONDS,
    CONF_PARSE_MODE,
    DATA_COORDINATORS,
    DATA_ENTRIES,
    DOMAIN,
    PARSE_MODE_NONE,
    SERVICE_ASK_CAMERA,
    SERVICE_DELETE_WEBHOOK,
    SERVICE_GET_UPDATES,
    SERVICE_SEND_CAMERA_COLLAGE,
    SERVICE_SEND_CAMERA_SNAPSHOT,
    SERVICE_SEND_CHAT_ACTION,
    SERVICE_SEND_FILE,
    SERVICE_SEND_MESSAGE,
    SERVICE_SEND_PHOTO,
    SERVICE_SET_WEBHOOK,
    VALID_ALERT_LEVELS,
    VALID_PARSE_MODES,
)
from .cooldown import build_alert_message
from .coordinator import ZaloBotCoordinator
from .notify import format_notification_text
from .vision import VisionError

_LOGGER = logging.getLogger(__name__)
PLATFORMS: list[Platform] = [Platform.NOTIFY, Platform.SWITCH, Platform.SENSOR]

SEND_MESSAGE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_MESSAGE): cv.string,
        vol.Optional(ATTR_TITLE): cv.string,
        vol.Optional(ATTR_CHAT_ID): cv.string,
        vol.Optional(ATTR_PARSE_MODE): vol.In(VALID_PARSE_MODES),
        vol.Optional(ATTR_ALERT_LEVEL): vol.In(VALID_ALERT_LEVELS),
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
    }
)

SEND_PHOTO_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_PHOTO): cv.string,
        vol.Optional(ATTR_CAPTION): cv.string,
        vol.Optional(ATTR_CHAT_ID): cv.string,
        vol.Optional(ATTR_FORCE_UPLOAD, default=False): bool,
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
    }
)

SEND_FILE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_FILE): cv.string,
        vol.Optional(ATTR_FILE_NAME): cv.string,
        vol.Optional(ATTR_CAPTION): cv.string,
        vol.Optional(ATTR_CHAT_ID): cv.string,
        vol.Optional(ATTR_FORCE_UPLOAD, default=False): bool,
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
    }
)

SEND_CAMERA_SNAPSHOT_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CAMERA_ENTITY_ID): cv.string,
        vol.Optional(ATTR_CAPTION): cv.string,
        vol.Optional(ATTR_CHAT_ID): cv.string,
        vol.Optional(ATTR_COOLDOWN_SECONDS): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=3600)
        ),
        vol.Optional(ATTR_SEND_CHAT_ACTION, default=True): bool,
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
    }
)

SEND_CAMERA_COLLAGE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CAMERA_ENTITY_IDS): list,
        vol.Optional(ATTR_CAPTION): cv.string,
        vol.Optional(ATTR_CHAT_ID): cv.string,
        vol.Optional(ATTR_SEND_CHAT_ACTION, default=True): bool,
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
    }
)

ASK_CAMERA_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CAMERA_ENTITY_ID): cv.string,
        vol.Required(ATTR_QUESTION): cv.string,
        vol.Optional(ATTR_CHAT_ID): cv.string,
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
    }
)

SEND_CHAT_ACTION_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ACTION, default="typing"): cv.string,
        vol.Optional(ATTR_CHAT_ID): cv.string,
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
    }
)

GET_UPDATES_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_TIMEOUT, default=5): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=30)
        ),
        vol.Optional(ATTR_OFFSET): vol.Coerce(int),
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
    }
)

SET_WEBHOOK_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_URL): cv.string,
        vol.Required(ATTR_SECRET_TOKEN): cv.string,
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
    }
)

DELETE_WEBHOOK_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
    }
)


def _domain_store(hass: HomeAssistant) -> dict[str, dict[str, Any]]:
    store = hass.data.setdefault(DOMAIN, {})
    store.setdefault(DATA_COORDINATORS, {})
    store.setdefault(DATA_ENTRIES, {})
    return store


def _resolve_runtime(
    hass: HomeAssistant, config_entry_id: str | None = None
) -> dict[str, Any]:
    entries: dict[str, dict[str, Any]] = hass.data.get(DOMAIN, {}).get(
        DATA_ENTRIES, {}
    )
    if not entries:
        raise ServiceValidationError("No Zalo Bot integration is configured.")

    if config_entry_id:
        if config_entry_id not in entries:
            raise ServiceValidationError(
                f"Zalo Bot config entry '{config_entry_id}' not found."
            )
        return entries[config_entry_id]

    return next(iter(entries.values()))


def _assert_allowed_local_path(hass: HomeAssistant, source: str) -> None:
    if source.startswith(("http://", "https://")):
        return
    if not hass.config.is_allowed_path(source):
        raise ServiceValidationError(
            f"Local path '{source}' is not in Home Assistant allowlist_external_dirs."
        )


def _async_register_services(hass: HomeAssistant) -> None:
    """Register domain services if not already registered."""

    async def handle_send_message(call: ServiceCall) -> None:
        runtime = _resolve_runtime(hass, call.data.get(ATTR_CONFIG_ENTRY_ID))
        entry: ConfigEntry = runtime["entry"]
        client: ZaloBotApiClient = runtime["client"]
        coordinator: ZaloBotCoordinator = runtime["coordinator"]

        chat_id = call.data.get(ATTR_CHAT_ID) or entry.options.get(
            CONF_CHAT_ID, entry.data[CONF_CHAT_ID]
        )
        alert_level = call.data.get(ATTR_ALERT_LEVEL) or ""
        text_styles = None

        if alert_level:
            text, text_styles = build_alert_message(
                call.data.get(ATTR_TITLE),
                call.data[ATTR_MESSAGE],
                alert_level,
            )
            parse_mode = None
        else:
            if ATTR_PARSE_MODE in call.data:
                parse_mode = call.data[ATTR_PARSE_MODE]
            else:
                parse_mode = entry.options.get(
                    CONF_PARSE_MODE,
                    entry.data.get(CONF_PARSE_MODE, PARSE_MODE_NONE),
                )
            text = format_notification_text(
                call.data[ATTR_MESSAGE],
                call.data.get(ATTR_TITLE),
                parse_mode,
            )
            parse_mode = parse_mode or None

        try:
            await client.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode=parse_mode,
                text_styles=text_styles,
            )
            await coordinator.async_record_sent("message")
        except ZaloBotError as err:
            raise HomeAssistantError(
                f"Failed to send Zalo Bot message: {err}"
            ) from err

    async def handle_send_photo(call: ServiceCall) -> None:
        runtime = _resolve_runtime(hass, call.data.get(ATTR_CONFIG_ENTRY_ID))
        entry: ConfigEntry = runtime["entry"]
        client: ZaloBotApiClient = runtime["client"]
        coordinator: ZaloBotCoordinator = runtime["coordinator"]
        photo = call.data[ATTR_PHOTO]

        _assert_allowed_local_path(hass, photo)

        chat_id = call.data.get(ATTR_CHAT_ID) or entry.options.get(
            CONF_CHAT_ID, entry.data[CONF_CHAT_ID]
        )
        try:
            await client.send_photo(
                chat_id=chat_id,
                photo=photo,
                caption=call.data.get(ATTR_CAPTION),
                force_upload=bool(call.data.get(ATTR_FORCE_UPLOAD, False)),
            )
            await coordinator.async_record_sent("photo")
        except ZaloBotError as err:
            raise HomeAssistantError(
                f"Failed to send Zalo Bot photo: {err}"
            ) from err

    async def handle_send_file(call: ServiceCall) -> None:
        runtime = _resolve_runtime(hass, call.data.get(ATTR_CONFIG_ENTRY_ID))
        entry: ConfigEntry = runtime["entry"]
        client: ZaloBotApiClient = runtime["client"]
        coordinator: ZaloBotCoordinator = runtime["coordinator"]
        file_source = call.data[ATTR_FILE]

        _assert_allowed_local_path(hass, file_source)

        chat_id = call.data.get(ATTR_CHAT_ID) or entry.options.get(
            CONF_CHAT_ID, entry.data[CONF_CHAT_ID]
        )
        try:
            await client.send_file(
                chat_id=chat_id,
                file_source=file_source,
                file_name=call.data.get(ATTR_FILE_NAME),
                caption=call.data.get(ATTR_CAPTION),
                force_upload=bool(call.data.get(ATTR_FORCE_UPLOAD, False)),
            )
            await coordinator.async_record_sent("file")
        except ZaloBotError as err:
            raise HomeAssistantError(
                f"Failed to send Zalo Bot file: {err}"
            ) from err

    async def handle_send_camera_snapshot(call: ServiceCall) -> ServiceResponse:
        runtime = _resolve_runtime(hass, call.data.get(ATTR_CONFIG_ENTRY_ID))
        entry: ConfigEntry = runtime["entry"]
        client: ZaloBotApiClient = runtime["client"]
        coordinator: ZaloBotCoordinator = runtime["coordinator"]

        if not runtime.get("alerts_enabled", True):
            return {"sent": False, "suppressed": True, "reason": "alerts_disabled"}

        entity_id = call.data[ATTR_CAMERA_ENTITY_ID]
        chat_id = call.data.get(ATTR_CHAT_ID) or entry.options.get(
            CONF_CHAT_ID, entry.data[CONF_CHAT_ID]
        )
        default_cooldown = int(
            entry.options.get(
                CONF_COOLDOWN_SECONDS,
                entry.data.get(CONF_COOLDOWN_SECONDS, 0),
            )
        )
        cooldown = (
            int(call.data[ATTR_COOLDOWN_SECONDS])
            if ATTR_COOLDOWN_SECONDS in call.data
            else default_cooldown
        )

        allowed, remaining = coordinator.cooldowns.check_and_mark(
            ("camera", str(chat_id), str(entity_id)), cooldown
        )
        if not allowed:
            _LOGGER.debug(
                "Suppressed snapshot for %s to %s (cooldown %.1fs remaining)",
                entity_id,
                chat_id,
                remaining,
            )
            return {
                "sent": False,
                "suppressed": True,
                "reason": "cooldown",
                "remaining_seconds": round(remaining, 1),
            }

        if call.data.get(ATTR_SEND_CHAT_ACTION, True):
            await client.try_send_chat_action(chat_id, "typing")

        try:
            image = await async_get_image(hass, entity_id, timeout=15)
            result = await client.send_photo(
                chat_id=chat_id,
                photo_bytes=image.content,
                filename=f"{entity_id.replace('.', '_')}.jpg",
                caption=call.data.get(ATTR_CAPTION),
            )
            await coordinator.async_record_sent("photo")
        except Exception as err:  # noqa: BLE001
            raise HomeAssistantError(
                f"Failed to send camera snapshot from {entity_id}: {err}"
            ) from err

        return {"sent": True, "suppressed": False, "result": result}

    async def handle_send_camera_collage(call: ServiceCall) -> ServiceResponse:
        runtime = _resolve_runtime(hass, call.data.get(ATTR_CONFIG_ENTRY_ID))
        entry: ConfigEntry = runtime["entry"]
        client: ZaloBotApiClient = runtime["client"]
        coordinator: ZaloBotCoordinator = runtime["coordinator"]

        if not runtime.get("alerts_enabled", True):
            return {"sent": False, "suppressed": True, "reason": "alerts_disabled"}

        raw_ids = call.data[ATTR_CAMERA_ENTITY_IDS]
        entity_ids = [str(eid).strip() for eid in raw_ids if str(eid).strip()]
        if not entity_ids:
            raise ServiceValidationError("entity_ids must contain at least one camera.")

        chat_id = call.data.get(ATTR_CHAT_ID) or entry.options.get(
            CONF_CHAT_ID, entry.data[CONF_CHAT_ID]
        )
        if call.data.get(ATTR_SEND_CHAT_ACTION, True):
            await client.try_send_chat_action(chat_id, "typing")

        tiles: list[tuple[str, bytes | None]] = []
        for eid in entity_ids:
            try:
                image = await async_get_image(hass, eid, timeout=15)
                tiles.append((eid, image.content))
            except Exception:  # noqa: BLE001
                tiles.append((eid, None))

        ts = datetime.now().strftime("%H:%M:%S %d/%m/%Y")
        try:
            collage_bytes = await asyncio.to_thread(
                compose_collage, tiles, timestamp_text=ts
            )
            caption = call.data.get(ATTR_CAPTION) or f"📸 Tổng quan {len(tiles)} camera\nThời gian: {ts}"
            result = await client.send_photo(
                chat_id=chat_id,
                photo_bytes=collage_bytes,
                filename="camera_collage.jpg",
                caption=caption,
            )
            await coordinator.async_record_sent("photo")
        except Exception as err:  # noqa: BLE001
            raise HomeAssistantError(
                f"Failed to send camera collage: {err}"
            ) from err

        return {"sent": True, "result": result}

    async def handle_ask_camera(call: ServiceCall) -> ServiceResponse:
        runtime = _resolve_runtime(hass, call.data.get(ATTR_CONFIG_ENTRY_ID))
        entry: ConfigEntry = runtime["entry"]
        client: ZaloBotApiClient = runtime["client"]
        coordinator: ZaloBotCoordinator = runtime["coordinator"]

        analyzer = coordinator.build_vision_analyzer(entry)
        if analyzer is None:
            raise ServiceValidationError(
                "AI Vision API Key is not configured in Zalo Bot integration options."
            )

        entity_id = call.data[ATTR_CAMERA_ENTITY_ID]
        question = call.data[ATTR_QUESTION]
        chat_id = call.data.get(ATTR_CHAT_ID) or entry.options.get(
            CONF_CHAT_ID, entry.data[CONF_CHAT_ID]
        )

        await client.try_send_chat_action(chat_id, "typing")
        try:
            image = await async_get_image(hass, entity_id, timeout=15)
            mime, filename = detect_image_mime(
                image.content, f"{entity_id.replace('.', '_')}.jpg"
            )
            answer = await analyzer.ask_image(
                image.content, mime, question, camera_name=entity_id
            )
            result = await client.send_photo(
                chat_id=chat_id,
                photo_bytes=image.content,
                filename=filename,
                caption=f"🤖 [{entity_id}] {question}\n{answer}",
            )
            await coordinator.async_record_sent("photo")
        except (VisionError, Exception) as err:  # noqa: BLE001
            raise HomeAssistantError(
                f"Failed to ask AI about camera {entity_id}: {err}"
            ) from err

        return {"sent": True, "answer": answer, "result": result}

    async def handle_send_chat_action(call: ServiceCall) -> None:
        runtime = _resolve_runtime(hass, call.data.get(ATTR_CONFIG_ENTRY_ID))
        entry: ConfigEntry = runtime["entry"]
        client: ZaloBotApiClient = runtime["client"]
        chat_id = call.data.get(ATTR_CHAT_ID) or entry.options.get(
            CONF_CHAT_ID, entry.data[CONF_CHAT_ID]
        )
        try:
            await client.send_chat_action(
                chat_id=chat_id,
                action=call.data.get(ATTR_ACTION, "typing"),
            )
        except ZaloBotError as err:
            raise HomeAssistantError(
                f"Failed to send Zalo Bot chat action: {err}"
            ) from err

    async def handle_get_updates(call: ServiceCall) -> ServiceResponse:
        runtime = _resolve_runtime(hass, call.data.get(ATTR_CONFIG_ENTRY_ID))
        client: ZaloBotApiClient = runtime["client"]
        try:
            updates = await client.get_updates(
                timeout=call.data[ATTR_TIMEOUT],
                offset=call.data.get(ATTR_OFFSET),
            )
        except ZaloBotError as err:
            raise HomeAssistantError(
                f"Failed to get Zalo Bot updates: {err}"
            ) from err
        return {
            "updates": updates,
            "detected_chat_id": extract_chat_id_from_update(updates),
        }

    async def handle_set_webhook(call: ServiceCall) -> ServiceResponse:
        runtime = _resolve_runtime(hass, call.data.get(ATTR_CONFIG_ENTRY_ID))
        client: ZaloBotApiClient = runtime["client"]
        try:
            result = await client.set_webhook(
                url=call.data[ATTR_URL],
                secret_token=call.data[ATTR_SECRET_TOKEN],
            )
        except ZaloBotError as err:
            raise HomeAssistantError(
                f"Failed to set Zalo Bot webhook: {err}"
            ) from err
        return {"result": result}

    async def handle_delete_webhook(call: ServiceCall) -> ServiceResponse:
        runtime = _resolve_runtime(hass, call.data.get(ATTR_CONFIG_ENTRY_ID))
        client: ZaloBotApiClient = runtime["client"]
        try:
            result = await client.delete_webhook()
        except ZaloBotError as err:
            raise HomeAssistantError(
                f"Failed to delete Zalo Bot webhook: {err}"
            ) from err
        return {"result": result}

    services = [
        (SERVICE_SEND_MESSAGE, handle_send_message, SEND_MESSAGE_SCHEMA, None),
        (SERVICE_SEND_PHOTO, handle_send_photo, SEND_PHOTO_SCHEMA, None),
        (SERVICE_SEND_FILE, handle_send_file, SEND_FILE_SCHEMA, None),
        (
            SERVICE_SEND_CAMERA_SNAPSHOT,
            handle_send_camera_snapshot,
            SEND_CAMERA_SNAPSHOT_SCHEMA,
            SupportsResponse.OPTIONAL,
        ),
        (
            SERVICE_SEND_CAMERA_COLLAGE,
            handle_send_camera_collage,
            SEND_CAMERA_COLLAGE_SCHEMA,
            SupportsResponse.OPTIONAL,
        ),
        (
            SERVICE_ASK_CAMERA,
            handle_ask_camera,
            ASK_CAMERA_SCHEMA,
            SupportsResponse.OPTIONAL,
        ),
        (SERVICE_SEND_CHAT_ACTION, handle_send_chat_action, SEND_CHAT_ACTION_SCHEMA, None),
        (
            SERVICE_GET_UPDATES,
            handle_get_updates,
            GET_UPDATES_SCHEMA,
            SupportsResponse.OPTIONAL,
        ),
        (
            SERVICE_SET_WEBHOOK,
            handle_set_webhook,
            SET_WEBHOOK_SCHEMA,
            SupportsResponse.OPTIONAL,
        ),
        (
            SERVICE_DELETE_WEBHOOK,
            handle_delete_webhook,
            DELETE_WEBHOOK_SCHEMA,
            SupportsResponse.OPTIONAL,
        ),
    ]
    for name, handler, schema, supports_response in services:
        if not hass.services.has_service(DOMAIN, name):
            kwargs: dict[str, Any] = {"schema": schema}
            if supports_response is not None:
                kwargs["supports_response"] = supports_response
            hass.services.async_register(DOMAIN, name, handler, **kwargs)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Zalo Camera Bot from a config entry."""
    store = _domain_store(hass)
    coordinators: dict[str, ZaloBotCoordinator] = store[DATA_COORDINATORS]
    entries: dict[str, dict[str, Any]] = store[DATA_ENTRIES]

    token = entry.data[CONF_BOT_TOKEN]
    bot_id = extract_bot_id(token)
    coordinator = coordinators.get(bot_id)
    if coordinator is None:
        session = async_get_clientsession(hass)
        client = ZaloBotApiClient(session, token)
        coordinator = ZaloBotCoordinator(hass, bot_id, client)
        coordinators[bot_id] = coordinator

    await coordinator.async_attach_entry(entry)

    entries[entry.entry_id] = {
        "entry": entry,
        "client": coordinator.client,
        "coordinator": coordinator,
        "alerts_enabled": True,
    }

    _async_register_services(hass)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload entry when options are updated."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry and tear down coordinator only when last entry leaves."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unload_ok:
        return False

    store = _domain_store(hass)
    runtime = store[DATA_ENTRIES].pop(entry.entry_id, None)
    if runtime:
        coordinator: ZaloBotCoordinator = runtime["coordinator"]
        is_empty = await coordinator.async_detach_entry(entry.entry_id)
        if is_empty:
            store[DATA_COORDINATORS].pop(coordinator.bot_id, None)

    if not store[DATA_ENTRIES]:
        for svc in (
            SERVICE_SEND_MESSAGE,
            SERVICE_SEND_PHOTO,
            SERVICE_SEND_FILE,
            SERVICE_SEND_CAMERA_SNAPSHOT,
            SERVICE_SEND_CAMERA_COLLAGE,
            SERVICE_ASK_CAMERA,
            SERVICE_SEND_CHAT_ACTION,
            SERVICE_GET_UPDATES,
            SERVICE_SET_WEBHOOK,
            SERVICE_DELETE_WEBHOOK,
        ):
            hass.services.async_remove(DOMAIN, svc)

    return True
