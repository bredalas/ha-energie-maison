"""Les jours passent : capteurs, comparaisons et données de la carte doivent suivre."""
from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import patch

import pytest
from homeassistant.components.frontend import DATA_EXTRA_MODULE_URL
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from tests.test_integration import DOMAIN, fake_conso_api


def fake_grdf_lagging(user, pwd, pce, start, end):
    """GRDF : données jusqu'à J-2."""
    energy, d = {}, start
    while d <= end - timedelta(days=2):
        energy[d.isoformat()] = 40.0
        d += timedelta(days=1)
    return energy, {}


@pytest.mark.freeze_time("2026-12-20 13:00:00+00:00")
async def test_data_follows_the_days(recorder_mock, hass, enable_custom_integrations, aioclient_mock, freezer):
    await hass.config.async_set_time_zone("Europe/Paris")
    for kind in ("consommation_quotidienne", "courbe_de_charge_consommation", "index_consommation"):
        aioclient_mock.get(f"https://conso.boris.sh/api/{kind}", side_effect=fake_conso_api)
    assert await async_setup_component(hass, "http", {})
    assert await async_setup_component(hass, "websocket_api", {})
    hass.data[DATA_EXTRA_MODULE_URL] = set()
    hass.config.components.add("frontend")

    with patch("custom_components.energie_maison.config_flow.fetch_daily", side_effect=fake_grdf_lagging), patch(
        "custom_components.energie_maison.coordinator.fetch_daily", side_effect=fake_grdf_lagging
    ), patch("custom_components.energie_maison.enedis.asyncio.sleep"):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {
            "enedis_token": "tok", "enedis_prm": "12345678901234", "heures_creuses": "",
            "grdf_username": "a@b.fr", "grdf_password": "pw", "grdf_pce": "11112222333344",
        })
        assert result["type"] == "create_entry"
        await hass.async_block_till_done(wait_background_tasks=True)

        def last(entity):
            return hass.states.get(entity).attributes.get("jour")

        assert last("sensor.energie_maison_electricite_dernier_jour") == "2026-12-19"
        assert last("sensor.energie_maison_gaz_dernier_jour") == "2026-12-18"

        # Deux jours plus tard, une mise à jour toutes les 3 h
        for _ in range(16):
            freezer.tick(timedelta(hours=3, minutes=1))
            async_fire_time_changed(hass)
            await hass.async_block_till_done(wait_background_tasks=True)
        assert hass.states.get("sensor.energie_maison_mise_a_jour").state.startswith("2026-12-22")

        assert last("sensor.energie_maison_electricite_dernier_jour") == "2026-12-21"
        assert last("sensor.energie_maison_gaz_dernier_jour") == "2026-12-20"
        cmp = hass.states.get("sensor.energie_maison_electricite_7j_vs_7j_precedents").attributes
        assert cmp["periode"] == "du 15/12/2026 au 21/12/2026", cmp
        cmp = hass.states.get("sensor.energie_maison_electricite_vs_mois_precedent").attributes
        assert cmp["periode"].endswith("au 21/12/2026"), cmp
        cmp = hass.states.get("sensor.energie_maison_gaz_7j_vs_7j_precedents").attributes
        assert cmp["periode"].endswith("au 20/12/2026"), cmp

        data = hass.config_entries.async_entries(DOMAIN)[0].runtime_data.data
        assert data["series"]["electricite"]["dernier_jour"] == "2026-12-21"
        assert data["series"]["electricite"]["quotidien"][-1] == ["2026-12-21", 10.5]
        assert data["series"]["gaz"]["quotidien"][-1][0] == "2026-12-20"
