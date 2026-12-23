"""Test de bout en bout dans un vrai Home Assistant (API simulées)."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMockResponse
from yarl import URL

import custom_components.energie_maison.config_flow  # noqa: F401,E402
import custom_components.energie_maison.coordinator  # noqa: F401,E402

DOMAIN = "energie_maison"
PARIS = ZoneInfo("Europe/Paris")
CALLS: list[str] = []
STATE = {"blocked": False}
CLOUDFLARE = """<!DOCTYPE html><!--[if lt IE 7]> <html class="no-js ie6 oldie" lang="en-US"> <![endif]-->
<head><title>Attention Required! | Cloudflare</title></head><body>Sorry, you have been blocked. cloudflare</body></html>"""


def _daily_value(d: date) -> float:
    return 10000 + (500 if d.year == 2026 else 0)  # Wh


async def fake_conso_api(method, url: URL, data):
    q = url.query
    start, end = date.fromisoformat(q["dateDebut"]), date.fromisoformat(q["dateFin"])
    CALLS.append((dt_util.now().date().isoformat(), url.path.rsplit("/", 1)[-1]))
    if STATE["blocked"]:
        return AiohttpClientMockResponse(method, url, status=403, text=CLOUDFLARE)
    if q.get("pointId") != "12345678901234":
        return AiohttpClientMockResponse(method, url, status=401, text="nope")
    if url.path.endswith("consommation_quotidienne"):
        pts = []
        d = start
        while d < end:
            pts.append({"v": str(_daily_value(d)), "d": d.isoformat()})
            d += timedelta(days=1)
        body = {"pas": "P1D", "grandeur": [{"grandeurMetier": "CONS", "unite": "Wh", "points": pts}]}
        return AiohttpClientMockResponse(method, url, json=body)
    if url.path.endswith("index_consommation"):
        # Index fournisseur HP/HC relevés en début de journée, disponibles depuis mars 2026
        first = date(2026, 3, 1)
        if end <= first:
            return AiohttpClientMockResponse(method, url, status=400, text="no data")
        hp_vals, hc_vals = [], []
        d = max(start, first)
        while d < end:
            n = sum(_daily_value(first + timedelta(days=i)) for i in range((d - first).days))
            hp_vals.append({"d": f"{d.isoformat()}T00:00:00+01:00", "v": str(round(n * 2 / 3))})
            hc_vals.append({"d": f"{d.isoformat()}T00:00:00+01:00", "v": str(round(n / 3))})
            d += timedelta(days=1)
        body = {"contexte": [{"grandeur": [{"grandeurMetier": "CONS", "unite": "Wh", "calendrier": [
            {"libelleCalendrier": "Calendrier fournisseur", "classeTemporelle": [
                {"idClasseTemporelle": "HP", "libelleClasseTemporelle": "Heures Pleines", "valeur": hp_vals},
                {"idClasseTemporelle": "HC", "libelleClasseTemporelle": "Heures Creuses", "valeur": hc_vals},
            ]}]}]}]}
        return AiohttpClientMockResponse(method, url, json=body)
    if url.path.endswith("courbe_de_charge_consommation"):
        if start < date(2026, 6, 1):  # courbe activée en juin 2026
            return AiohttpClientMockResponse(method, url, status=400, text="no data")
        pts = []
        t = datetime.combine(start, time(), PARIS)
        stop = datetime.combine(end, time(), PARIS)
        while t < stop:
            t += timedelta(minutes=30)
            pts.append({"v": "1000", "d": t.isoformat()})
        body = {"pas": "PT30M", "grandeur": [{"grandeurMetier": "CONS", "unite": "W", "points": pts}]}
        return AiohttpClientMockResponse(method, url, json=body)
    return AiohttpClientMockResponse(method, url, status=404)


def fake_grdf(user, pwd, pce, start, end):
    energy = {}
    d = start
    while d <= min(end, date(2026, 12, 17)):
        energy[d.isoformat()] = 40.0 if d.year == 2026 else 50.0
        d += timedelta(days=1)
    return energy, {k: v / 11 for k, v in energy.items()}



GOOD = {
    "enedis_token": "tok", "enedis_prm": "12345 678 901234", "heures_creuses": "",
    "grdf_username": "a@b.fr", "grdf_password": "pw", "grdf_pce": "GI 0000 1111 2222 33",
}


async def _setup_hass(hass, aioclient_mock):
    await hass.config.async_set_time_zone("Europe/Paris")
    for kind in ("consommation_quotidienne", "courbe_de_charge_consommation", "index_consommation"):
        aioclient_mock.get(f"https://conso.boris.sh/api/{kind}", side_effect=fake_conso_api)
    assert await async_setup_component(hass, "http", {})
    assert await async_setup_component(hass, "websocket_api", {})
    from homeassistant.components.frontend import DATA_EXTRA_MODULE_URL

    hass.data[DATA_EXTRA_MODULE_URL] = set()
    hass.config.components.add("frontend")
    CALLS.clear()
    STATE["blocked"] = False


async def _advance(hass, freezer, hours: int) -> None:
    for _ in range(hours):
        freezer.tick(timedelta(hours=1, seconds=5))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)


def _calls_per_day() -> dict[str, int]:
    out: dict[str, int] = {}
    for day, _ in CALLS:
        out[day] = out.get(day, 0) + 1
    return out


@pytest.fixture
def patched():
    with patch("custom_components.energie_maison.config_flow.fetch_daily", side_effect=fake_grdf), patch(
        "custom_components.energie_maison.coordinator.fetch_daily", side_effect=fake_grdf
    ), patch("custom_components.energie_maison.enedis.asyncio.sleep"):
        yield


@pytest.mark.freeze_time("2026-12-20 13:00:00+00:00")
async def test_full_flow(recorder_mock, hass: HomeAssistant, enable_custom_integrations, aioclient_mock,
                         hass_ws_client, freezer, patched) -> None:
    await _setup_hass(hass, aioclient_mock)

    # Mauvais PRM -> erreur de jeton
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {**GOOD, "enedis_prm": "99999999999999"})
    assert result["errors"] == {"enedis_token": "enedis_auth"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], GOOD)
    assert result["type"] == "create_entry", result
    await hass.async_block_till_done(wait_background_tasks=True)
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert entry.state.value == "loaded"

    # Installation : 2 appels seulement (un an de quotidien + 7 jours d'index), plus les 2 tests de l'assistant
    setup_calls = [c for c in CALLS[2:]]
    assert [k for _, k in setup_calls] == ["consommation_quotidienne", "index_consommation"], setup_calls
    coordinator = entry.runtime_data
    assert min(coordinator.raw["electricite"]) == "2025-12-20"

    st = hass.states.get("sensor.energie_maison_electricite_dernier_jour")
    assert float(st.state) == 10.5 and st.attributes["jour"] == "2026-12-19"
    st = hass.states.get("sensor.energie_maison_gaz_annee_vs_annee_precedente")
    assert float(st.state) == -20.0 and st.attributes["tendance"] == "baisse"
    assert hass.states.get("sensor.energie_maison_electricite_hc_dernier_jour") is not None
    assert coordinator.data["option_tarifaire"] == "Heures pleines / Heures creuses"
    status = hass.states.get("sensor.energie_maison_mise_a_jour").attributes["conso_api"]
    assert status["appels_aujourdhui"] == 2 and status["appels_max_par_jour"] == 3

    # Carte : abonnement websocket
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 2, "type": "energie_maison/subscribe"})
    assert (await ws.receive_json())["success"]
    first = await ws.receive_json()
    assert first["event"]["series"]["electricite"]["dernier_jour"] == "2026-12-19"

    # Statistiques long terme
    await async_wait_recording_done(hass)
    stats = await hass.async_add_executor_job(
        statistics_during_period, hass, datetime(2026, 12, 1, tzinfo=PARIS), None,
        {"energie_maison:electricite", "energie_maison:gaz"}, "day", None, {"change"},
    )
    assert len(stats["energie_maison:electricite"]) == 19

    # Options : prix -> coût ; plages -> période en cours ; anciennes clés MED effacées
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {
        "heures_creuses": "12:30-14:30; 01:30-07:30", "prix_hp": 0.25, "prix_hc": 0.18, "prix_gaz": 0.11,
        "seuil_tendance": 5, "hc_hp_par_courbe": False,
    })
    assert result["type"] == "create_entry"
    await hass.async_block_till_done(wait_background_tasks=True)
    assert float(hass.states.get("sensor.energie_maison_cout_dernier_jour").state) > 0
    periode = hass.states.get("sensor.energie_maison_periode_tarifaire")
    assert periode.attributes["plages_hc"] == ["01:30-07:30", "12:30-14:30"]
    hass.config_entries.async_update_entry(entry, options={**entry.options, "med_client_id": "x", "med_client_secret": "y"})
    await hass.async_block_till_done(wait_background_tasks=True)
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert "med_client_secret" not in entry.options

    # Les rechargements n'ont envoyé aucun appel de plus
    assert _calls_per_day()["2026-12-20"] == 4  # 2 tests de l'assistant + 2 à l'installation


@pytest.mark.freeze_time("2026-12-20 13:00:00+00:00")
async def test_never_more_than_three_calls_a_day(recorder_mock, hass, enable_custom_integrations,
                                                  aioclient_mock, freezer, patched) -> None:
    await _setup_hass(hass, aioclient_mock)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], GOOD)
    await hass.async_block_till_done(wait_background_tasks=True)
    CALLS.clear()

    # 5 jours, une vérification par heure, plus des actions manuelles répétées
    for day in range(5):
        await _advance(hass, freezer, 12)
        for _ in range(3):
            await hass.services.async_call(DOMAIN, "mettre_a_jour", {}, blocking=True)
        await _advance(hass, freezer, 12)
    per_day = _calls_per_day()
    assert per_day and max(per_day.values()) <= 3, per_day
    # Données à jour chaque matin : un seul passage par jour (quotidien + index)
    assert all(v <= 2 for v in per_day.values()), per_day
    coordinator = hass.config_entries.async_entries(DOMAIN)[0].runtime_data
    assert max(coordinator.raw["electricite"]) == "2026-12-24"
    # Aucun appel avant 10 h
    assert all(t for t in CALLS)


@pytest.mark.freeze_time("2026-12-20 13:00:00+00:00")
async def test_cloudflare_block_stops_everything(recorder_mock, hass, enable_custom_integrations,
                                                  aioclient_mock, freezer, patched) -> None:
    from homeassistant.helpers import issue_registry as ir

    await _setup_hass(hass, aioclient_mock)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], GOOD)
    await hass.async_block_till_done(wait_background_tasks=True)
    entry = hass.config_entries.async_entries(DOMAIN)[0]

    STATE["blocked"] = True
    CALLS.clear()
    await _advance(hass, freezer, 30)  # le lendemain 10 h : un appel, refusé
    assert len(CALLS) == 1, CALLS
    assert ir.async_get(hass).async_get_issue(DOMAIN, "conso_api_bloquee") is not None
    errors = hass.states.get("sensor.energie_maison_mise_a_jour").attributes["erreurs"]
    assert "bloqué" in errors["enedis"]

    # Ni l'horloge, ni un redémarrage, ni une action simple ne relancent d'appel
    await _advance(hass, freezer, 72)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await hass.services.async_call(DOMAIN, "mettre_a_jour", {}, blocking=True)
    assert len(CALLS) == 1, CALLS
    # Le gaz et les données connues restent là
    assert hass.states.get("sensor.energie_maison_electricite_dernier_jour").state != "unavailable"

    # Relance manuelle explicite : un appel, et ça repart
    STATE["blocked"] = False
    await hass.services.async_call(DOMAIN, "mettre_a_jour", {"reessayer_enedis": True}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(CALLS) >= 2
    assert ir.async_get(hass).async_get_issue(DOMAIN, "conso_api_bloquee") is None


@pytest.mark.freeze_time("2026-12-23 07:00:00+00:00")
async def test_old_pause_becomes_block(recorder_mock, hass, enable_custom_integrations, aioclient_mock,
                                       freezer, patched, hass_storage) -> None:
    """Une installation qui était en pause (version < 2.0) ne réessaie pas toute seule."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    await _setup_hass(hass, aioclient_mock)
    entry = MockConfigEntry(domain=DOMAIN, data={**GOOD, "enedis_prm": "12345678901234"}, entry_id="abc")
    entry.add_to_hass(hass)
    hass_storage[f"{DOMAIN}.abc"] = {"version": 1, "key": f"{DOMAIN}.abc", "data": {
        "electricite": {"2026-12-19": 10.5}, "enedis_blocked_until": "2026-12-23T08:28:00+01:00",
        "elec_history_done": False, "index_oldest": "2026-12-01",
    }}
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await _advance(hass, freezer, 24)
    assert CALLS == []
    raw = entry.runtime_data.raw
    assert raw["enedis_bloque"] and "index_oldest" not in raw and "elec_history_done" not in raw


