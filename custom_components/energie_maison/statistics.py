"""Import des séries dans les statistiques long terme de Home Assistant.

Chaque série devient une statistique externe « energie_maison:<série> »
utilisable dans le tableau de bord Énergie et les cartes « Graphique des
statistiques ». Les valeurs quotidiennes sont posées sur l'heure de minuit.
L'historique complet est réécrit à chaque import : les corrections tardives
d'Enedis ou de GRDF sont ainsi prises en compte sans casser les cumuls.
"""
from __future__ import annotations

from datetime import date, datetime, time

from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import async_add_external_statistics
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter

from .const import DOMAIN, SERIES_COST, SERIES_LABELS


def statistic_id(series: str) -> str:
    return f"{DOMAIN}:{series}"


async def async_import_statistics(hass: HomeAssistant, series: dict[str, dict[str, float]]) -> None:
    tz = dt_util.get_default_time_zone()
    for key, values in series.items():
        if not values:
            continue
        is_cost = key == SERIES_COST
        metadata: StatisticMetaData = {
            "mean_type": StatisticMeanType.NONE,
            "has_sum": True,
            "name": f"Énergie Maison – {SERIES_LABELS.get(key, key)}",
            "source": DOMAIN,
            "statistic_id": statistic_id(key),
            "unit_class": None if is_cost else EnergyConverter.UNIT_CLASS,
            "unit_of_measurement": "EUR" if is_cost else UnitOfEnergy.KILO_WATT_HOUR,
        }
        running = 0.0
        stats: list[StatisticData] = []
        for day in sorted(values):
            running += values[day]
            start = datetime.combine(date.fromisoformat(day), time(0), tz)
            stats.append(StatisticData(start=start, state=values[day], sum=round(running, 4)))
        async_add_external_statistics(hass, metadata, stats)
