"""Sensor platform tracking monthly Zalo Bot messages/photos/files sent."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_NAME, DATA_ENTRIES, DOMAIN
from .coordinator import ZaloBotCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Zalo Bot monthly sent counter sensor."""
    runtime = hass.data[DOMAIN][DATA_ENTRIES][entry.entry_id]
    coordinator: ZaloBotCoordinator = runtime["coordinator"]
    async_add_entities([ZaloBotMonthlySentSensor(entry, coordinator)])


class ZaloBotMonthlySentSensor(SensorEntity):
    """Sensor exposing total monthly Zalo Bot API sends (quota tracking)."""

    _attr_has_entity_name = False
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_icon = "mdi:message-badge-outline"
    _attr_native_unit_of_measurement = "messages"

    def __init__(self, entry: ConfigEntry, coordinator: ZaloBotCoordinator) -> None:
        self._entry = entry
        self._coordinator = coordinator
        self._attr_unique_id = f"{entry.entry_id}_monthly_sent"
        base_name = entry.data.get(CONF_NAME) or entry.title or "Zalo Bot"
        self._attr_name = f"{base_name} Monthly Sent"
        self._unsub = self._coordinator.add_stats_listener(self._handle_stats_update)

    def _handle_stats_update(self) -> None:
        if hasattr(self, "hass") and self.hass is not None and hasattr(self, "async_write_ha_state"):
            self.async_write_ha_state()

    @property
    def native_value(self) -> int:
        return self._coordinator.monthly_sent_total

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "month": self._coordinator.stats_month,
            "messages_sent": self._coordinator.messages_sent,
            "photos_sent": self._coordinator.photos_sent,
            "files_sent": self._coordinator.files_sent,
            "bot_id": self._coordinator.bot_id,
        }

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None
