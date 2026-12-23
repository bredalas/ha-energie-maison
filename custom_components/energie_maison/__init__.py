"""Énergie Maison : électricité (Enedis) + gaz (GRDF), HC/HP, tendances."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import CARD_URL, DOMAIN, OBSOLETE_OPTIONS
from .coordinator import EnergieMaisonCoordinator

_LOGGER = logging.getLogger(__name__)
PLATFORMS = [Platform.BINARY_SENSOR, Platform.SENSOR]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type EnergieMaisonConfigEntry = ConfigEntry[EnergieMaisonCoordinator]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Carte Lovelace, commande websocket et services (une seule fois)."""
    card = Path(__file__).parent / "www" / "energie-maison-card.js"
    version = int(card.stat().st_mtime) if card.exists() else 0
    await hass.http.async_register_static_paths(
        [StaticPathConfig(CARD_URL, str(card), cache_headers=False)]
    )
    add_extra_js_url(hass, f"{CARD_URL}?v={version}")
    websocket_api.async_register_command(hass, ws_get_data)
    websocket_api.async_register_command(hass, ws_subscribe)

    async def _refresh(call: ServiceCall) -> None:
        for coordinator in _coordinators(hass):
            if call.data.get("forcer_grdf"):
                coordinator.force_grdf = True
            if call.data.get("recalculer_heures_creuses"):
                await coordinator.async_reset_curve()
            if call.data.get("reessayer_enedis"):
                await coordinator.async_unblock_enedis()
            await coordinator.async_refresh()

    hass.services.async_register(
        DOMAIN,
        "mettre_a_jour",
        _refresh,
        schema=vol.Schema(
            {
                vol.Optional("forcer_grdf", default=False): cv.boolean,
                vol.Optional("recalculer_heures_creuses", default=False): cv.boolean,
                vol.Optional("reessayer_enedis", default=False): cv.boolean,
            }
        ),
    )
    return True


def _coordinators(hass: HomeAssistant) -> list[EnergieMaisonCoordinator]:
    return [
        entry.runtime_data
        for entry in hass.config_entries.async_loaded_entries(DOMAIN)
        if isinstance(getattr(entry, "runtime_data", None), EnergieMaisonCoordinator)
    ]


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/data"})
@callback
def ws_get_data(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Données pour la carte (agrégats + comparaisons)."""
    coordinators = _coordinators(hass)
    if not coordinators or coordinators[0].data is None:
        connection.send_error(msg["id"], "not_ready", "Énergie Maison n'a pas encore de données")
        return
    connection.send_result(msg["id"], coordinators[0].data)


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/subscribe"})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Envoie les données à la carte à chaque mise à jour du coordinateur."""
    coordinators = _coordinators(hass)
    if not coordinators:
        connection.send_error(msg["id"], "not_ready", "Énergie Maison n'est pas chargée")
        return
    coordinator = coordinators[0]

    @callback
    def _push() -> None:
        if coordinator.data is not None:
            connection.send_message(websocket_api.event_message(msg["id"], coordinator.data))

    connection.subscriptions[msg["id"]] = coordinator.async_add_listener(_push)
    connection.send_result(msg["id"])
    _push()


async def async_setup_entry(hass: HomeAssistant, entry: EnergieMaisonConfigEntry) -> bool:
    # Efface l'identifiant et la clé MyElectricalData des anciennes versions
    if any(key in entry.options for key in OBSOLETE_OPTIONS):
        hass.config_entries.async_update_entry(
            entry, options={k: v for k, v in entry.options.items() if k not in OBSOLETE_OPTIONS}
        )
    coordinator = EnergieMaisonCoordinator(hass, entry)
    await coordinator.async_load()
    # Premier chargement allégé : la fenêtre de configuration ne reste pas bloquée
    coordinator.light = True
    try:
        await coordinator.async_config_entry_first_refresh()
    finally:
        coordinator.light = False
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.async_start_hc_clock()
    # Historique complet (3 ans, HC/HP, gaz) en arrière-plan
    entry.async_create_background_task(
        hass, coordinator.async_refresh(), f"{DOMAIN}_historique"
    )
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def _async_reload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: EnergieMaisonConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
