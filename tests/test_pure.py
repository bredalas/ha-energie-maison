"""Tests des modules sans dépendance à Home Assistant."""
import importlib.util
import sys
import types
from datetime import date, timedelta
from pathlib import Path

import pytest

PKG = Path(__file__).parents[1] / "custom_components" / "energie_maison"
# Charge const/enedis/analysis/grdf sans exécuter __init__ (qui importe HA)
pkg = types.ModuleType("em")
pkg.__path__ = [str(PKG)]
sys.modules["em"] = pkg
for name in ("const", "enedis", "analysis", "grdf", "med"):
    spec = importlib.util.spec_from_file_location(f"em.{name}", PKG / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"em.{name}"] = mod
    spec.loader.exec_module(mod)

from em import analysis as A  # noqa: E402
from em import enedis as E  # noqa: E402
from em import grdf as G  # noqa: E402
from em import med as M  # noqa: E402
from em.const import CMP_LAST_MONTH_YOY, CMP_MONTH, CMP_MONTH_YOY, CMP_WEEK, CMP_YEAR  # noqa: E402


def test_hc_parse():
    r = E.parse_hc_ranges("01:30-07:30; 12:30-14:30")
    assert [str(x) for x in r] == ["01:30-07:30", "12:30-14:30"]
    assert E.parse_hc_ranges("22h-6h")[0].contains(23 * 60)
    assert E.parse_hc_ranges("22:00-06:00")[0].contains(5 * 60 + 59)
    assert not E.parse_hc_ranges("22:00-06:00")[0].contains(6 * 60)
    assert E.parse_hc_ranges("") == []
    with pytest.raises(ValueError):
        E.parse_hc_ranges("n'importe quoi")


def test_daily_v2():
    payload = {
        "idPrm": "1", "pas": "P1D",
        "grandeur": [{"grandeurMetier": "CONS", "unite": "Wh",
                      "points": [{"v": "6261", "d": "2026-09-01"}, {"v": "4882", "d": "2026-09-02"}]}],
    }
    assert E.parse_daily(payload) == {"2026-09-01": 6.261, "2026-09-02": 4.882}


def test_daily_legacy():
    payload = {"meter_reading": {"reading_type": {"unit": "Wh"},
                                 "interval_reading": [{"value": "1000", "date": "2023-01-01"}]}}
    assert E.parse_daily(payload) == {"2023-01-01": 1.0}


def _curve(day: date, watts: float, fmt: str):
    pts = []
    start = E.datetime.combine(day, E.time(), E.PARIS)
    for i in range(1, 49):
        end = start + timedelta(minutes=30 * i)
        pts.append({"v": str(watts), "d": end.strftime(fmt)})
    return {"pas": "PT30M", "grandeur": [{"grandeurMetier": "CONS", "unite": "W", "points": pts}]}


@pytest.mark.parametrize("fmt", ["%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S%z"])
def test_curve_split(fmt):
    days = E.parse_curve(_curve(date(2026, 12, 1), 1000, fmt), E.parse_hc_ranges("22:00-06:00"))
    d = days["2026-12-01"]
    assert d.points == 48 and d.expected == 48
    assert d.hc == pytest.approx(8.0)  # 8 h à 1 kW
    assert d.hp == pytest.approx(16.0)


def test_curve_dst_day():
    days = E.parse_curve(_curve(date(2026, 10, 25), 1000, "%Y-%m-%dT%H:%M:%S%z"), [])
    assert days["2026-10-25"].expected == 50  # journée de 25 h


def _series(start: date, n: int, f):
    return {(start + timedelta(days=i)).isoformat(): f(i) for i in range(n)}


def test_compare_month_and_year():
    s = _series(date(2025, 1, 1), 718, lambda i: 10.0)  # jusqu'au 19/12/2026
    for d in list(s):
        if d.startswith("2026-12"):
            s[d] = 12.0
    r = A.compare(s, CMP_MONTH, 5)
    assert r["jours_compares"] == 19 and r["pourcentage"] == 20.0 and r["tendance"] == "hausse"
    assert r["periode"] == "du 01/12/2026 au 19/12/2026"
    assert r["periode_reference"] == "du 01/11/2026 au 19/11/2026"
    assert A.compare(s, CMP_MONTH_YOY, 5)["pourcentage"] == 20.0
    assert A.compare(s, CMP_WEEK, 5)["tendance"] == "stable"
    lm = A.compare(s, CMP_LAST_MONTH_YOY, 5)
    assert lm["periode"] == "du 01/11/2026 au 30/11/2026" and lm["pourcentage"] == 0.0
    assert A.compare(s, CMP_YEAR, 5)["pourcentage"] > 0


