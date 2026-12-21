"""Client Enedis via Conso API (https://conso.boris.sh).

Conso API relaie l'API Enedis « Mesure synchrone V2 » (en service depuis
novembre 2026). Réponse type :

    {"idPrm": "...", "pas": "P1D",
     "grandeur": [{"grandeurMetier": "CONS", "unite": "Wh",
                   "points": [{"v": "6261", "d": "2026-09-01"}, ...]}]}

Le parseur accepte aussi l'ancien format (meter_reading.interval_reading)
pour rester robuste si la passerelle change encore.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp

from .const import CONSO_API_URL

_LOGGER = logging.getLogger(__name__)
PARIS = ZoneInfo("Europe/Paris")

TYPE_DAILY = "consommation_quotidienne"
TYPE_CURVE = "courbe_de_charge_consommation"
TYPE_INDEX = "index_consommation"


class EnedisError(Exception):
    """Erreur générique Enedis."""


class EnedisAuthError(EnedisError):
    """Jeton refusé ou pas d'accès au PRM."""


class EnedisNoData(EnedisError):
    """Pas de données pour la période (ex. courbe de charge non activée)."""


class EnedisBlocked(EnedisError):
    """Requête refusée par la protection anti-abus de Conso API (temporaire)."""


def describe_error(status: int, text: str) -> tuple[str, bool]:
    """Message lisible pour une réponse en erreur -> (message, page HTML ?)."""
    body = (text or "").strip()
    if body.startswith("<") or "<html" in body[:500].lower():
        title = re.search(r"<title[^>]*>(.*?)</title>", body, re.S | re.I)
        label = re.sub(r"\s+", " ", title.group(1)).strip() if title else "page d'erreur"
        if "cloudflare" in body.lower():
            label += " – protection Cloudflare de Conso API"
        return f"HTTP {status} : {label}", True
    try:
        data = json.loads(body)
    except ValueError:
        return f"HTTP {status} : {body[:150]}", False
    if isinstance(data, dict):
        for key in ("message", "error_description", "error", "detail"):
            if data.get(key):
                return f"HTTP {status} : {str(data[key])[:150]}", False
    return f"HTTP {status} : {body[:150]}", False


# --------------------------------------------------------------------------
# Heures creuses
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class HcRange:
    start: int  # minutes depuis minuit
    end: int

    def contains(self, minute: int) -> bool:
        if self.start <= self.end:
            return self.start <= minute < self.end
        return minute >= self.start or minute < self.end  # passe minuit

    def __str__(self) -> str:
        return f"{self.start // 60:02d}:{self.start % 60:02d}-{self.end // 60:02d}:{self.end % 60:02d}"


_RANGE_RE = re.compile(r"^\s*(\d{1,2})[:hH](\d{2})?\s*-\s*(\d{1,2})[:hH]?(\d{2})?\s*$")


def parse_hc_ranges(text: str | None) -> list[HcRange]:
    """« 22:00-06:00 » ou « 01:30-07:30; 12:30-14:30 » -> plages.

    Chaîne vide = pas d'heures creuses (option Base). Lève ValueError si invalide.
    """
    if not text or not text.strip():
        return []
    ranges: list[HcRange] = []
    for part in re.split(r"[;,/]| et ", text):
        if not part.strip():
            continue
        m = _RANGE_RE.match(part)
        if not m:
            raise ValueError(f"Plage invalide : {part.strip()!r}")
        h1, m1, h2, m2 = (int(x) if x else 0 for x in m.groups())
        if h1 > 24 or h2 > 24 or m1 > 59 or m2 > 59:
            raise ValueError(f"Heure invalide : {part.strip()!r}")
        start, end = (h1 * 60 + m1) % 1440, (h2 * 60 + m2) % 1440
        if start == end:
            raise ValueError(f"Plage vide : {part.strip()!r}")
        ranges.append(HcRange(start, end))
    return ranges


