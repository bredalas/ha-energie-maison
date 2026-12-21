"""Assistant de configuration."""
from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import timedelta
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.util import dt as dt_util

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
    MAX_CURVE_HISTORY_MONTHS,
    NAME,
)
from .enedis import ConsoApiClient, EnedisAuthError, EnedisError, EnedisNoData, parse_hc_ranges
from .grdf import GrdfAuthError, GrdfError, fetch_daily
from .med import MedAuthError, MedClient, MedError, offpeak_from_contract

_LOGGER = logging.getLogger(__name__)

PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
TEXT = TextSelector()
PRICE = NumberSelector(NumberSelectorConfig(min=0, max=2, step="any", mode=NumberSelectorMode.BOX, unit_of_measurement="€/kWh"))


def _digits(value: str | None) -> str:
    return "".join(ch for ch in (value or "") if ch.isdigit())


async def _validate(hass, data: dict[str, Any]) -> dict[str, str]:
    errors: dict[str, str] = {}
    today = dt_util.now().date()

    has_enedis = bool(data.get(CONF_ENEDIS_TOKEN) or data.get(CONF_ENEDIS_PRM))
    has_grdf = bool(data.get(CONF_GRDF_USERNAME) or data.get(CONF_GRDF_PCE))
    if not has_enedis and not has_grdf:
        return {"base": "no_source"}

    try:
        parse_hc_ranges(data.get(CONF_HC_RANGES))
    except ValueError:
        errors[CONF_HC_RANGES] = "invalid_hc"

    if has_enedis:
        if len(_digits(data.get(CONF_ENEDIS_PRM))) != 14 or not data.get(CONF_ENEDIS_TOKEN):
            errors[CONF_ENEDIS_PRM] = "invalid_prm"
        else:
            client = ConsoApiClient(
                async_get_clientsession(hass), data[CONF_ENEDIS_TOKEN], _digits(data[CONF_ENEDIS_PRM])
            )
            try:
                await client.daily(today - timedelta(days=10), today)
            except EnedisAuthError:
                errors[CONF_ENEDIS_TOKEN] = "enedis_auth"
            except EnedisNoData:
                pass  # compteur récent : pas bloquant
            except EnedisError as err:
                _LOGGER.warning("Test Conso API : %s", err)
                errors["base"] = "enedis_unreachable"

    if has_grdf:
        if not (data.get(CONF_GRDF_USERNAME) and data.get(CONF_GRDF_PASSWORD) and _digits(data.get(CONF_GRDF_PCE))):
            errors[CONF_GRDF_PCE] = "grdf_incomplete"
        else:
            try:
                await hass.async_add_executor_job(
                    fetch_daily,
                    data[CONF_GRDF_USERNAME],
                    data[CONF_GRDF_PASSWORD],
                    _digits(data[CONF_GRDF_PCE]),
                    today - timedelta(days=10),
                    today,
                )
            except GrdfAuthError:
                errors[CONF_GRDF_PASSWORD] = "grdf_auth"
            except GrdfError as err:
                _LOGGER.warning("Test GRDF : %s", err)
                errors["base"] = "grdf_unreachable"
    return errors


def _clean(data: dict[str, Any]) -> dict[str, Any]:
    out = dict(data)
    for key in (CONF_ENEDIS_PRM, CONF_GRDF_PCE):
        if out.get(key):
            out[key] = _digits(out[key])
    for key in (CONF_ENEDIS_TOKEN, CONF_GRDF_USERNAME):
        if out.get(key):
            out[key] = out[key].strip()
    out[CONF_HC_RANGES] = (out.get(CONF_HC_RANGES) or "").strip()  # vide = option Base
    return {k: v for k, v in out.items() if v not in (None, "") or k == CONF_HC_RANGES}


class EnergieMaisonConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = _clean(user_input)
            errors = await _validate(self.hass, user_input)
            if not errors:
                await self.async_set_unique_id(DOMAIN)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title=NAME, data=user_input)

        defaults = user_input or {}
        schema = vol.Schema(
            {
                vol.Optional(CONF_ENEDIS_TOKEN, default=defaults.get(CONF_ENEDIS_TOKEN, "")): PASSWORD,
                vol.Optional(CONF_ENEDIS_PRM, default=defaults.get(CONF_ENEDIS_PRM, "")): TEXT,
                vol.Optional(CONF_HC_RANGES, default=defaults.get(CONF_HC_RANGES, DEFAULT_HC_RANGES)): TEXT,
                vol.Optional(CONF_GRDF_USERNAME, default=defaults.get(CONF_GRDF_USERNAME, "")): TEXT,
                vol.Optional(CONF_GRDF_PASSWORD): PASSWORD,
                vol.Optional(CONF_GRDF_PCE, default=defaults.get(CONF_GRDF_PCE, "")): TEXT,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            data = _clean({**entry.data, **user_input})
            errors = await _validate(self.hass, data)
            if not errors:
                return self.async_update_reload_and_abort(entry, data=data)
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_ENEDIS_TOKEN): PASSWORD}),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return EnergieMaisonOptionsFlow()


class EnergieMaisonOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input[CONF_HC_RANGES] = (user_input.get(CONF_HC_RANGES) or "").strip()
            try:
                parse_hc_ranges(user_input.get(CONF_HC_RANGES))
            except ValueError:
                errors[CONF_HC_RANGES] = "invalid_hc"
            med_id = (user_input.get(CONF_MED_CLIENT_ID) or "").strip()
            med_secret = (user_input.get(CONF_MED_CLIENT_SECRET) or "").strip()
            if med_id or med_secret:
                if not (med_id and med_secret):
                    errors[CONF_MED_CLIENT_SECRET] = "med_incomplete"
                elif not self.config_entry.data.get(CONF_ENEDIS_PRM):
                    errors[CONF_MED_CLIENT_ID] = "med_no_prm"
                else:
                    client = MedClient(async_get_clientsession(self.hass), med_id, med_secret)
                    try:
                        payload = await client.contract(self.config_entry.data[CONF_ENEDIS_PRM])
                    except MedAuthError:
                        errors[CONF_MED_CLIENT_SECRET] = "med_auth"
                    except MedError as err:
                        _LOGGER.warning("Test MyElectricalData : %s", err)
                        errors["base"] = "med_unreachable"
                    else:
                        found, _ = offpeak_from_contract(payload, dt_util.now().date())
                        _LOGGER.info("Plages lues dans le contrat Enedis : %s", found)
            if not errors:
                return self.async_create_entry(data=user_input)

        cur = {**self.config_entry.data, **self.config_entry.options}

        def opt(key: str, default: Any = None):
            value = cur.get(key, default)
            return {"suggested_value": value} if value is not None else {}

        schema = vol.Schema(
            {
                vol.Optional(CONF_HC_RANGES, description=opt(CONF_HC_RANGES, DEFAULT_HC_RANGES)): TEXT,
                vol.Optional(CONF_MED_CLIENT_ID, description=opt(CONF_MED_CLIENT_ID)): TEXT,
                vol.Optional(CONF_MED_CLIENT_SECRET, description=opt(CONF_MED_CLIENT_SECRET)): PASSWORD,
                vol.Optional(
                    CONF_HC_BY_CURVE, default=bool(cur.get(CONF_HC_BY_CURVE, False))
                ): BooleanSelector(),
                vol.Optional(CONF_PRICE_HP, description=opt(CONF_PRICE_HP)): PRICE,
                vol.Optional(CONF_PRICE_HC, description=opt(CONF_PRICE_HC)): PRICE,
                vol.Optional(CONF_PRICE_GAS, description=opt(CONF_PRICE_GAS)): PRICE,
                vol.Optional(
                    CONF_TREND_THRESHOLD, default=cur.get(CONF_TREND_THRESHOLD, DEFAULT_TREND_THRESHOLD)
                ): NumberSelector(NumberSelectorConfig(min=0, max=50, step=0.5, mode=NumberSelectorMode.BOX, unit_of_measurement="%")),
                vol.Optional(
                    CONF_CURVE_HISTORY_MONTHS,
                    default=cur.get(CONF_CURVE_HISTORY_MONTHS, DEFAULT_CURVE_HISTORY_MONTHS),
                ): NumberSelector(NumberSelectorConfig(min=1, max=MAX_CURVE_HISTORY_MONTHS, step=1, mode=NumberSelectorMode.BOX, unit_of_measurement="mois")),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
