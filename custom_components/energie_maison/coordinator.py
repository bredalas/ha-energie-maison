"""Coordinateur : récupère Enedis + GRDF, stocke l'historique, calcule tout."""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_point_in_time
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
    CONF_HC_BY_CURVE,
    CONF_HC_RANGES,
    CONF_MED_CLIENT_ID,
    CONF_MED_CLIENT_SECRET,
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
    LIGHT_HISTORY_DAYS,
    GRDF_MIN_HOURS_BETWEEN_LOGINS,
    SERIES_ELEC,
    SERIES_GAS,
    UPDATE_INTERVAL_HOURS,
)
from .enedis import (
    KIND_HC,
    ConsoApiClient,
    EnedisAuthError,
    EnedisBlocked,
    EnedisError,
    EnedisNoData,
    is_off_peak,
    merge_ranges,
    next_change,
    option_name,
    parse_hc_ranges,
    range_minutes,
    split_from_index,
)
from .grdf import GrdfAuthError, GrdfError, fetch_daily
from .med import MedAuthError, MedClient, MedError, offpeak_from_contract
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
        # Premier chargement allégé (13 mois) pour que la configuration se termine vite ;
        # l'historique complet est récupéré ensuite en arrière-plan.
        self.light = False
        self.sensors_have_hc: bool | None = None  # renseigné par la plateforme sensor

        self.has_enedis = bool(entry.data.get(CONF_ENEDIS_TOKEN) and entry.data.get(CONF_ENEDIS_PRM))
        self.has_grdf = bool(entry.data.get(CONF_GRDF_USERNAME) and entry.data.get(CONF_GRDF_PCE))
        self.manual_text: str = _opt(entry, CONF_HC_RANGES, DEFAULT_HC_RANGES) or ""
        self.manual_ranges = parse_hc_ranges(self.manual_text)
        med_id, med_secret = _opt(entry, CONF_MED_CLIENT_ID), _opt(entry, CONF_MED_CLIENT_SECRET)
        self._med = (
            MedClient(async_get_clientsession(hass), med_id, med_secret)
            if med_id and med_secret and self.has_enedis
            else None
        )
        self.sensors_have_ranges: bool | None = None
        # Les plages saisies servent à l'affichage (période en cours, carte horaire).
        # Le calcul HP/HC reste automatique (index Enedis), sauf si l'option
        # « calcul par la courbe de charge » est cochée.
        self.manual_hc = bool(self.manual_ranges) and bool(_opt(entry, CONF_HC_BY_CURVE, False))
        self.prices = Prices(
            hp=_price(entry, CONF_PRICE_HP),
            hc=_price(entry, CONF_PRICE_HC),
            gas=_price(entry, CONF_PRICE_GAS),
        )
        self.threshold = float(_opt(entry, CONF_TREND_THRESHOLD, DEFAULT_TREND_THRESHOLD))
        self.curve_months = int(_opt(entry, CONF_CURVE_HISTORY_MONTHS, DEFAULT_CURVE_HISTORY_MONTHS))
        self.series: dict[str, dict[str, float]] = {}
        self.errors: dict[str, str | None] = {"enedis": None, "hc_hp": None, "grdf": None, "plages": None}

        self._enedis = (
            ConsoApiClient(
                async_get_clientsession(hass),
                entry.data[CONF_ENEDIS_TOKEN],
                entry.data[CONF_ENEDIS_PRM],
            )
            if self.has_enedis
            else None
        )

    # Plages d'heures creuses : celles du contrat Enedis (MyElectricalData) en
    # priorité, sinon celles saisies dans les options.
    @property
    def med_text(self) -> str | None:
        return self.raw.get("med_offpeak") if self._med else None

    @property
    def hc_text(self) -> str:
        return self.med_text or self.manual_text

    @property
    def hc_ranges(self) -> list:
        if self.med_text:
            try:
                return parse_hc_ranges(self.med_text)
            except ValueError:
                pass
        return self.manual_ranges

    @property
    def display_ranges(self) -> list:
        return merge_ranges(self.hc_ranges)

    @property
    def ranges_source(self) -> str | None:
        if self.med_text and self.hc_ranges and self.hc_ranges is not self.manual_ranges:
            return "contrat Enedis (MyElectricalData)"
        return "saisie manuelle" if self.manual_ranges else None

    @property
    def has_hc(self) -> bool:
        if not self.has_enedis:
            return False
        if self.manual_hc:
            return True
        classes = self.raw.get("index_classes") or {}
        return any(c.get("kind") == KIND_HC for c in classes.values())

    @property
    def option(self) -> str | None:
        """Option tarifaire détectée (ou saisie)."""
        if self.manual_hc:
            return f"Heures creuses saisies : {self.hc_text}"
        classes = self.raw.get("index_classes") or {}
        return option_name(classes) if classes else None

    def _split(self) -> tuple[dict[str, float], dict[str, float]]:
        if self.manual_hc:
            return self.raw["curve_hp"], self.raw["curve_hc"]
        index = self.raw.get("index") or {}
        classes = {
            cid: {**meta, "values": index.get(cid, {})}
            for cid, meta in (self.raw.get("index_classes") or {}).items()
        }
        if not classes:
            return {}, {}
        hp, hc, shift = split_from_index(classes, self.raw[SERIES_ELEC])
        self.raw["index_shift"] = shift
        return hp, hc

    # ------------------------------------------------------------------ store

    async def async_load(self) -> None:
        self.raw = await self._store.async_load() or {}
        for key in (SERIES_ELEC, "curve_hp", "curve_hc", SERIES_GAS, "gaz_m3", "index", "index_classes"):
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
        """Efface le découpage HC/HP (courbe et index) pour tout re-télécharger."""
        self.raw["curve_hp"], self.raw["curve_hc"] = {}, {}
        self.raw["index"], self.raw["index_classes"] = {}, {}
        for prefix in ("curve", "index"):
            for suffix in ("oldest", "backfill_done", "unavailable_at"):
                self.raw.pop(f"{prefix}_{suffix}", None)
        await self._save()

    # ----------------------------------------------------------------- update

    async def _async_update_data(self) -> dict[str, Any]:
        today = dt_util.now().date()
        changed = False

        if self._med:
            changed |= await self._update_med_ranges()

        blocked_until = self.raw.get("enedis_blocked_until")
        if blocked_until and dt_util.now() < datetime.fromisoformat(blocked_until):
            _LOGGER.debug("Conso API en pause jusqu'à %s", blocked_until)
        elif self._enedis:
            self.raw.pop("enedis_blocked_until", None)
            try:
                changed |= await self._update_enedis_daily(today)
                self.errors["enedis"] = None
            except EnedisBlocked as err:
                self.errors["enedis"] = self._pause_enedis(err)
            except EnedisAuthError as err:
                raise ConfigEntryAuthFailed(
                    "Jeton Conso API refusé : renouvelez le consentement sur conso.boris.sh"
                ) from err
            except EnedisError as err:
                self.errors["enedis"] = str(err)
                _LOGGER.warning("Enedis : %s", err)

            if not self.raw.get("enedis_blocked_until"):
                try:
                    if self.manual_hc:
                        changed |= await self._update_chunked("curve", today, self._fetch_curve_chunk)
                    else:
                        changed |= await self._update_chunked("index", today, self._fetch_index_chunk)
                    self.errors["hc_hp"] = None
                except EnedisBlocked as err:
                    self.errors["hc_hp"] = self._pause_enedis(err)
                    changed = True
                except EnedisError as err:
                    self.errors["hc_hp"] = str(err)
                    _LOGGER.warning("Découpage HC/HP : %s", err)

        # Au premier chargement, le gaz (connexion GRDF lente) passe en arrière-plan
        if self.has_grdf and (not self.light or not self.has_enedis):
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

        split_hp, split_hc = self._split()
        self.series = build_series(
            {**self.raw, "curve_hp": split_hp, "curve_hc": split_hc}, self.prices, self.has_hc
        )
        summary = await self.hass.async_add_executor_job(summarize, self.series, self.threshold)
        if changed or not self.data:
            await async_import_statistics(self.hass, self.series)
        summary["erreurs"] = dict(self.errors)
        summary["heures_creuses"] = self.hc_text if self.hc_ranges else None
        summary["source_plages"] = self.ranges_source
        summary["plages_hc"] = [
            {"debut": f"{r.start // 60:02d}:{r.start % 60:02d}", "fin": f"{r.end // 60:02d}:{r.end % 60:02d}",
             "minutes": range_minutes(r)}
            for r in self.display_ranges
        ]
        summary["option_tarifaire"] = self.option
        summary["mode_hc_hp"] = "manuel" if self.manual_hc else "automatique"
        summary["calendrier"] = None if self.manual_hc else self.raw.get("index_calendrier")
        summary["hc_hp_depuis"] = min(split_hc) if split_hc else None
        summary["sources"] = {"enedis": self.has_enedis, "grdf": self.has_grdf, "hc": self.has_hc}
        summary["prix"] = {"hp": self.prices.hp, "hc": self.prices.hc, "gaz": self.prices.gas}
        summary["mis_a_jour"] = dt_util.now().isoformat()
        if (self.sensors_have_hc is False and self.has_hc) or (
            self.sensors_have_ranges is False and self.hc_ranges
        ):
            # Option HC/HP détectée après la création des capteurs : on recharge
            self.hass.config_entries.async_schedule_reload(self.entry.entry_id)
        return summary

    # ------------------------------------------------- période tarifaire en cours

    def period_now(self, now: datetime | None = None) -> dict[str, Any] | None:
        """Période en cours d'après les plages saisies, et prochaine bascule."""
        if not self.hc_ranges:
            return None
        now = dt_util.as_local(now or dt_util.now())
        off_peak = is_off_peak(now, self.hc_ranges)
        change = next_change(now, self.hc_ranges)
        return {
            "heures_creuses": off_peak,
            "periode": "Heures creuses" if off_peak else "Heures pleines",
            "jusqu_a": change,
            "prochaine": "Heures pleines" if off_peak else "Heures creuses",
        }

    @callback
    def async_start_hc_clock(self) -> None:
        """Met à jour les entités HC/HP pile à chaque bascule."""
        unsub: list[Callable[[], None]] = []

        @callback
        def _schedule() -> None:
            info = self.period_now()
            change = info and info["jusqu_a"]
            # Au plus tard dans 15 min : les plages peuvent changer (contrat relu chaque jour)
            wake = dt_util.now() + timedelta(minutes=15)
            if change and change + timedelta(seconds=1) < wake:
                wake = change + timedelta(seconds=1)
            unsub[:] = [async_track_point_in_time(self.hass, _fire, wake)]

        @callback
        def _fire(_now: datetime) -> None:
            self.async_update_listeners()
            _schedule()

        @callback
        def _cancel() -> None:
            for cancel in unsub:
                cancel()

        _schedule()
        self.entry.async_on_unload(_cancel)

    # ------------------------------------------------ plages (MyElectricalData)

    async def _update_med_ranges(self) -> bool:
        """Relit les plages du contrat une fois par jour (changements été/hiver)."""
        assert self._med
        last = self.raw.get("med_checked_at")
        if last and dt_util.now() - datetime.fromisoformat(last) < timedelta(hours=20):
            return False
        prm = self.entry.data[CONF_ENEDIS_PRM]
        try:
            payload = await self._med.contract(prm)
        except MedAuthError as err:
            self.errors["plages"] = f"Identifiants MyElectricalData refusés ({err})"
            _LOGGER.warning("MyElectricalData : identifiants refusés")
            return False
        except MedError as err:
            self.errors["plages"] = str(err)
            _LOGGER.warning("MyElectricalData : %s", err)
            return False
        self.raw["med_checked_at"] = dt_util.now().isoformat()
        text, raw = offpeak_from_contract(payload, dt_util.now().date())
        self.raw["med_offpeak_brut"] = raw if isinstance(raw, (str, list, dict)) else None
        if text:
            if text != self.raw.get("med_offpeak"):
                _LOGGER.info("Plages d'heures creuses du contrat Enedis : %s", text)
            self.raw["med_offpeak"] = text
            self.errors["plages"] = None
        else:
            self.errors["plages"] = "Le contrat Enedis ne contient pas de plages d'heures creuses"
        return True

    # ----------------------------------------------------------------- Enedis

    def _pause_enedis(self, err: Exception) -> str:
        """Conso API nous freine : on arrête les appels pendant 2 h (reprise automatique)."""
        until = dt_util.now() + timedelta(hours=2)
        self.raw["enedis_blocked_until"] = until.isoformat()
        _LOGGER.warning(
            "Conso API a refusé la requête (%s). Nouvel essai après %s ; "
            "l'historique reprendra là où il s'est arrêté.",
            err,
            until.strftime("%H:%M"),
        )
        return f"{err} – nouvel essai à {until.strftime('%H:%M')}"

    async def _update_enedis_daily(self, today: date) -> bool:
        assert self._enedis
        data: dict[str, float] = self.raw[SERIES_ELEC]
        yesterday = today - timedelta(days=1)
        fetched: dict[str, float] = {}

        if not data or max(data) < yesterday.isoformat():
            if data:
                start = date.fromisoformat(max(data)) - timedelta(days=7)  # corrections tardives
            else:
                start = today - timedelta(days=LIGHT_HISTORY_DAYS if self.light else ENEDIS_DAILY_HISTORY_DAYS)
            fetched.update(await self._daily_range(start, today))

        # Historique complet (hors premier chargement)
        if not self.light and not self.raw.get("elec_history_done"):
            known = set(data) | set(fetched)
            oldest = date.fromisoformat(min(known)) if known else today
            target = today - timedelta(days=ENEDIS_DAILY_HISTORY_DAYS)
            if oldest > target:
                fetched.update(await self._daily_range(target, oldest))
            self.raw["elec_history_done"] = True
            if not fetched:
                return True

        if not fetched:
            return False
        data.update(fetched)
        _LOGGER.debug("Enedis : %d jours reçus (dernier %s)", len(fetched), max(fetched))
        return True

    async def _daily_range(self, start: date, end: date) -> dict[str, float]:
        assert self._enedis
        fetched: dict[str, float] = {}
        chunk_start = start
        while chunk_start < end:
            chunk_end = min(chunk_start + timedelta(days=ENEDIS_DAILY_CHUNK_DAYS), end)
            try:
                fetched.update(await self._enedis.daily(chunk_start, chunk_end))
            except EnedisNoData as err:
                _LOGGER.debug("Pas de données quotidiennes %s→%s : %s", chunk_start, chunk_end, err)
            chunk_start = chunk_end
        return fetched

    async def _fetch_curve_chunk(self, start: date, end: date) -> int:
        """Mode manuel : courbe de charge classée selon les plages saisies."""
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

    async def _fetch_index_chunk(self, start: date, end: date) -> int:
        """Mode automatique : index par période tarifaire du calendrier fournisseur."""
        assert self._enedis
        calendar, classes = await self._enedis.index(start, end)
        known: dict[str, Any] = self.raw["index_classes"]
        if known and set(classes) - set(known):
            _LOGGER.info(
                "Option tarifaire modifiée (%s -> %s) : l'historique HC/HP est recalculé",
                ", ".join(known), ", ".join(classes),
            )
            self.raw["index"] = {}
            known.clear()
            self.raw.pop("index_backfill_done", None)
            self.raw.pop("index_oldest", None)
        stored = 0
        for cid, c in classes.items():
            known[cid] = {"label": c["label"], "kind": c["kind"]}
            values = self.raw["index"].setdefault(cid, {})
            stored += sum(1 for d in c["values"] if d not in values)
            values.update(c["values"])
        if calendar:
            self.raw["index_calendrier"] = calendar
        return stored if classes else 0

    def _stored_days(self, prefix: str) -> list[str]:
        if prefix == "curve":
            return sorted(self.raw["curve_hc"])
        days: set[str] = set()
        for values in (self.raw.get("index") or {}).values():
            days |= set(values)
        return sorted(days)

    async def _update_chunked(self, prefix: str, today: date, fetch) -> bool:
        """Récupère les 7-jours récents, puis rattrape l'historique petit à petit."""
        changed = False
        unavailable = self.raw.get(f"{prefix}_unavailable_at")
        if unavailable and dt_util.now() - datetime.fromisoformat(unavailable) < timedelta(hours=24):
            return False

        stored = self._stored_days(prefix)
        if stored and stored[-1] >= (today - timedelta(days=1)).isoformat() and self.raw.get(f"{prefix}_backfill_done"):
            return False

        # 1. Jours récents (avec recouvrement d'un jour pour les index)
        last = date.fromisoformat(stored[-1]) if stored else today - timedelta(days=8)
        start = max(last if prefix == "index" else last + timedelta(days=1), today - timedelta(days=28))
        try:
            while start < today:
                end = min(start + timedelta(days=ENEDIS_CURVE_CHUNK_DAYS), today)
                changed |= await fetch(start, end) > 0
                start = end
        except EnedisNoData as err:
            if not stored:
                self.raw[f"{prefix}_unavailable_at"] = dt_util.now().isoformat()
                await self._save()
                if prefix == "curve":
                    raise EnedisError(
                        "Courbe de charge indisponible : activez l'enregistrement de la "
                        "consommation horaire dans votre espace client Enedis"
                    ) from err
                raise EnedisError(
                    "Enedis ne fournit pas d'index par période tarifaire pour ce compteur. "
                    "Saisissez vos heures creuses dans les options pour utiliser la courbe de charge."
                ) from err
            _LOGGER.debug("%s récent pas encore disponible : %s", prefix, err)
        self.raw.pop(f"{prefix}_unavailable_at", None)

        # 2. Rattrapage progressif de l'historique
        if self.light or self.raw.get(f"{prefix}_backfill_done"):
            return changed
        stored = self._stored_days(prefix)
        limit = today - timedelta(days=30 * min(self.curve_months, 24))
        oldest = date.fromisoformat(self.raw.get(f"{prefix}_oldest") or (stored[0] if stored else today.isoformat()))
        empty_in_a_row = 0
        for _ in range(ENEDIS_CURVE_CHUNKS_PER_UPDATE):
            if oldest <= limit:
                self.raw[f"{prefix}_backfill_done"] = True
                break
            start = max(oldest - timedelta(days=ENEDIS_CURVE_CHUNK_DAYS), limit)
            # Les index ont besoin du jour d'avant pour calculer une différence
            end = oldest + timedelta(days=1) if prefix == "index" else oldest
            try:
                got = await fetch(start, end)
            except EnedisNoData:
                got = 0
                if empty_in_a_row == 0:
                    # Semaine à cheval sur le début de l'historique : jour par jour
                    day = start
                    while day < oldest:
                        try:
                            got += await fetch(day, day + timedelta(days=1))
                        except EnedisNoData:
                            pass
                        day += timedelta(days=1)
            changed = True
            oldest = start
            self.raw[f"{prefix}_oldest"] = oldest.isoformat()
            empty_in_a_row = 0 if got else empty_in_a_row + 1
            if empty_in_a_row >= 3:  # avant la mise en service / l'activation
                self.raw[f"{prefix}_backfill_done"] = True
                break
        return changed


    # ------------------------------------------------------------------- GRDF

    async def _update_grdf(self, today: date) -> bool:
        data: dict[str, float] = self.raw[SERIES_GAS]
        now = dt_util.now()
        last_try = self.raw.get("grdf_last_try")
        history_needed = not self.light and not self.raw.get("gaz_history_done")
        if not self.force_grdf and not history_needed:
            if data and max(data) >= (today - timedelta(days=1)).isoformat():
                return False
            if last_try and now - datetime.fromisoformat(last_try) < timedelta(
                hours=GRDF_MIN_HOURS_BETWEEN_LOGINS
            ):
                return False
        self.force_grdf = False
        self.raw["grdf_last_try"] = now.isoformat()

        if history_needed:
            start = today - timedelta(days=GRDF_HISTORY_DAYS)
        elif data:
            start = date.fromisoformat(max(data)) - timedelta(days=14)
        else:
            start = today - timedelta(days=LIGHT_HISTORY_DAYS if self.light else GRDF_HISTORY_DAYS)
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
        if not self.light:
            self.raw["gaz_history_done"] = True
        _LOGGER.debug("GRDF : %d jours reçus", len(energy))
        return True
