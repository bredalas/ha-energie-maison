"""Coordinateur : récupère Enedis + GRDF, stocke l'historique, calcule tout."""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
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
    MAX_CALLS_PER_DAY,
    FIRST_ATTEMPT_HOUR,
    RETRY_DELAY_HOURS,
    FIRST_HISTORY_DAYS,
    GRDF_MAX_LOGINS_PER_DAY,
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
        self.errors: dict[str, str | None] = {"enedis": None, "hc_hp": None, "grdf": None}

        self._enedis = (
            ConsoApiClient(
                async_get_clientsession(hass),
                entry.data[CONF_ENEDIS_TOKEN],
                entry.data[CONF_ENEDIS_PRM],
            )
            if self.has_enedis
            else None
        )

    # Plages d'heures creuses saisies dans les options (affichage, période en cours)
    @property
    def hc_text(self) -> str:
        return self.manual_text

    @property
    def hc_ranges(self) -> list:
        return self.manual_ranges

    @property
    def display_ranges(self) -> list:
        return merge_ranges(self.hc_ranges)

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
        # Ancienne pause de 2 h (versions < 2.0) : Conso API nous avait bloqués.
        # On ne réessaie plus tout seul : il faudra une relance manuelle.
        old_pause = self.raw.pop("enedis_blocked_until", None)
        if old_pause and not self.raw.get("enedis_bloque"):
            self.raw["enedis_bloque"] = old_pause
        if self.raw.get("enedis_bloque") and self._enedis:
            self._raise_blocked_issue()
        for key in ("elec_history_done", "curve_oldest", "curve_backfill_done", "index_oldest",
                    "index_backfill_done", "curve_unavailable_at", "index_unavailable_at"):
            self.raw.pop(key, None)
        # Restes de MyElectricalData (retiré) : on efface
        for key in ("med_offpeak", "med_offpeak_brut", "med_checked_at"):
            self.raw.pop(key, None)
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

        if self._enedis:
            changed |= await self._update_enedis(dt_util.now())

        # Au premier chargement, le gaz (connexion GRDF lente) passe en arrière-plan
        if self.has_grdf and (not self.light or not self.has_enedis):
            try:
                if await self._update_grdf(today):
                    changed = True
                    self.errors["grdf"] = None
            except GrdfAuthError as err:
                self.errors["grdf"] = (
                    f"Identifiants GRDF refusés ({err}) : plus aucune connexion n'est tentée. "
                    "Corrigez-les puis lancez l'action « Mettre à jour » avec « Forcer GRDF »."
                )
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
        if self._enedis:
            nxt = self.enedis_next_try(dt_util.now())
            summary["conso_api"] = {
                "appels_aujourdhui": self._calls_today(dt_util.now().date()),
                "appels_max_par_jour": MAX_CALLS_PER_DAY,
                "prochain_essai": nxt.isoformat() if nxt else None,
                "bloque_depuis": self.raw.get("enedis_bloque"),
            }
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

    # ----------------------------------------------------------------- Enedis

    # Règles de Conso API (https://conso.boris.sh/blocage-ip) : une requête par
    # jour et par PRM suffit, 2 à 3 au maximum réessais compris, pas de boucle,
    # pas de requêtes en parallèle. Un abus entraîne un blocage de l'adresse IP.

    def _calls_today(self, today: date) -> int:
        budget = self.raw.get("conso_api_appels") or {}
        return int(budget.get("count", 0)) if budget.get("date") == today.isoformat() else 0

    async def _spend_call(self, today: date) -> bool:
        """Réserve un appel du quota du jour (enregistré AVANT l'appel, même en cas de plantage)."""
        used = self._calls_today(today)
        if used >= MAX_CALLS_PER_DAY:
            return False
        self.raw["conso_api_appels"] = {"date": today.isoformat(), "count": used + 1}
        await self._save()
        return True

    def enedis_next_try(self, now: datetime) -> datetime | None:
        """Prochain moment où l'intégration s'autorise à appeler Conso API."""
        if self.raw.get("enedis_bloque"):
            return None
        today = now.date()
        data = self.raw[SERIES_ELEC]
        yesterday = (today - timedelta(days=1)).isoformat()
        if data and max(data) >= yesterday:
            day = today + timedelta(days=1)  # données à jour : demain matin
        elif self._calls_today(today) >= MAX_CALLS_PER_DAY:
            day = today + timedelta(days=1)
        else:
            day = today
        first = datetime.combine(day, time(FIRST_ATTEMPT_HOUR), now.tzinfo)
        last = self.raw.get("enedis_dernier_essai")
        if day == today and last:
            first = max(first, datetime.fromisoformat(last) + timedelta(hours=RETRY_DELAY_HOURS))
        if not data and not (last and datetime.fromisoformat(last).date() == today):
            first = now  # première installation : tout de suite
        return first

    async def _update_enedis(self, now: datetime) -> bool:
        assert self._enedis
        today = now.date()
        if self.raw.get("enedis_bloque"):
            self.errors["enedis"] = (
                f"Conso API a bloqué ton adresse IP le {self.raw['enedis_bloque'][:10]}. "
                "Plus aucune requête n'est envoyée. Relance avec l'action "
                "« Mettre à jour » (option « Réessayer Enedis ») dans quelques jours."
            )
            return False
        next_try = self.enedis_next_try(now)
        if next_try is None or now < next_try:
            return False
        if not await self._spend_call(today):
            return False
        self.raw["enedis_dernier_essai"] = now.isoformat()
        changed = True

        # 1. Consommation quotidienne : UNE requête
        data: dict[str, float] = self.raw[SERIES_ELEC]
        if data:
            start = max(date.fromisoformat(max(data)) - timedelta(days=3), today - timedelta(days=30))
        else:
            start = today - timedelta(days=FIRST_HISTORY_DAYS)
        try:
            fetched = await self._enedis.daily(start, today)
            data.update(fetched)
            self.errors["enedis"] = None
            _LOGGER.debug("Enedis : %d jours reçus", len(fetched))
        except EnedisBlocked as err:
            self._mark_blocked(err)
            return changed
        except EnedisAuthError as err:
            await self._save()
            raise ConfigEntryAuthFailed(
                "Jeton Conso API refusé : renouvelez le consentement sur conso.boris.sh"
            ) from err
        except EnedisNoData as err:
            self.errors["enedis"] = f"Pas encore de données Enedis ({err}), nouvel essai plus tard"
        except EnedisError as err:
            self.errors["enedis"] = f"{err} – nouvel essai dans {RETRY_DELAY_HOURS} h"
            _LOGGER.warning("Enedis : %s", err)
            return changed

        # 2. Découpage HC/HP : UNE requête de 7 jours, seulement si le quota le permet
        split_days = self._stored_split_days()
        last_elec = max(data) if data else None
        if last_elec and (not split_days or split_days[-1] < last_elec) and await self._spend_call(today):
            fetch = self._fetch_curve_chunk if self.manual_hc else self._fetch_index_chunk
            try:
                await fetch(today - timedelta(days=7), today)
                self.errors["hc_hp"] = None
            except EnedisBlocked as err:
                self._mark_blocked(err)
            except EnedisNoData as err:
                self.errors["hc_hp"] = (
                    "Courbe de charge indisponible : activez l'enregistrement de la consommation "
                    "horaire dans votre espace Enedis" if self.manual_hc
                    else f"Pas d'index par période tarifaire ({err})"
                )
            except EnedisError as err:
                self.errors["hc_hp"] = str(err)
                _LOGGER.warning("Découpage HC/HP : %s", err)
        return changed

    def _mark_blocked(self, err: Exception) -> None:
        """Blocage Cloudflare : on arrête TOUT appel jusqu'à une relance manuelle."""
        when = dt_util.now()
        self.raw["enedis_bloque"] = when.isoformat()
        self.errors["enedis"] = (
            f"{err}. Conso API a bloqué ton adresse IP : plus aucune requête n'est envoyée."
        )
        _LOGGER.error(
            "Conso API a bloqué l'adresse IP (%s). L'intégration n'enverra plus aucune "
            "requête jusqu'à une relance manuelle. Voir https://conso.boris.sh/blocage-ip",
            err,
        )
        self._raise_blocked_issue()

    def _raise_blocked_issue(self) -> None:
        since = datetime.fromisoformat(self.raw["enedis_bloque"])
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            "conso_api_bloquee",
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="conso_api_bloquee",
            translation_placeholders={"date": since.strftime("%d/%m/%Y")},
            learn_more_url="https://conso.boris.sh/blocage-ip",
        )

    async def async_unblock_enedis(self) -> None:
        self.raw.pop("enedis_bloque", None)
        self.raw.pop("enedis_dernier_essai", None)
        ir.async_delete_issue(self.hass, DOMAIN, "conso_api_bloquee")
        await self._save()

    def _stored_split_days(self) -> list[str]:
        if self.manual_hc:
            return sorted(self.raw["curve_hc"])
        days: set[str] = set()
        for values in (self.raw.get("index") or {}).values():
            days |= set(values)
        return sorted(days)

    async def _fetch_curve_chunk(self, start: date, end: date) -> int:
        """Mode manuel : courbe de charge classée selon les plages saisies."""
        assert self._enedis
        days = await self._enedis.curve(start, end, self.hc_ranges)
        stored = 0
        for day, value in days.items():
            if value.points >= 0.95 * value.expected:  # jour complet seulement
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
            _LOGGER.info("Option tarifaire modifiée : l'historique HC/HP repart de zéro")
            self.raw["index"] = {}
            known.clear()
        stored = 0
        for cid, c in classes.items():
            known[cid] = {"label": c["label"], "kind": c["kind"]}
            values = self.raw["index"].setdefault(cid, {})
            stored += sum(1 for d in c["values"] if d not in values)
            values.update(c["values"])
        if calendar:
            self.raw["index_calendrier"] = calendar
        return stored

    # ------------------------------------------------------------------- GRDF

    def _grdf_logins_today(self, today: date) -> int:
        budget = self.raw.get("grdf_connexions") or {}
        return int(budget.get("count", 0)) if budget.get("date") == today.isoformat() else 0

    async def _update_grdf(self, today: date) -> bool:
        """Connexion à l'espace client GRDF : 2 par jour au maximum, 8 h d'écart minimum."""
        if self.raw.get("grdf_bloque"):
            self.errors["grdf"] = (
                "Identifiants GRDF refusés : plus aucune connexion n'est tentée. "
                "Corrigez-les puis lancez l'action « Mettre à jour » avec « Forcer GRDF »."
            )
            if not self.force_grdf:
                return False
            self.raw.pop("grdf_bloque", None)
        data: dict[str, float] = self.raw[SERIES_GAS]
        now = dt_util.now()
        # Déjà récupéré aujourd'hui : on ne rappelle pas GRDF avant demain (même en forçant)
        if self.raw.get("grdf_recupere_le") == today.isoformat():
            self.force_grdf = False
            return False
        if not self.force_grdf:
            # GRDF publie au mieux J-2 : inutile de se connecter si on l'a déjà
            if data and max(data) >= (today - timedelta(days=2)).isoformat():
                return False
            last_try = self.raw.get("grdf_last_try")
            if last_try and now - datetime.fromisoformat(last_try) < timedelta(
                hours=GRDF_MIN_HOURS_BETWEEN_LOGINS
            ):
                return False
        self.force_grdf = False
        if self._grdf_logins_today(today) >= GRDF_MAX_LOGINS_PER_DAY:
            return False
        # Enregistré AVANT la connexion : un plantage ou un redémarrage ne fait pas recommencer
        self.raw["grdf_connexions"] = {"date": today.isoformat(), "count": self._grdf_logins_today(today) + 1}
        self.raw["grdf_last_try"] = now.isoformat()
        await self._save()

        if not data or not self.raw.get("gaz_history_done"):
            start = today - timedelta(days=GRDF_HISTORY_DAYS)  # une seule connexion pour l'historique
        else:
            start = date.fromisoformat(max(data)) - timedelta(days=14)
        try:
            energy, volume = await self.hass.async_add_executor_job(
                fetch_daily,
                self.entry.data[CONF_GRDF_USERNAME],
                self.entry.data[CONF_GRDF_PASSWORD],
                self.entry.data[CONF_GRDF_PCE],
                start,
                today,
            )
        except GrdfAuthError:
            # Ne pas insister avec un mauvais mot de passe : risque de verrouillage du compte
            self.raw["grdf_bloque"] = now.isoformat()
            await self._save()
            raise
        data.update(energy)
        self.raw["gaz_m3"].update(volume)
        self.raw["gaz_history_done"] = True
        self.raw["grdf_recupere_le"] = today.isoformat()
        _LOGGER.debug("GRDF : %d jours reçus", len(energy))
        return True
