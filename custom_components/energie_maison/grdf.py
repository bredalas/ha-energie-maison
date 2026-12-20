"""Récupération des données Gazpar (GRDF) via la bibliothèque pygazpar.

pygazpar se connecte à l'espace client GRDF avec l'identifiant et le mot de
passe du compte. Elle est synchrone : on l'appelle dans un exécuteur.
"""
from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any

_LOGGER = logging.getLogger(__name__)


class GrdfError(Exception):
    """Erreur GRDF."""


class GrdfAuthError(GrdfError):
    """Identifiants refusés."""


def _parse_day(row: dict[str, Any]) -> str | None:
    for key in ("time_period", "start_date"):
        raw = row.get(key)
        if not raw:
            continue
        if isinstance(raw, (date, datetime)):
            return (raw.date() if isinstance(raw, datetime) else raw).isoformat()
        raw = str(raw).strip()
        for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(raw, fmt).date().isoformat()
            except ValueError:
                continue
        try:
            return datetime.fromisoformat(raw).date().isoformat()
        except ValueError:
            continue
    return None


def _num(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_daily_rows(rows: list[dict[str, Any]]) -> tuple[dict[str, float], dict[str, float]]:
    """Lignes quotidiennes pygazpar -> ({jour: kWh}, {jour: m3})."""
    energy: dict[str, float] = {}
    volume: dict[str, float] = {}
    for row in rows or []:
        day = _parse_day(row)
        if not day:
            continue
        kwh = _num(row.get("energy_kwh"))
        m3 = _num(row.get("volume_m3"))
        if kwh is None and m3 is not None:
            factor = _num(row.get("converter_factor_kwh/m3") or row.get("converter_factor_kwh_m3"))
            if factor:
                kwh = m3 * factor
        if kwh is not None and kwh >= 0:
            energy[day] = round(kwh, 3)
        if m3 is not None and m3 >= 0:
            volume[day] = round(m3, 3)
    return energy, volume


def fetch_daily(
    username: str, password: str, pce: str, start: date, end: date
) -> tuple[dict[str, float], dict[str, float]]:
    """Bloquant. Renvoie ({jour: kWh}, {jour: m3}) entre start et end."""
    import pygazpar  # import tardif : dépendance installée par HA

    datasource = pygazpar.JsonWebDataSource(username, password)
    try:
        with pygazpar.Client(datasource) as client:
            data = client.load_date_range(
                pce_identifier=pce,
                start_date=start,
                end_date=end,
                frequencies=[pygazpar.Frequency.DAILY],
            )
    except Exception as err:  # noqa: BLE001 - pygazpar lève des types variés
        name = type(err).__name__
        if "Login" in name or "Auth" in name:
            raise GrdfAuthError(str(err)) from err
        raise GrdfError(f"{name}: {err}") from err

    rows = data.get(pygazpar.Frequency.DAILY.value) or data.get("daily") or []
    return parse_daily_rows(rows)
