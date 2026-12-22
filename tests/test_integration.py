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


def _daily_value(d: date) -> float:
    return 10000 + (500 if d.year == 2026 else 0)  # Wh


async def fake_conso_api(method, url: URL, data):
    q = url.query
    start, end = date.fromisoformat(q["dateDebut"]), date.fromisoformat(q["dateFin"])
    CALLS.append(url.path)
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


@pytest.mark.freeze_time("2026-12-20 13:00:00+00:00")
async def test_full_flow(recorder_mock, hass: HomeAssistant, enable_custom_integrations, aioclient_mock, hass_ws_client, freezer) -> None:
    await hass.config.async_set_time_zone("Europe/Paris")
    aioclient_mock.get("https://conso.boris.sh/api/consommation_quotidienne", side_effect=fake_conso_api)
    aioclient_mock.get("https://conso.boris.sh/api/courbe_de_charge_consommation", side_effect=fake_conso_api)
    aioclient_mock.get("https://conso.boris.sh/api/index_consommation", side_effect=fake_conso_api)
    assert await async_setup_component(hass, "http", {})
    assert await async_setup_component(hass, "websocket_api", {})
    # Le paquet du frontend n'est pas installé en test : on le simule
    from homeassistant.components.frontend import DATA_EXTRA_MODULE_URL

    hass.data[DATA_EXTRA_MODULE_URL] = set()
    hass.config.components.add("frontend")

    with patch("custom_components.energie_maison.config_flow.fetch_daily", side_effect=fake_grdf), patch(
        "custom_components.energie_maison.coordinator.fetch_daily", side_effect=fake_grdf
    ), patch("custom_components.energie_maison.enedis.asyncio.sleep"):
        # Mauvais PRM -> erreur de jeton
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        assert result["type"] == "form"
        bad = {
            "enedis_token": "tok", "enedis_prm": "99999999999999", "heures_creuses": "",
            "grdf_username": "a@b.fr", "grdf_password": "pw", "grdf_pce": "GI 0000 1111 2222 33",
        }
        result = await hass.config_entries.flow.async_configure(result["flow_id"], bad)
        assert result["errors"] == {"enedis_token": "enedis_auth"}

        good = {**bad, "enedis_prm": "12345 678 901234"}
        result = await hass.config_entries.flow.async_configure(result["flow_id"], good)
        assert result["type"] == "create_entry", result
        assert result["data"]["enedis_prm"] == "12345678901234"
        # La configuration se termine avec 13 mois d'électricité, sans gaz ni rattrapage
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done(wait_background_tasks=True)
        assert min(entry.runtime_data.raw["electricite"]) <= "2024-01-01"
        assert entry.runtime_data.raw.get("elec_history_done") and entry.runtime_data.raw.get("gaz_history_done")
        assert entry.runtime_data.raw["gaz"]

        entry = hass.config_entries.async_entries(DOMAIN)[0]
        assert entry.state.value == "loaded"

        # Valeurs
        st = hass.states.get("sensor.energie_maison_electricite_dernier_jour")
        assert float(st.state) == 10.5 and st.attributes["jour"] == "2026-12-19"
        st = hass.states.get("sensor.energie_maison_electricite_vs_annee_precedente")
        assert float(st.state) == 5.0 and st.attributes["tendance"] == "stable"
        st = hass.states.get("sensor.energie_maison_gaz_annee_vs_annee_precedente")
        assert float(st.state) == -20.0 and st.attributes["tendance"] == "baisse"
        assert st.attributes["icon"] == "mdi:trending-down"
        assert float(hass.states.get("sensor.energie_maison_part_heures_creuses").state) == pytest.approx(33.3, abs=0.1)
        hp = float(hass.states.get("sensor.energie_maison_electricite_hp_mois_en_cours").state)
        hc = float(hass.states.get("sensor.energie_maison_electricite_hc_mois_en_cours").state)
        assert hp + hc == pytest.approx(18 * 10.5, abs=0.05)  # le 19 attend l'index du 20
        assert hass.states.get("sensor.energie_maison_total_dernier_jour") is not None
        assert hass.states.get("sensor.energie_maison_cout_mois_en_cours") is None  # pas de prix

        # Données de la carte
        ws = await hass_ws_client(hass)
        await ws.send_json({"id": 1, "type": "energie_maison/data"})
        msg = await ws.receive_json()
        assert msg["success"], msg
        assert msg["result"]["series"]["gaz"]["dernier_jour"] == "2026-12-17"
        assert msg["result"]["option_tarifaire"] == "Heures pleines / Heures creuses"
        assert msg["result"]["mode_hc_hp"] == "automatique"
        assert not any(msg["result"]["erreurs"].values()), msg["result"]["erreurs"]

        # Abonnement de la carte : données envoyées tout de suite, puis à chaque mise à jour
        await ws.send_json({"id": 2, "type": "energie_maison/subscribe"})
        assert (await ws.receive_json())["success"]
        first = await ws.receive_json()
        assert first["type"] == "event" and first["event"]["series"]["electricite"]["dernier_jour"] == "2026-12-19"
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
        update = await ws.receive_json()
        assert update["type"] == "event" and update["event"]["mis_a_jour"] >= first["event"]["mis_a_jour"]

        # Statistiques long terme
        await async_wait_recording_done(hass)
        stats = await hass.async_add_executor_job(
            statistics_during_period,
            hass,
            datetime(2026, 12, 1, tzinfo=PARIS),
            None,
            {"energie_maison:electricite", "energie_maison:electricite_hc", "energie_maison:gaz"},
            "day",
            None,
            {"change"},
        )
        assert len(stats["energie_maison:electricite"]) == 19
        assert stats["energie_maison:electricite"][0]["change"] == pytest.approx(10.5)
        assert len(stats["energie_maison:gaz"]) == 17

        # Options : prix -> capteurs de coût
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"heures_creuses": "", "prix_hp": 0.25, "prix_hc": 0.18, "prix_gaz": 0.11,
             "seuil_tendance": 5, "historique_courbe_mois": 12},
        )
        assert result["type"] == "create_entry"
        await hass.async_block_till_done(wait_background_tasks=True)
        assert float(hass.states.get("sensor.energie_maison_cout_dernier_jour").state) > 0

        # Rattrapage de l'historique des index au fil des mises à jour
        for _ in range(8):
            freezer.tick(timedelta(hours=3, minutes=1))
            async_fire_time_changed(hass)
            await hass.async_block_till_done(wait_background_tasks=True)
        coordinator = entry.runtime_data
        assert coordinator.raw.get("index_backfill_done") is True
        assert coordinator.raw["index_shift"] == 0
        assert min(coordinator.series["electricite_hc"]) == "2026-03-01"
        assert coordinator.series["electricite_hc"]["2026-03-01"] == pytest.approx(3.5)

        # Mode manuel : plages saisies -> courbe de charge
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"heures_creuses": "22:00-06:00", "hc_hp_par_courbe": True, "seuil_tendance": 5, "historique_courbe_mois": 12},
        )
        await hass.async_block_till_done(wait_background_tasks=True)
        for _ in range(4):
            freezer.tick(timedelta(hours=3, minutes=1))
            async_fire_time_changed(hass)
            await hass.async_block_till_done(wait_background_tasks=True)
        coordinator = entry.runtime_data
        assert coordinator.manual_hc and coordinator.raw.get("curve_backfill_done") is True
        assert min(coordinator.raw["curve_hc"]) == "2026-06-01"
        assert hass.states.get("sensor.energie_maison_part_heures_creuses").attributes["mode"] == "manuel"

        # Plages lues automatiquement dans le contrat (MyElectricalData)
        aioclient_mock.post("https://www.v2.myelectricaldata.fr/api/accounts/token",
                            json={"access_token": "abc", "expires_in": 3600})
        aioclient_mock.get(
            "https://www.v2.myelectricaldata.fr/api/enedis/contract/12345678901234",
            json={"data": {"situation_contrat": [{"segment": "C5"}],
                           "comptage": {"relais": {"plageHeuresCreuses": "HC (00H50-06H50;14H20-16H20)"}}}},
        )
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"heures_creuses": "", "med_client_id": "id", "med_client_secret": "secret",
             "hc_hp_par_courbe": False, "seuil_tendance": 5, "historique_courbe_mois": 12},
        )
        assert result["type"] == "create_entry", result
        await hass.async_block_till_done(wait_background_tasks=True)
        periode = hass.states.get("sensor.energie_maison_periode_tarifaire")
        assert periode is not None and periode.attributes["plages_hc"] == ["00:50-06:50", "14:20-16:20"]
        assert entry.runtime_data.data["source_plages"] == "contrat Enedis (MyElectricalData)"

        # Plages pour l'affichage seulement (calcul automatique conservé), deux créneaux
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"heures_creuses": "12:30-14:30; 01:30-07:30", "hc_hp_par_courbe": False,
             "med_client_id": "", "med_client_secret": "",
             "seuil_tendance": 5, "historique_courbe_mois": 12},
        )
        await hass.async_block_till_done(wait_background_tasks=True)
        coordinator = entry.runtime_data
        assert not coordinator.manual_hc
        assert hass.states.get("sensor.energie_maison_part_heures_creuses").attributes["mode"] == "automatique"
        now = dt_util.now()
        periode = hass.states.get("sensor.energie_maison_periode_tarifaire")
        hc_now = hass.states.get("binary_sensor.energie_maison_heures_creuses_en_cours")
        assert periode.attributes["plages_hc"] == ["01:30-07:30", "12:30-14:30"]
        assert periode.attributes["heures_creuses_par_jour"] == 8
        expected_hc = (90 <= now.hour * 60 + now.minute < 450) or (750 <= now.hour * 60 + now.minute < 870)
        assert periode.state == ("Heures creuses" if expected_hc else "Heures pleines")
        assert hc_now.state == ("on" if expected_hc else "off")
        # Bascule automatique pile à l'heure du changement
        change = dt_util.parse_datetime(periode.attributes["prochain_changement"])
        freezer.move_to(change + timedelta(seconds=2))
        async_fire_time_changed(hass, change + timedelta(seconds=2))
        await hass.async_block_till_done()
        assert hass.states.get("binary_sensor.energie_maison_heures_creuses_en_cours").state == (
            "off" if expected_hc else "on"
        )

        # Service
        n = len(CALLS)
        await hass.services.async_call(DOMAIN, "mettre_a_jour", {"forcer_grdf": True}, blocking=True)
        assert len(CALLS) >= n
