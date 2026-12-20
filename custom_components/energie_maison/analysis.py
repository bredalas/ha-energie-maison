"""Calculs purs (sans Home Assistant) : séries dérivées, comparaisons, agrégats.

Toutes les séries sont des dict {"AAAA-MM-JJ": valeur du jour}.
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from .const import (
    CMP_LAST_MONTH_YOY,
    CMP_MONTH,
    CMP_MONTH_YOY,
    CMP_WEEK,
    CMP_YEAR,
    SERIES_COST,
    SERIES_ELEC,
    SERIES_GAS,
    SERIES_HC,
    SERIES_HP,
    SERIES_TOTAL,
    TREND_DOWN,
    TREND_STABLE,
    TREND_UP,
)

Series = dict[str, float]

MOIS = [
    "janvier", "février", "mars", "avril", "mai", "juin", "juillet",
    "août", "septembre", "octobre", "novembre", "décembre",
]


@dataclass
class Prices:
    hp: float | None = None  # €/kWh (ou prix Base si pas d'heures creuses)
    hc: float | None = None
    gas: float | None = None


# --------------------------------------------------------------------------
# Séries dérivées
# --------------------------------------------------------------------------

def split_hp_hc(total: Series, curve_hp: Series, curve_hc: Series) -> tuple[Series, Series]:
    """Recale HP/HC de la courbe sur le total quotidien officiel.

    La courbe de charge (puissances moyennes) diffère légèrement du relevé
    quotidien : on garde la proportion HC/HP de la courbe et on l'applique
    au total, pour que HP + HC = total exactement.
    """
    hp: Series = {}
    hc: Series = {}
    for day, value in total.items():
        c_hp, c_hc = curve_hp.get(day), curve_hc.get(day)
        if c_hp is None or c_hc is None:
            continue
        s = c_hp + c_hc
        if s <= 0:
            hp[day], hc[day] = 0.0, 0.0
            continue
        hc[day] = round(value * c_hc / s, 3)
        hp[day] = round(value - hc[day], 3)
    return hp, hc


def build_series(raw: dict[str, Series], prices: Prices, has_hc: bool) -> dict[str, Series]:
    """raw contient electricite, curve_hp, curve_hc, gaz -> séries finales."""
    elec = raw.get(SERIES_ELEC, {})
    gas = raw.get(SERIES_GAS, {})
    out: dict[str, Series] = {SERIES_ELEC: dict(elec), SERIES_GAS: dict(gas)}

    if has_hc:
        hp, hc = split_hp_hc(elec, raw.get("curve_hp", {}), raw.get("curve_hc", {}))
        out[SERIES_HP], out[SERIES_HC] = hp, hc
    else:
        out[SERIES_HP], out[SERIES_HC] = {}, {}

    # Total : uniquement les jours où les deux énergies sont connues
    # (si une seule énergie est configurée, total = celle-ci).
    if elec and gas:
        total = {d: round(elec[d] + gas[d], 3) for d in elec.keys() & gas.keys()}
    else:
        total = dict(elec or gas)
    out[SERIES_TOTAL] = total

    # Coût (hors abonnement)
    cost: Series = {}
    p_hp = prices.hp
    p_hc = prices.hc if prices.hc is not None else prices.hp
    elec_cost: Series = {}
    if p_hp is not None:
        for d, v in elec.items():
            if has_hc and d in out[SERIES_HC]:
                elec_cost[d] = out[SERIES_HP][d] * p_hp + out[SERIES_HC][d] * p_hc
            elif not has_hc:
                elec_cost[d] = v * p_hp
            # jour sans découpage HC/HP : coût inconnu plutôt que faux
    gas_cost: Series = {}
    if prices.gas is not None:
        gas_cost = {d: v * prices.gas for d, v in gas.items()}
    if elec_cost and gas_cost:
        cost = {d: elec_cost[d] + gas_cost[d] for d in elec_cost.keys() & gas_cost.keys()}
    else:
        cost = elec_cost or gas_cost
    out[SERIES_COST] = {d: round(v, 3) for d, v in cost.items()}
    return out


# --------------------------------------------------------------------------
# Comparaisons
# --------------------------------------------------------------------------

def _d(s: str) -> date:
    return date.fromisoformat(s)


def last_day(series: Series) -> date | None:
    return _d(max(series)) if series else None


def _shift_year(day: date, years: int = -1) -> date:
    try:
        return day.replace(year=day.year + years)
    except ValueError:  # 29 février
        return day.replace(year=day.year + years, day=28)


def _prev_month_start(day: date) -> date:
    first = day.replace(day=1)
    return (first - timedelta(days=1)).replace(day=1)


def _month_end(day: date) -> date:
    return day.replace(day=calendar.monthrange(day.year, day.month)[1])


def _windows(kind: str, ref: date) -> tuple[date, date, date, date] | None:
    """(début, fin, début_ref, fin_ref) – bornes incluses."""
    if kind == CMP_MONTH:
        start = ref.replace(day=1)
        p_start = _prev_month_start(ref)
        return start, ref, p_start, _month_end(p_start)
    if kind == CMP_MONTH_YOY:
        start = ref.replace(day=1)
        p_start = _shift_year(start)
        return start, ref, p_start, _month_end(p_start)
    if kind == CMP_WEEK:
        return ref - timedelta(days=6), ref, ref - timedelta(days=13), ref - timedelta(days=7)
    if kind == CMP_LAST_MONTH_YOY:
        month = ref.replace(day=1) if ref == _month_end(ref) else _prev_month_start(ref)
        p_start = _shift_year(month)
        return month, _month_end(month), p_start, _month_end(p_start)
    if kind == CMP_YEAR:
        start = ref.replace(month=1, day=1)
        p_start = start.replace(year=start.year - 1)
        return start, ref, p_start, p_start.replace(month=12, day=31)
    return None


def trend_of(pct: float | None, threshold: float) -> str | None:
    if pct is None:
        return None
    if pct > threshold:
        return TREND_UP
    if pct < -threshold:
        return TREND_DOWN
    return TREND_STABLE


def _fmt(day: date) -> str:
    return day.strftime("%d/%m/%Y")


def compare(series: Series, kind: str, threshold: float, ref: date | None = None) -> dict[str, Any] | None:
    """Compare deux périodes jour à jour (seuls les jours connus des deux côtés comptent)."""
    ref = ref or last_day(series)
    if ref is None:
        return None
    win = _windows(kind, ref)
    if win is None:
        return None
    start, end, p_start, p_end = win
    length = (end - start).days + 1
    cur_sum = ref_sum = 0.0
    pairs = 0
    for i in range(length):
        cur_day = start + timedelta(days=i)
        prev_day = p_start + timedelta(days=i)
        if prev_day > p_end:
            break  # ex. 31 décembre comparé à novembre (30 jours)
        cur_v = series.get(cur_day.isoformat())
        prev_v = series.get(prev_day.isoformat())
        if cur_v is None or prev_v is None:
            continue
        cur_sum += cur_v
        ref_sum += prev_v
        pairs += 1

    used_end = min(end, start + timedelta(days=(p_end - p_start).days))
    result: dict[str, Any] = {
        "periode": f"du {_fmt(start)} au {_fmt(end)}",
        "periode_reference": f"du {_fmt(p_start)} au {_fmt(p_start + (used_end - start))}",
        "jours_compares": pairs,
        "jours_periode": length,
        "valeur": round(cur_sum, 2),
        "reference": round(ref_sum, 2),
        "difference": round(cur_sum - ref_sum, 2),
        "pourcentage": None,
        "tendance": None,
    }
    # Au moins la moitié des jours doivent être comparables
    if pairs == 0 or pairs * 2 < min(length, (p_end - p_start).days + 1) or ref_sum <= 0:
        return result
    pct = (cur_sum - ref_sum) / ref_sum * 100
    result["pourcentage"] = round(pct, 1)
    result["tendance"] = trend_of(pct, threshold)
    return result


# --------------------------------------------------------------------------
# Agrégats pour la carte
# --------------------------------------------------------------------------

def monthly(series: Series) -> dict[str, float]:
    out: dict[str, float] = {}
    for d, v in series.items():
        key = d[:7]
        out[key] = out.get(key, 0.0) + v
    return {k: round(v, 2) for k, v in sorted(out.items())}


def month_to_date(series: Series, ref: date | None) -> float | None:
    if ref is None:
        return None
    prefix = ref.strftime("%Y-%m")
    values = [v for d, v in series.items() if d.startswith(prefix) and d <= ref.isoformat()]
    return round(sum(values), 2) if values else None


def last_days(series: Series, ref: date | None, count: int) -> list[list[Any]]:
    if ref is None:
        return []
    out = []
    for i in range(count - 1, -1, -1):
        d = (ref - timedelta(days=i)).isoformat()
        out.append([d, series.get(d)])
    return out


ALL_SERIES = (SERIES_ELEC, SERIES_HP, SERIES_HC, SERIES_GAS, SERIES_TOTAL, SERIES_COST)
ALL_COMPARISONS = (CMP_MONTH, CMP_MONTH_YOY, CMP_WEEK, CMP_LAST_MONTH_YOY, CMP_YEAR)


def summarize(series: dict[str, Series], threshold: float) -> dict[str, Any]:
    """Tout ce dont les capteurs et la carte ont besoin."""
    summary: dict[str, Any] = {"series": {}}
    for key in ALL_SERIES:
        s = series.get(key) or {}
        ref = last_day(s)
        summary["series"][key] = {
            "dernier_jour": ref.isoformat() if ref else None,
            "valeur_dernier_jour": s.get(ref.isoformat()) if ref else None,
            "mois_en_cours": month_to_date(s, ref),
            "comparaisons": {k: compare(s, k, threshold, ref) for k in ALL_COMPARISONS},
            "mensuel": monthly(s),
            "quotidien": last_days(s, ref, 45),
        }
    # Part des heures creuses sur le mois en cours
    hc = summary["series"][SERIES_HC]["mois_en_cours"]
    hp = summary["series"][SERIES_HP]["mois_en_cours"]
    summary["part_hc_mois"] = (
        round(hc / (hc + hp) * 100, 1) if hc is not None and hp is not None and hc + hp > 0 else None
    )
    return summary
