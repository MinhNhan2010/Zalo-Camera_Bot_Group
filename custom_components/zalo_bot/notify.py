"""Notify platform for the Zalo Camera Bot integration."""

from __future__ import annotations

import html
from typing import Any

from homeassistant.components.notify import NotifyEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import ZaloBotApiClient, ZaloBotError
from .const import (
    CONF_CHAT_ID,
    CONF_NAME,
    CONF_PARSE_MODE,
    DATA_ENTRIES,
    DOMAIN,
    PARSE_MODE_HTML,
    PARSE_MODE_MARKDOWN,
    PARSE_MODE_NONE,
)


def format_notification_text(
    message: str, title: str | None = None, parse_mode: str | None = None
) -> str:
    """Combine optional title and message according to parse_mode."""
    if not title:
        return message
    if parse_mode == PARSE_MODE_MARKDOWN:
        return f"**{title}**\n{message}"
    if parse_mode == PARSE_MODE_HTML:
        return f"<b>{html.escape(title)}</b>\n{message}"
    return f"{title}\n{message}"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Zalo Bot notify entity from a config entry."""
    runtime = hass.data[DOMAIN][DATA_ENTRIES][entry.entry_id]
    async_add_entities([ZaloBotNotifyEntity(entry, runtime)])


class ZaloBotNotifyEntity(NotifyEntity):
    """Representation of a Zalo Bot notify entity."""

    _attr_has_entity_name = False

    def __init__(self, entry: ConfigEntry, runtime: dict[str, Any]) -> None:
        self._entry = entry
        self._runtime = runtime
        self._attr_unique_id = f"{entry.entry_id}_notify"
        self._attr_name = entry.data.get(CONF_NAME) or entry.title or "Zalo Bot"

    async def async_send_message(
        self, message: str, title: str | None = None
    ) -> None:
        """Send a notification message to the configured Zalo chat/group."""
        client: ZaloBotApiClient = self._runtime["client"]
        chat_id: str = self._entry.options.get(
            CONF_CHAT_ID, self._entry.data[CONF_CHAT_ID]
        )
        parse_mode: str = self._entry.options.get(
            CONF_PARSE_MODE,
            self._entry.data.get(CONF_PARSE_MODE, PARSE_MODE_NONE),
        )

        text = format_notification_text(message, title, parse_mode)
        try:
            await client.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode=parse_mode or None,
            )
            if (coordinator := self._runtime.get("coordinator")) is not None:
                await coordinator.async_record_sent("message")
        except ZaloBotError as err:
            raise HomeAssistantError(
                f"Failed to send Zalo Bot message: {err}"
            ) from err
