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
for name in ("const", "enedis", "analysis", "grdf"):
    spec = importlib.util.spec_from_file_location(f"em.{name}", PKG / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"em.{name}"] = mod
    spec.loader.exec_module(mod)

from em import analysis as A  # noqa: E402
from em import enedis as E  # noqa: E402
from em import grdf as G  # noqa: E402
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