def test_compare_missing_history():
    s = _series(date(2026, 12, 1), 19, lambda i: 5.0)
    r = A.compare(s, CMP_MONTH_YOY, 5)
    assert r["pourcentage"] is None and r["jours_compares"] == 0


def test_month_31_vs_30():
    s = _series(date(2026, 11, 1), 61, lambda i: 1.0)  # jusqu'au 31/12
    r = A.compare(s, CMP_MONTH, 5)
    assert r["jours_compares"] == 30 and r["pourcentage"] == 0.0


def test_build_series_split_and_cost():
    raw = {
        "electricite": {"2026-12-01": 20.0, "2026-12-02": 10.0},
        "curve_hp": {"2026-12-01": 12.0},
        "curve_hc": {"2026-12-01": 6.0},
        "gaz": {"2026-12-01": 30.0, "2026-12-02": 25.0},
    }
    out = A.build_series(raw, A.Prices(hp=0.2, hc=0.15, gas=0.1), True)
    assert out["electricite_hc"]["2026-12-01"] == pytest.approx(6.667, abs=1e-3)
    assert out["electricite_hp"]["2026-12-01"] + out["electricite_hc"]["2026-12-01"] == pytest.approx(20)
    assert out["total"] == {"2026-12-01": 50.0, "2026-12-02": 35.0}
    assert list(out["cout"]) == ["2026-12-01"]  # 2/12 sans découpage → coût inconnu
    summary = A.summarize(out, 5)
    assert summary["part_hc_mois"] == pytest.approx(33.3, abs=0.2)


def test_grdf_rows():
    rows = [
        {"time_period": "18/12/2026", "energy_kwh": 41.2, "volume_m3": 3.7},
        {"time_period": "19/12/2026", "energy_kwh": None, "volume_m3": 2.0, "converter_factor_kwh/m3": 11.2},
        {"time_period": "", "energy_kwh": 1},
    ]
    energy, volume = G.parse_daily_rows(rows)
    assert energy == {"2026-12-18": 41.2, "2026-12-19": 22.4}
    assert volume["2026-12-18"] == 3.7


def _index_payload(days, hc_part=1 / 3, totals=None, end_of_day=False):
    """Index cumulés en Wh, calendrier fournisseur HP/HC + calendrier distributeur."""
    hp_vals, hc_vals, dist = [], [], []
    hp = hc = 0.0
    for d in days:
        total = (totals or {}).get(d, 10.0)
        if end_of_day:
            hp += total * (1 - hc_part) * 1000
            hc += total * hc_part * 1000
        hp_vals.append({"d": d, "v": str(round(hp))})
        hc_vals.append({"d": d, "v": str(round(hc))})
        dist.append({"d": d, "v": "1"})
        if not end_of_day:
            hp += total * (1 - hc_part) * 1000
            hc += total * hc_part * 1000
    return {"contexte": [{"grandeur": [{"grandeurMetier": "CONS", "unite": "Wh", "calendrier": [
        {"libelleCalendrier": "Calendrier distributeur", "classeTemporelle": [
            {"idClasseTemporelle": "HPH", "libelleClasseTemporelle": "Heures pleines saison haute", "valeur": dist},
            {"idClasseTemporelle": "HCH", "libelleClasseTemporelle": "Heures creuses saison haute", "valeur": dist},
            {"idClasseTemporelle": "HPB", "libelleClasseTemporelle": "Heures pleines saison basse", "valeur": dist},
            {"idClasseTemporelle": "HCB", "libelleClasseTemporelle": "Heures creuses saison basse", "valeur": dist}]},
        {"libelleCalendrier": "Calendrier fournisseur", "classeTemporelle": [
            {"idClasseTemporelle": "HP", "libelleClasseTemporelle": "Heures Pleines", "valeur": hp_vals},
            {"idClasseTemporelle": "HC", "libelleClasseTemporelle": "Heures Creuses", "valeur": hc_vals}]},
    ]}]}]}


@pytest.mark.parametrize("end_of_day", [False, True])
def test_index_split(end_of_day):
    days = [f"2026-12-{i:02d}" for i in range(1, 11)]
    totals = {d: 8.0 + i for i, d in enumerate(days)}  # conso différente chaque jour
    cal, classes = E.parse_index(_index_payload(days, totals=totals, end_of_day=end_of_day))
    assert cal == "Calendrier fournisseur"
    assert {k: v["kind"] for k, v in classes.items()} == {"HP": "hp", "HC": "hc"}
    assert E.option_name(classes) == "Heures pleines / Heures creuses"
    hp, hc, shift = E.split_from_index(classes, totals)
    assert shift == (1 if end_of_day else 0)
    assert hc["2026-12-05"] == pytest.approx(12 / 3, abs=1e-3)
    assert hp["2026-12-05"] == pytest.approx(12 * 2 / 3, abs=1e-3)


