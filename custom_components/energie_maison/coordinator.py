"""Coordinateur : récupère Enedis + GRDF, stocke l'historique, calcule tout."""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .analysis import Prices, build_series, summarize
from .const import (
    CONF_CURVE_HISTORY_MONTHS,
    CONF_ENEDIS_PRM,
    CONF_ENEDIS_TOKEN,
    CONF_GRDF_PASSWORD,
    CONF_GRDF_PCE,
    CONF_GRDF_USERNAME,
    CONF_HC_RANGES,
    CONF_PRICE_GAS,
    CONF_PRICE_HC,
    CONF_PRICE_HP,
    CONF_TREND_THRESHOLD,
    DEFAULT_CURVE_HISTORY_MONTHS,
    DEFAULT_HC_RANGES,
    DEFAULT_TREND_THRESHOLD,
    DOMAIN,
    ENEDIS_CURVE_CHUNK_DAYS,
    ENEDIS_CURVE_CHUNKS_PER_UPDATE,
    ENEDIS_DAILY_CHUNK_DAYS,
    ENEDIS_DAILY_HISTORY_DAYS,
    GRDF_HISTORY_DAYS,
    GRDF_MIN_HOURS_BETWEEN_LOGINS,
    SERIES_ELEC,
    SERIES_GAS,
    UPDATE_INTERVAL_HOURS,
)
from .enedis import ConsoApiClient, EnedisAuthError, EnedisError, EnedisNoData, parse_hc_ranges
from .grdf import GrdfAuthError, GrdfError, fetch_daily
from .statistics import async_import_statistics

_LOGGER = logging.getLogger(__name__)
STORAGE_VERSION = 1


def _opt(entry: ConfigEntry, key: str, default: Any = None) -> Any:
    if key in entry.options:
        return entry.options[key]
    return entry.data.get(key, default)


def _price(entry: ConfigEntry, key: str) -> float | None:
    value = _opt(entry, key)
    try:
        return float(value) if value not in (None, "", 0, 0.0) else None
    except (TypeError, ValueError):
        return None


class EnergieMaisonCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Récupère, historise et analyse les consommations."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=timedelta(hours=UPDATE_INTERVAL_HOURS),
        )
        self.entry = entry
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self.raw: dict[str, Any] = {}
        self.force_grdf = False

        self.has_enedis = bool(entry.data.get(CONF_ENEDIS_TOKEN) and entry.data.get(CONF_ENEDIS_PRM))
        self.has_grdf = bool(entry.data.get(CONF_GRDF_USERNAME) and entry.data.get(CONF_GRDF_PCE))
        self.hc_text: str = _opt(entry, CONF_HC_RANGES, DEFAULT_HC_RANGES) or ""
        self.hc_ranges = parse_hc_ranges(self.hc_text)
        self.has_hc = self.has_enedis and bool(self.hc_ranges)
        self.prices = Prices(
            hp=_price(entry, CONF_PRICE_HP),
            hc=_price(entry, CONF_PRICE_HC),
            gas=_price(entry, CONF_PRICE_GAS),
        )
        self.threshold = float(_opt(entry, CONF_TREND_THRESHOLD, DEFAULT_TREND_THRESHOLD))
        self.curve_months = int(_opt(entry, CONF_CURVE_HISTORY_MONTHS, DEFAULT_CURVE_HISTORY_MONTHS))
        self.series: dict[str, dict[str, float]] = {}
        self.errors: dict[str, str | None] = {"enedis": None, "courbe": None, "grdf": None}

        self._enedis = (
            ConsoApiClient(
                async_get_clientsession(hass),
                entry.data[CONF_ENEDIS_TOKEN],
                entry.data[CONF_ENEDIS_PRM],
            )
            if self.has_enedis
            else None
        )

    # ------------------------------------------------------------------ store

    async def async_load(self) -> None:
        self.raw = await self._store.async_load() or {}
        for key in (SERIES_ELEC, "curve_hp", "curve_hc", SERIES_GAS, "gaz_m3"):
            self.raw.setdefault(key, {})
        # Plages HC modifiées : le découpage doit être refait entièrement
        signature = ";".join(str(r) for r in self.hc_ranges)
        if self.raw.get("hc_signature") != signature:
            self.raw["curve_hp"], self.raw["curve_hc"] = {}, {}
            self.raw.pop("curve_oldest", None)
            self.raw.pop("curve_backfill_done", None)
            self.raw["hc_signature"] = signature

    async def _save(self) -> None:
        await self._store.async_save(self.raw)

    async def async_reset_curve(self) -> None:
        self.raw["curve_hp"], self.raw["curve_hc"] = {}, {}
        self.raw.pop("curve_oldest", None)
        self.raw.pop("curve_backfill_done", None)
        self.raw.pop("curve_unavailable_at", None)
        await self._save()

    # ----------------------------------------------------------------- update

    async def _async_update_data(self) -> dict[str, Any]:
        today = dt_util.now().date()
        changed = False

        if self._enedis:
            try:
                changed |= await self._update_enedis_daily(today)
                self.errors["enedis"] = None
            except EnedisAuthError as err:
                raise ConfigEntryAuthFailed(
                    "Jeton Conso API refusé : renouvelez le consentement sur conso.boris.sh"
                ) from err
            except EnedisError as err:
                self.errors["enedis"] = str(err)
                _LOGGER.warning("Enedis : %s", err)

            if self.has_hc:
                try:
                    changed |= await self._update_enedis_curve(today)
                    self.errors["courbe"] = None
                except EnedisError as err:
                    self.errors["courbe"] = str(err)
                    _LOGGER.warning("Courbe de charge Enedis : %s", err)

        if self.has_grdf:
            try:
                changed |= await self._update_grdf(today)
                self.errors["grdf"] = None
            except GrdfAuthError as err:
                self.errors["grdf"] = f"Identifiants GRDF refusés : {err}"
                _LOGGER.error("GRDF : identifiants refusés (%s)", err)
            except GrdfError as err:
                self.errors["grdf"] = str(err)
                _LOGGER.warning("GRDF : %s", err)

        if changed:
            await self._save()

        if not self.raw[SERIES_ELEC] and not self.raw[SERIES_GAS]:
            raise UpdateFailed(
                "Aucune donnée récupérée : "
                + "; ".join(f"{k}: {v}" for k, v in self.errors.items() if v)
            )

        self.series = build_series(self.raw, self.prices, self.has_hc)
        summary = await self.hass.async_add_executor_job(summarize, self.series, self.threshold)
        if changed or not self.data:
            await async_import_statistics(self.hass, self.series)
        summary["erreurs"] = dict(self.errors)
        summary["heures_creuses"] = self.hc_text if self.has_hc else None
        summary["courbe_depuis"] = min(self.raw["curve_hc"]) if self.raw["curve_hc"] else None
        summary["courbe_indisponible"] = bool(self.raw.get("curve_unavailable_at"))
        summary["sources"] = {"enedis": self.has_enedis, "grdf": self.has_grdf, "hc": self.has_hc}
        summary["prix"] = {"hp": self.prices.hp, "hc": self.prices.hc, "gaz": self.prices.gas}
        summary["mis_a_jour"] = dt_util.now().isoformat()
        return summary

    # ----------------------------------------------------------------- Enedis

    async def _update_enedis_daily(self, today: date) -> bool:
        assert self._enedis
        data: dict[str, float] = self.raw[SERIES_ELEC]
        yesterday = today - timedelta(days=1)
        if data and max(data) >= yesterday.isoformat():
            return False

        if data:
            start = date.fromisoformat(max(data)) - timedelta(days=7)  # corrections tardives
        else:
            start = today - timedelta(days=ENEDIS_DAILY_HISTORY_DAYS)

        fetched: dict[str, float] = {}
        chunk_start = start
        while chunk_start < today:
            chunk_end = min(chunk_start + timedelta(days=ENEDIS_DAILY_CHUNK_DAYS), today)
            try:
                fetched.update(await self._enedis.daily(chunk_start, chunk_end))
            except EnedisNoData as err:
                _LOGGER.debug("Pas de données quotidiennes %s→%s : %s", chunk_start, chunk_end, err)
            chunk_start = chunk_end
        if not fetched:
            return False
        data.update(fetched)
        _LOGGER.debug("Enedis : %d jours reçus (dernier %s)", len(fetched), max(fetched))
        return True

    async def _fetch_curve_chunk(self, start: date, end: date) -> int:
        assert self._enedis
        days = await self._enedis.curve(start, end, self.hc_ranges)
        stored = 0
        for day, value in days.items():
            # Jour complet seulement (≥ 95 % des points attendus)
            if value.points >= 0.95 * value.expected:
                self.raw["curve_hp"][day] = round(value.hp, 4)
                self.raw["curve_hc"][day] = round(value.hc, 4)
                stored += 1
        return stored

    async def _update_enedis_curve(self, today: date) -> bool:
        changed = False
        unavailable = self.raw.get("curve_unavailable_at")
        if unavailable and dt_util.now() - datetime.fromisoformat(unavailable) < timedelta(hours=24):
            return False

        # 1. Jours récents
        hc_days = self.raw["curve_hc"]
        last = date.fromisoformat(max(hc_days)) if hc_days else today - timedelta(days=8)
        start = max(last + timedelta(days=1), today - timedelta(days=28))
        try:
            while start < today:
                end = min(start + timedelta(days=ENEDIS_CURVE_CHUNK_DAYS), today)
                changed |= await self._fetch_curve_chunk(start, end) > 0
                start = end
        except EnedisNoData as err:
            if not hc_days:
                self.raw["curve_unavailable_at"] = dt_util.now().isoformat()
                await self._save()
                raise EnedisError(
                    "Courbe de charge indisponible : activez la collecte horaire dans "
                    "votre espace client Enedis (« Gérer l'accès à mes données »)"
                ) from err
            _LOGGER.debug("Courbe récente pas encore disponible : %s", err)
        self.raw.pop("curve_unavailable_at", None)

        # 2. Rattrapage progressif de l'historique
        if self.raw.get("curve_backfill_done"):
            return changed
        limit = today - timedelta(days=30 * min(self.curve_months, 24))
        oldest = date.fromisoformat(
            self.raw.get("curve_oldest") or (min(hc_days) if hc_days else today.isoformat())
        )
        empty_in_a_row = 0
        for _ in range(ENEDIS_CURVE_CHUNKS_PER_UPDATE):
            if oldest <= limit:
                self.raw["curve_backfill_done"] = True
                break
            start = max(oldest - timedelta(days=ENEDIS_CURVE_CHUNK_DAYS), limit)
            try:
                got = await self._fetch_curve_chunk(start, oldest)
            except EnedisNoData:
                got = 0
                if empty_in_a_row == 0:
                    # Semaine à cheval sur le début de l'historique : jour par jour
                    day = start
                    while day < oldest:
                        try:
                            got += await self._fetch_curve_chunk(day, day + timedelta(days=1))
                        except EnedisNoData:
                            pass
                        day += timedelta(days=1)
            changed = True
            oldest = start
            self.raw["curve_oldest"] = oldest.isoformat()
            empty_in_a_row = 0 if got else empty_in_a_row + 1
            if empty_in_a_row >= 3:  # avant la mise en service / l'activation
                self.raw["curve_backfill_done"] = True
                break
        return changed

    # ------------------------------------------------------------------- GRDF

    async def _update_grdf(self, today: date) -> bool:
        data: dict[str, float] = self.raw[SERIES_GAS]
        now = dt_util.now()
        last_try = self.raw.get("grdf_last_try")
        if not self.force_grdf:
            if data and max(data) >= (today - timedelta(days=1)).isoformat():
                return False
            if last_try and now - datetime.fromisoformat(last_try) < timedelta(
                hours=GRDF_MIN_HOURS_BETWEEN_LOGINS
            ):
                return False
        self.force_grdf = False
        self.raw["grdf_last_try"] = now.isoformat()

        if data:
            start = date.fromisoformat(max(data)) - timedelta(days=14)
        else:
            start = today - timedelta(days=GRDF_HISTORY_DAYS)
        energy, volume = await self.hass.async_add_executor_job(
            fetch_daily,
            self.entry.data[CONF_GRDF_USERNAME],
            self.entry.data[CONF_GRDF_PASSWORD],
            self.entry.data[CONF_GRDF_PCE],
            start,
            today,
        )
        data.update(energy)
        self.raw["gaz_m3"].update(volume)
        _LOGGER.debug("GRDF : %d jours reçus", len(energy))
        return True
