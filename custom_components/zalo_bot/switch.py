"""Switch platform to toggle Zalo camera alerts directly from the HA Dashboard."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_NAME, DATA_ENTRIES, DOMAIN


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Zalo Bot alerts switch from a config entry."""
    runtime = hass.data[DOMAIN][DATA_ENTRIES][entry.entry_id]
    async_add_entities([ZaloBotAlertsSwitch(entry, runtime)])


class ZaloBotAlertsSwitch(SwitchEntity):
    """Dashboard toggle enabling or muting camera alerts for a Zalo group entry."""

    _attr_has_entity_name = False
    _attr_icon = "mdi:bell-ring-outline"

    def __init__(self, entry: ConfigEntry, runtime: dict[str, Any]) -> None:
        self._entry = entry
        self._runtime = runtime
        self._attr_unique_id = f"{entry.entry_id}_alerts"
        base_name = entry.data.get(CONF_NAME) or entry.title or "Zalo Bot"
        self._attr_name = f"{base_name} Alerts"
        self._runtime.setdefault("alerts_enabled", True)

    @property
    def is_on(self) -> bool:
        return bool(self._runtime.get("alerts_enabled", True))

    async def async_turn_on(self, **kwargs: Any) -> None:  # noqa: ARG002
        self._runtime["alerts_enabled"] = True
        if hasattr(self, "async_write_ha_state"):
            self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:  # noqa: ARG002
        self._runtime["alerts_enabled"] = False
        if hasattr(self, "async_write_ha_state"):
            self.async_write_ha_state()
