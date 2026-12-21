"""Capteurs : consommations, part d'heures creuses et comparaisons en %."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import EnergieMaisonConfigEntry
from .const import (
    CMP_LAST_MONTH_YOY,
    CMP_MONTH,
    CMP_MONTH_YOY,
    CMP_WEEK,
    CMP_YEAR,
    COMPARISON_LABELS,
    DOMAIN,
    NAME,
    SERIES_COST,
    SERIES_ELEC,
    SERIES_GAS,
    SERIES_HC,
    SERIES_HP,
    SERIES_LABELS,
    SERIES_TOTAL,
    TREND_DOWN,
    TREND_UP,
)
from .coordinator import EnergieMaisonCoordinator
from .statistics import statistic_id

CMP_SHORT = {
    CMP_MONTH: ("vs_mois_precedent", "vs mois précédent"),
    CMP_MONTH_YOY: ("vs_annee_precedente", "vs l'an dernier"),
    CMP_WEEK: ("7j_vs_7j_precedents", "7 j vs 7 j précédents"),
    CMP_LAST_MONTH_YOY: ("mois_dernier_vs_annee_precedente", "mois dernier vs l'an dernier"),
    CMP_YEAR: ("annee_vs_annee_precedente", "année vs l'an dernier"),
}


def _active_series(c: EnergieMaisonCoordinator) -> list[str]:
    out: list[str] = []
    if c.has_enedis:
        out.append(SERIES_ELEC)
    if c.has_hc:
        out += [SERIES_HP, SERIES_HC]
    if c.has_grdf:
        out.append(SERIES_GAS)
    if c.has_enedis and c.has_grdf:
        out.append(SERIES_TOTAL)
    if c.prices.hp is not None or c.prices.gas is not None:
        out.append(SERIES_COST)
    return out


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnergieMaisonConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    c = entry.runtime_data
    entities: list[SensorEntity] = []
    for series in _active_series(c):
        entities.append(LastDaySensor(c, series))
        entities.append(MonthToDateSensor(c, series))
        for cmp in CMP_SHORT:
            entities.append(ComparisonSensor(c, series, cmp))
    if c.has_hc:
        entities.append(OffPeakShareSensor(c))
    c.sensors_have_hc = c.has_hc
    c.sensors_have_ranges = bool(c.hc_ranges)
    if c.hc_ranges:
        entities.append(TariffPeriodSensor(c))
    entities.append(StatusSensor(c))
    async_add_entities(entities)


class _Base(CoordinatorEntity[EnergieMaisonCoordinator], SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator: EnergieMaisonCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{key}"
        self.entity_id = f"sensor.{DOMAIN}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.entry.entry_id)},
            name=NAME,
            manufacturer="Enedis / GRDF",
            model="Conso API + Gazpar",
            entry_type=DeviceEntryType.SERVICE,
        )

    def _series(self, series: str) -> dict[str, Any]:
        return ((self.coordinator.data or {}).get("series") or {}).get(series) or {}


def _unit(series: str) -> str:
    return "EUR" if series == SERIES_COST else UnitOfEnergy.KILO_WATT_HOUR


class LastDaySensor(_Base):
    """Consommation du dernier jour publié (J-1 pour Enedis, souvent J-2/J-3 pour GRDF)."""

    def __init__(self, coordinator: EnergieMaisonCoordinator, series: str) -> None:
        super().__init__(coordinator, f"{series}_dernier_jour")
        self._s = series
        self._attr_name = f"{SERIES_LABELS[series]} dernier jour"
        self._attr_native_unit_of_measurement = _unit(series)
        self._attr_device_class = (
            SensorDeviceClass.MONETARY if series == SERIES_COST else SensorDeviceClass.ENERGY
        )
        self._attr_suggested_display_precision = 2
        self._attr_icon = _icon(series)

    @property
    def native_value(self) -> float | None:
        return self._series(self._s).get("valeur_dernier_jour")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "jour": self._series(self._s).get("dernier_jour"),
            "statistique": statistic_id(self._s),
        }


class MonthToDateSensor(_Base):
    def __init__(self, coordinator: EnergieMaisonCoordinator, series: str) -> None:
        super().__init__(coordinator, f"{series}_mois_en_cours")
        self._s = series
        self._attr_name = f"{SERIES_LABELS[series]} mois en cours"
        self._attr_native_unit_of_measurement = _unit(series)
        self._attr_device_class = (
            SensorDeviceClass.MONETARY if series == SERIES_COST else SensorDeviceClass.ENERGY
        )
        self._attr_suggested_display_precision = 1
        self._attr_icon = _icon(series)

    @property
    def native_value(self) -> float | None:
        return self._series(self._s).get("mois_en_cours")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"jusqu_au": self._series(self._s).get("dernier_jour")}


class ComparisonSensor(_Base):
    """Évolution en % entre deux périodes équivalentes."""

    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator: EnergieMaisonCoordinator, series: str, cmp: str) -> None:
        slug, label = CMP_SHORT[cmp]
        super().__init__(coordinator, f"{series}_{slug}")
        self._s, self._cmp = series, cmp
        self._attr_name = f"{SERIES_LABELS[series]} {label}"

    def _result(self) -> dict[str, Any]:
        return (self._series(self._s).get("comparaisons") or {}).get(self._cmp) or {}

    @property
    def native_value(self) -> float | None:
        return self._result().get("pourcentage")

    @property
    def icon(self) -> str:
        trend = self._result().get("tendance")
        if trend == TREND_UP:
            return "mdi:trending-up"
        if trend == TREND_DOWN:
            return "mdi:trending-down"
        return "mdi:trending-neutral"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        r = self._result()
        return {
            "comparaison": COMPARISON_LABELS[self._cmp],
            "tendance": r.get("tendance"),
            "periode": r.get("periode"),
            "periode_reference": r.get("periode_reference"),
            "valeur": r.get("valeur"),
            "valeur_reference": r.get("reference"),
            "difference": r.get("difference"),
            "unite": _unit(self._s),
            "jours_compares": r.get("jours_compares"),
            "jours_periode": r.get("jours_periode"),
        }


class OffPeakShareSensor(_Base):
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:weather-night"
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator: EnergieMaisonCoordinator) -> None:
        super().__init__(coordinator, "part_heures_creuses")
        self._attr_name = "Part heures creuses mois en cours"

    @property
    def native_value(self) -> float | None:
        return (self.coordinator.data or {}).get("part_hc_mois")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        d = self.coordinator.data or {}
        return {
            "option_tarifaire": d.get("option_tarifaire"),
            "mode": d.get("mode_hc_hp"),
            "calendrier": d.get("calendrier"),
        }


class TariffPeriodSensor(_Base):
    """« Heures creuses » / « Heures pleines » selon les plages saisies."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["Heures creuses", "Heures pleines"]

    def __init__(self, coordinator: EnergieMaisonCoordinator) -> None:
        super().__init__(coordinator, "periode_tarifaire")
        self._attr_name = "Période tarifaire"

    @property
    def native_value(self) -> str | None:
        info = self.coordinator.period_now()
        return info["periode"] if info else None

    @property
    def icon(self) -> str:
        info = self.coordinator.period_now()
        return "mdi:weather-night" if info and info["heures_creuses"] else "mdi:white-balance-sunny"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        info = self.coordinator.period_now() or {}
        change = info.get("jusqu_a")
        plages = (self.coordinator.data or {}).get("plages_hc") or []
        return {
            "jusqu_a": change.strftime("%H:%M") if change else None,
            "prochain_changement": change.isoformat() if change else None,
            "prochaine_periode": info.get("prochaine"),
            "plages_hc": [f"{p['debut']}-{p['fin']}" for p in plages],
            "plages": plages,
            "heures_creuses_par_jour": round(sum(p["minutes"] for p in plages) / 60, 2),
            "source": (self.coordinator.data or {}).get("source_plages"),
        }


