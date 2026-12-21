"""Binaire « Heures creuses en cours » (pratique pour les automatisations)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import EnergieMaisonConfigEntry
from .const import DOMAIN, NAME
from .coordinator import EnergieMaisonCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnergieMaisonConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    c = entry.runtime_data
    if c.hc_ranges:
        async_add_entities([OffPeakNowSensor(c)])


class OffPeakNowSensor(CoordinatorEntity[EnergieMaisonCoordinator], BinarySensorEntity):
    _attr_has_entity_name = True
    _attr_name = "Heures creuses en cours"

    def __init__(self, coordinator: EnergieMaisonCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_heures_creuses_en_cours"
        self.entity_id = f"binary_sensor.{DOMAIN}_heures_creuses_en_cours"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.entry.entry_id)},
            name=NAME,
            manufacturer="Enedis / GRDF",
            model="Conso API + Gazpar",
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def is_on(self) -> bool | None:
        info = self.coordinator.period_now()
        return info["heures_creuses"] if info else None

    @property
    def icon(self) -> str:
        return "mdi:weather-night" if self.is_on else "mdi:white-balance-sunny"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        info = self.coordinator.period_now() or {}
        change = info.get("jusqu_a")
        return {"jusqu_a": change.strftime("%H:%M") if change else None}