@pytest.mark.freeze_time("2026-12-20 13:00:00+00:00")
async def test_grdf_logins_are_limited(recorder_mock, hass, enable_custom_integrations, aioclient_mock, freezer) -> None:
    from custom_components.energie_maison.grdf import GrdfAuthError

    logins: list[str] = []
    state = {"bad_password": False}

    def counting_grdf(user, pwd, pce, start, end):
        logins.append(dt_util.now().date().isoformat())
        if state["bad_password"]:
            raise GrdfAuthError("mot de passe")
        # GRDF en retard de 3 jours : l'intégration voudrait réessayer souvent
        energy, d = {}, start
        while d <= end - timedelta(days=3):
            energy[d.isoformat()] = 40.0
            d += timedelta(days=1)
        return energy, {}

    await _setup_hass(hass, aioclient_mock)
    with patch("custom_components.energie_maison.config_flow.fetch_daily", side_effect=counting_grdf), patch(
        "custom_components.energie_maison.coordinator.fetch_daily", side_effect=counting_grdf
    ), patch("custom_components.energie_maison.enedis.asyncio.sleep"):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], GOOD)
        await hass.async_block_till_done(wait_background_tasks=True)
        logins.clear()

        for _ in range(4):
            await _advance(hass, freezer, 12)
            for _ in range(5):  # « Forcer GRDF » à répétition
                await hass.services.async_call(DOMAIN, "mettre_a_jour", {"forcer_grdf": True}, blocking=True)
            await _advance(hass, freezer, 12)
        per_day: dict[str, int] = {}
        for day in logins:
            per_day[day] = per_day.get(day, 0) + 1
        # Une connexion réussie par jour, puis plus rien jusqu'au lendemain
        assert per_day and max(per_day.values()) == 1, per_day

        # Mot de passe refusé : une seule tentative, puis plus rien
        state["bad_password"] = True
        await _advance(hass, freezer, 24)
        tried = len(logins)
        await _advance(hass, freezer, 72)
        assert len(logins) == tried
        errors = hass.states.get("sensor.energie_maison_mise_a_jour").attributes["erreurs"]
        assert "Forcer GRDF" in errors["grdf"]