def test_index_base_and_tempo():
    base = {"contexte": [{"grandeur": [{"unite": "Wh", "calendrier": [{"libelleCalendrier": "Calendrier fournisseur",
            "classeTemporelle": [{"idClasseTemporelle": "BASE", "libelleClasseTemporelle": "Base",
                                  "valeur": [{"d": "2026-12-01", "v": "100"}]}]}]}]}]}
    _, classes = E.parse_index(base)
    assert E.option_name(classes) == "Base" and classes["BASE"]["kind"] == "base"
    tempo_ids = ["HCJB", "HPJB", "HCJW", "HPJW", "HCJR", "HPJR"]
    kinds = {i: E.classify(i, "", 6) for i in tempo_ids}
    assert [kinds[i] for i in tempo_ids] == ["hc", "hp"] * 3
    assert E.option_name({i: {"kind": k, "label": i} for i, k in kinds.items()}) == "Tempo"


CLOUDFLARE_PAGE = """<!DOCTYPE html>
<!--[if lt IE 7]> <html class="no-js ie6 oldie" lang="en-US"> <![endif]-->
<head><title>Attention Required! | Cloudflare</title></head><body>cloudflare ray id</body></html>"""


def test_error_messages():
    msg, html = E.describe_error(403, CLOUDFLARE_PAGE)
    assert html and msg == "HTTP 403 : Attention Required! | Cloudflare – protection Cloudflare de Conso API"
    assert "<" not in msg
    assert E.describe_error(401, '{"message": "Invalid token"}') == ("HTTP 401 : Invalid token", False)


def test_merge_and_next_change():
    from datetime import datetime as dt
    r = E.parse_hc_ranges("12:30-14:30; 01:30-07:30")
    assert [str(x) for x in E.merge_ranges(r)] == ["01:30-07:30", "12:30-14:30"]
    # Plages qui se touchent / se chevauchent / passent minuit
    assert [str(x) for x in E.merge_ranges(E.parse_hc_ranges("22:00-00:00; 00:00-06:00"))] == ["22:00-06:00"]
    assert [str(x) for x in E.merge_ranges(E.parse_hc_ranges("23:00-02:00; 01:00-06:30"))] == ["23:00-06:30"]
    assert E.range_minutes(E.merge_ranges(E.parse_hc_ranges("22:00-06:00"))[0]) == 480
    now = dt(2026, 12, 21, 9, 0, tzinfo=E.PARIS)
    assert E.next_change(now, r) == dt(2026, 12, 21, 12, 30, tzinfo=E.PARIS)
    assert E.next_change(dt(2026, 12, 21, 15, 0, tzinfo=E.PARIS), r) == dt(2026, 12, 22, 1, 30, tzinfo=E.PARIS)
    assert E.is_off_peak(dt(2026, 12, 21, 13, 0, tzinfo=E.PARIS), r)
    assert E.next_change(now, []) is None


def test_med_offpeak_formats():
    winter_day, summer_day = date(2026, 12, 21), date(2027, 6, 1)
    contract = {"data": {"situation_contrat": [{"segment": "C5"}],
                         "comptage": {"relais": {"plageHeuresCreuses": "HC (00H50-06H50;14H20-16H20)"}}}}
    text, raw = M.offpeak_from_contract(contract, winter_day)
    assert text == "00:50-06:50; 14:20-16:20" and raw.startswith("HC")
    assert [str(r) for r in E.parse_hc_ranges(text)] == ["00:50-06:50", "14:20-16:20"]
    assert M.offpeak_from_value("HC (22H00-6H00)", winter_day) == "22:00-06:00"
    seasonal = {"hiver": "HC (21H30-03H30;12H00-14H00)", "ete": "HC (23H00-04H00;11H00-14H00)"}
    assert M.offpeak_from_value(seasonal, winter_day) == "21:30-03:30; 12:00-14:00"
    assert M.offpeak_from_value(seasonal, summer_day) == "23:00-04:00; 11:00-14:00"
    old = {"customer": {"usage_points": [{"contracts": {"offpeak_hours": "HC (22H30-6H30)"}}]}}
    assert M.offpeak_from_contract(old, winter_day)[0] == "22:30-06:30"
    assert M.offpeak_from_contract({"data": {"comptage": {}}}, winter_day)[0] is None