def is_off_peak(local_dt: datetime, ranges: list[HcRange]) -> bool:
    minute = local_dt.hour * 60 + local_dt.minute
    return any(r.contains(minute) for r in ranges)


def merge_ranges(ranges: list[HcRange]) -> list[HcRange]:
    """Fusionne les plages qui se chevauchent ou se touchent (ex. 22:00-00:00 + 00:00-06:00)."""
    if not ranges:
        return []
    minutes = [any(r.contains(m) for r in ranges) for m in range(1440)]
    if all(minutes):
        return [HcRange(0, 0)]  # journée entière (range_minutes = 1440)
    # Commencer à une minute HP pour ne pas couper une plage qui passe minuit
    origin = minutes.index(False)
    merged: list[HcRange] = []
    start = None
    for i in range(1, 1441):
        m = (origin + i) % 1440
        if minutes[m] and start is None:
            start = m
        elif not minutes[m] and start is not None:
            merged.append(HcRange(start, m))
            start = None
    return sorted(merged, key=lambda r: r.start)


def range_minutes(r: HcRange) -> int:
    return (r.end - r.start) % 1440 or 1440


def next_change(now: datetime, ranges: list[HcRange]) -> datetime | None:
    """Prochaine bascule HC <-> HP après `now` (heure locale de `now`)."""
    merged = merge_ranges(ranges)
    if not merged or (len(merged) == 1 and range_minutes(merged[0]) >= 1440):
        return None
    tz = now.tzinfo
    candidates = []
    for day_offset in (0, 1, 2):
        day = now.date() + timedelta(days=day_offset)
        for r in merged:
            for minute in (r.start, r.end):
                t = datetime.combine(day, time(minute // 60 % 24, minute % 60), tz)
                if t > now:
                    candidates.append(t)
    return min(candidates) if candidates else None


# --------------------------------------------------------------------------
# Parsing des réponses
# --------------------------------------------------------------------------

_DURATION_RE = re.compile(r"^P(?:T)?(?:(\d+)H)?(?:(\d+)M)?$")


def _duration_minutes(pas: Any) -> int | None:
    if not isinstance(pas, str):
        return None
    if pas == "P1D":
        return 1440
    m = _DURATION_RE.match(pas.upper())
    if not m or not (m.group(1) or m.group(2)):
        return None
    return int(m.group(1) or 0) * 60 + int(m.group(2) or 0)


def _extract_points(payload: dict[str, Any]) -> tuple[list[tuple[str, float]], str, int | None]:
    """Renvoie ([(date_str, valeur)], unité, pas_minutes)."""
    if not isinstance(payload, dict):
        raise EnedisError("Réponse inattendue")

    # Nouveau format « Mesure synchrone V2 »
    grandeurs = payload.get("grandeur")
    if isinstance(grandeurs, dict):
        grandeurs = [grandeurs]
    if isinstance(grandeurs, list) and grandeurs:
        grandeur = next(
            (g for g in grandeurs if str(g.get("grandeurMetier", "")).upper() == "CONS"),
            grandeurs[0],
        )
        unit = str(grandeur.get("unite") or "")
        step = _duration_minutes(payload.get("pas") or grandeur.get("pas"))
        points = []
        for p in grandeur.get("points") or []:
            raw_v = p.get("v", p.get("valeur"))
            raw_d = p.get("d", p.get("date"))
            if raw_v in (None, "") or raw_d is None:
                continue
            try:
                points.append((str(raw_d), float(raw_v)))
            except (TypeError, ValueError):
                continue
            if step is None and p.get("p"):
                step = _duration_minutes(p.get("p"))
        return points, unit, step

    # Ancien format « Metering data V5 »
    reading = payload.get("meter_reading", payload)
    intervals = reading.get("interval_reading")
    if isinstance(intervals, list):
        unit = str((reading.get("reading_type") or {}).get("unit") or "")
        step = None
        points = []
        for p in intervals:
            try:
                points.append((str(p["date"]), float(p["value"])))
            except (KeyError, TypeError, ValueError):
                continue
            if step is None:
                step = _duration_minutes(p.get("interval_length"))
        return points, unit, step

    raise EnedisError(f"Format de réponse inconnu (clés : {list(payload)[:8]})")


def _to_kwh(value: float, unit: str) -> float:
    u = unit.lower()
    if u == "kwh":
        return value
    if u in ("mwh",):
        return value * 1000
    return value / 1000  # Wh par défaut


def parse_daily(payload: dict[str, Any]) -> dict[str, float]:
    """Consommation quotidienne -> {"AAAA-MM-JJ": kWh}."""
    points, unit, _ = _extract_points(payload)
    out: dict[str, float] = {}
    for raw_d, value in points:
        if value < 0:
            continue
        out[raw_d[:10]] = round(_to_kwh(value, unit or "Wh"), 3)
    return out


def _parse_ts(raw: str, tz: tzinfo) -> datetime | None:
    raw = raw.strip().replace(" ", "T")
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


@dataclass
class CurveDay:
    hp: float = 0.0
    hc: float = 0.0
    points: int = 0
    expected: int = 48


def parse_curve(
    payload: dict[str, Any],
    ranges: list[HcRange],
    tz: tzinfo = PARIS,
) -> dict[str, CurveDay]:
    """Courbe de charge (puissance moyenne en W) -> énergie HP/HC par jour.

    Convention Enedis : l'horodatage d'un point est la FIN de l'intervalle.
    L'intervalle est classé HC/HP selon son heure de début.
    """
    points, unit, step = _extract_points(payload)
    parsed = sorted(
        (dt, v) for dt, v in ((_parse_ts(d, tz), v) for d, v in points) if dt is not None
    )
    if not parsed:
        return {}
    days: dict[str, CurveDay] = defaultdict(CurveDay)
    prev_end: datetime | None = None
    for end, value in parsed:
        minutes = step
        if minutes is None:
            minutes = int((end - prev_end).total_seconds() // 60) if prev_end else 30
            if minutes <= 0 or minutes > 60:
                minutes = 30
        prev_end = end
        start = (end - timedelta(minutes=minutes)).astimezone(tz)
        u = unit.lower()
        if u in ("wh", "kwh"):
            energy_kwh = value / 1000 if u == "wh" else value
        else:  # W ou kW : puissance moyenne sur l'intervalle
            power_kw = value / 1000 if u in ("w", "") else value
            energy_kwh = power_kw * minutes / 60
        day = days[start.date().isoformat()]
        day.points += 1
        day.expected = max(1, round(_day_minutes(start.date(), tz) / minutes))
        if ranges and is_off_peak(start, ranges):
            day.hc += energy_kwh
        else:
            day.hp += energy_kwh
    return dict(days)


def _day_minutes(day: date, tz: tzinfo) -> int:
    """1440, ou 1380/1500 les jours de changement d'heure."""
    a = datetime.combine(day, time(), tz)
    b = datetime.combine(day + timedelta(days=1), time(), tz)
    return int((b.astimezone(ZoneInfo("UTC")) - a.astimezone(ZoneInfo("UTC"))).total_seconds() // 60)


# --------------------------------------------------------------------------
# Index par classe temporelle (option tarifaire détectée automatiquement)
# --------------------------------------------------------------------------
#
# Réponse « index_consommation » (Mesure synchrone V2) :
#   {"contexte": [{"grandeur": [{"grandeurMetier": "CONS", "unite": "Wh",
#      "calendrier": [{"libelleCalendrier": "Calendrier fournisseur",
#                      "classeTemporelle": [{"idClasseTemporelle": "HC",
#                                            "libelleClasseTemporelle": "Heures Creuses",
#                                            "valeur": [{"d": "...", "v": "12345678"}]}]}],
#      "cadranTotalisateur": {...}}]}]}
# Les valeurs sont des index cumulés : la conso d'un jour est une différence.

KIND_HC = "hc"
KIND_HP = "hp"
KIND_BASE = "base"


def classify(class_id: str, label: str, count: int) -> str:
    text = f"{class_id} {label}".upper()
    if count <= 1 or "BASE" in text:
        return KIND_BASE
    if "CREUSE" in text or re.search(r"(^|[^A-Z])HC", text) or text.startswith("HC"):
        return KIND_HC
    return KIND_HP  # HP, heures pleines, pointe, EJP…


def option_name(classes: dict[str, dict[str, str]]) -> str:
    ids = {c.upper() for c in classes}
    kinds = {c["kind"] for c in classes.values()}
    if len(classes) >= 6 or any(k.endswith(("JB", "JW", "JR")) for k in ids):
        return "Tempo"
    if kinds == {KIND_BASE}:
        return "Base"
    if kinds == {KIND_HC, KIND_HP} and len(classes) == 2:
        return "Heures pleines / Heures creuses"
    return " / ".join(c["label"] or cid for cid, c in classes.items())


def _calendar_score(cal: dict[str, Any]) -> tuple[int, int]:
    label = str(cal.get("libelleCalendrier") or "").lower()
    with_values = sum(1 for c in cal.get("classeTemporelle") or [] if c.get("valeur"))
    # Le calendrier fournisseur est celui qui est facturé
    return (1 if "fournisseur" in label else 0, with_values)


def parse_index(payload: dict[str, Any]) -> tuple[str | None, dict[str, dict[str, Any]]]:
    """-> (libellé du calendrier, {id_classe: {label, kind, values: {jour: kWh}}})."""
    grandeurs: list[dict[str, Any]] = []
    for ctx in payload.get("contexte") or []:
        grandeurs += ctx.get("grandeur") or []
    grandeurs += payload.get("grandeur") or []
    grandeur = next(
        (g for g in grandeurs if g.get("calendrier") and str(g.get("grandeurMetier", "CONS")).upper() == "CONS"),
        None,
    )
    if grandeur is None:
        raise EnedisNoData("Pas d'index par période tarifaire dans la réponse")
    unit = str(grandeur.get("unite") or "Wh")
    calendars = [c for c in grandeur["calendrier"] if c.get("classeTemporelle")]
    if not calendars:
        raise EnedisNoData("Calendrier tarifaire vide")
    cal = max(calendars, key=_calendar_score)
    raw_classes = [c for c in cal["classeTemporelle"] if c.get("valeur")]
    classes: dict[str, dict[str, Any]] = {}
    for c in raw_classes:
        cid = str(c.get("idClasseTemporelle") or c.get("libelleClasseTemporelle") or f"C{len(classes)+1}")
        label = str(c.get("libelleClasseTemporelle") or cid)
        values: dict[str, float] = {}
        for p in c.get("valeur") or []:
            try:
                values[str(p["d"])[:10]] = _to_kwh(float(p["v"]), unit)
            except (KeyError, TypeError, ValueError):
                continue
        classes[cid] = {"label": label, "kind": classify(cid, label, len(raw_classes)), "values": values}
    return cal.get("libelleCalendrier"), classes


def index_to_daily(index: dict[str, float], shift: int) -> dict[str, float]:
    """Index cumulés -> conso par jour.

    shift=0 : la conso du jour J = index(J+1) - index(J) (index relevé en début de journée)
    shift=1 : la conso du jour J = index(J) - index(J-1) (index relevé en fin de journée)
    """
    days = sorted(index)
    out: dict[str, float] = {}
    for a, b in zip(days, days[1:]):
        if (date.fromisoformat(b) - date.fromisoformat(a)).days != 1:
            continue
        diff = index[b] - index[a]
        if diff < 0:  # changement de compteur / remise à zéro
            continue
        out[b if shift else a] = round(diff, 4)
    return out


def split_from_index(
    classes: dict[str, dict[str, Any]], totals: dict[str, float]
) -> tuple[dict[str, float], dict[str, float], int | None]:
    """HP/HC par jour à partir des index. Choisit l'alignement qui colle au total quotidien."""
    best: tuple[float, int, dict[str, float], dict[str, float]] | None = None
    for shift in (0, 1):
        hp: dict[str, float] = defaultdict(float)
        hc: dict[str, float] = defaultdict(float)
        per_class = {cid: index_to_daily(c["values"], shift) for cid, c in classes.items()}
        common = set.intersection(*(set(v) for v in per_class.values())) if per_class else set()
        for cid, daily in per_class.items():
            target = hc if classes[cid]["kind"] == KIND_HC else hp
            for d in common:
                target[d] += daily[d]
        checked = [d for d in common if d in totals]
        if not checked:
            error = float("inf")
        else:
            error = sum(abs(hp[d] + hc[d] - totals[d]) for d in checked) / len(checked)
        if best is None or error < best[0]:
            best = (error, shift, dict(hp), dict(hc))
    if best is None:
        return {}, {}, None
    return best[2], best[3], best[1]


# --------------------------------------------------------------------------
# Client HTTP
# --------------------------------------------------------------------------

class ConsoApiClient:
    """Appels à Conso API (5 req/s et 10 000 req/h max, partagés)."""

    def __init__(self, session: aiohttp.ClientSession, token: str, prm: str) -> None:
        self._session = session
        self._token = token.strip()
        self._prm = prm.strip()
        self._lock = asyncio.Lock()

    async def _get(self, api_type: str, start: date, end: date) -> dict[str, Any]:
        params = {
            "pointId": self._prm,
            "dateDebut": start.isoformat(),
            "dateFin": end.isoformat(),
        }
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
            "User-Agent": "home-assistant-energie-maison",
        }
        async with self._lock:  # une requête à la fois, 1 par seconde
            for attempt in range(3):
                try:
                    async with self._session.get(
                        f"{CONSO_API_URL}/{api_type}",
                        params=params,
                        headers=headers,
                        timeout=aiohttp.ClientTimeout(total=60),
                    ) as resp:
                        text = await resp.text()
                        status = resp.status
                except (aiohttp.ClientError, asyncio.TimeoutError) as err:
                    if attempt == 2:
                        raise EnedisError(f"Conso API injoignable : {err}") from err
                    await asyncio.sleep(2 * (attempt + 1))
                    continue
                finally:
                    await asyncio.sleep(1.0)

                if status == 200:
                    try:
                        return json.loads(text)
                    except ValueError as err:
                        raise EnedisError("Réponse JSON invalide") from err
                message, is_html = describe_error(status, text)
                if is_html and status in (403, 429, 503, 520, 521, 522, 524):
                    # Page d'erreur du pare-feu, pas de l'API : on ne réessaie pas tout de suite
                    raise EnedisBlocked(message)
                if status == 429:
                    raise EnedisBlocked(message)
                if status in (401, 403):
                    raise EnedisAuthError(message)
                if status in (400, 404):
                    # 400 : pas de données (courbe non activée, dates hors historique…)
                    raise EnedisNoData(message)
                if status in (500, 502, 503, 504) and attempt < 2:
                    await asyncio.sleep(5 * (attempt + 1))
                    continue
                raise EnedisError(message)
        raise EnedisError("Échec après plusieurs tentatives")

    async def daily(self, start: date, end: date) -> dict[str, float]:
        """kWh par jour sur [start, end[."""
        return parse_daily(await self._get(TYPE_DAILY, start, end))

    async def index(self, start: date, end: date) -> tuple[str | None, dict[str, dict[str, Any]]]:
        """Index par classe temporelle sur [start, end[."""
        payload = await self._get(TYPE_INDEX, start, end)
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug("Extrait index : %s", str(payload)[:800])
        return parse_index(payload)

    async def curve(
        self, start: date, end: date, ranges: list[HcRange]
    ) -> dict[str, CurveDay]:
        """HP/HC par jour sur [start, end[ (7 jours max)."""
        payload = await self._get(TYPE_CURVE, start, end)
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug("Extrait courbe de charge : %s", str(payload)[:600])
        return parse_curve(payload, ranges)