class StatusSensor(_Base):
    """Dernière mise à jour + erreurs éventuelles (sert aussi de signal à la carte)."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:update"

    def __init__(self, coordinator: EnergieMaisonCoordinator) -> None:
        super().__init__(coordinator, "mise_a_jour")
        self._attr_name = "Dernière mise à jour"

    @property
    def native_value(self):
        from homeassistant.util import dt as dt_util

        raw = (self.coordinator.data or {}).get("mis_a_jour")
        return dt_util.parse_datetime(raw) if raw else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        d = self.coordinator.data or {}
        return {
            "erreurs": {k: v for k, v in (d.get("erreurs") or {}).items() if v} or None,
            "option_tarifaire": d.get("option_tarifaire"),
            "mode_hc_hp": d.get("mode_hc_hp"),
            "calendrier": d.get("calendrier"),
            "heures_creuses_saisies": d.get("heures_creuses"),
            "hc_hp_depuis": d.get("hc_hp_depuis"),
            "dernier_jour_electricite": self._series(SERIES_ELEC).get("dernier_jour"),
            "dernier_jour_gaz": self._series(SERIES_GAS).get("dernier_jour"),
        }


def _icon(series: str) -> str:
    return {
        SERIES_ELEC: "mdi:flash",
        SERIES_HP: "mdi:white-balance-sunny",
        SERIES_HC: "mdi:weather-night",
        SERIES_GAS: "mdi:fire",
        SERIES_TOTAL: "mdi:home-lightning-bolt",
        SERIES_COST: "mdi:currency-eur",
    }[series]
