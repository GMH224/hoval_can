"""Config flow and options flow for Hoval CAN."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlowWithReload,
)
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    BooleanSelector, EntitySelector, EntitySelectorConfig,
)

from .const import (
    CONF_HEATER_POWER, DEFAULT_HEATER_POWER_KW,
    CONF_COOLING_POWER, DEFAULT_COOLING_POWER_W,
    COOLING_POWER_MAX, COOLING_POWER_MIN,
    CONF_SOURCE_TEMP, DEFAULT_SOURCE_TEMP_C,
    SOURCE_TEMP_MAX, SOURCE_TEMP_MIN,
    CONF_BRINE_ENTITY, CONF_BRINE_OUT_ENTITY,
    CONF_HOUSE_ENTITY, CONF_SOLAR_ENTITY, CONF_AUTO_CORRECTION, CONF_MINUTE_LOG,
    CONF_BRINE_PUMP_POWER, DEFAULT_BRINE_PUMP_POWER_W,
    BRINE_PUMP_POWER_MAX, BRINE_PUMP_POWER_MIN,
    CONF_HEATING_PUMP_POWER, DEFAULT_HEATING_PUMP_POWER_W,
    HEATING_PUMP_POWER_MAX, HEATING_PUMP_POWER_MIN,
    CONF_STANDBY_POWER, DEFAULT_STANDBY_POWER_W,
    STANDBY_POWER_MAX, STANDBY_POWER_MIN,
    DEFAULT_PORT, DOMAIN,
    HEATER_POWER_MAX, HEATER_POWER_MIN,
)

_LOGGER = logging.getLogger(__name__)

STEP_USER_SCHEMA = vol.Schema({
    vol.Required(CONF_HOST): str,
    vol.Optional(CONF_PORT, default=DEFAULT_PORT): vol.All(
        vol.Coerce(int), vol.Range(min=1, max=65535)
    ),
})


async def _test_connection(host: str, port: int) -> bool:
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=8
        )
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:  # noqa: BLE001
            pass
        return True
    except Exception:  # noqa: BLE001
        return False


class HovalCANConfigFlow(ConfigFlow, domain=DOMAIN):
    """Initial setup: IP address and port."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> HovalCANOptionsFlow:
        # HA injects the entry; OptionsFlow.config_entry is a read-only
        # property, so the handler must not be constructed with it.
        return HovalCANOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            port = user_input.get(CONF_PORT, DEFAULT_PORT)
            await self.async_set_unique_id(f"{host}:{port}")
            # reload_on_update=False is required from HA 2026.12: combining a
            # reloading config-flow helper with a config-entry update listener
            # is an error. The listener is gone (see __init__.py) and reloads
            # on option changes are owned by OptionsFlowWithReload below.
            self._abort_if_unique_id_configured(reload_on_update=False)
            if await _test_connection(host, port):
                return self.async_create_entry(
                    title=f"Hoval CAN ({host})",
                    data={CONF_HOST: host, CONF_PORT: port},
                )
            errors["base"] = "cannot_connect"
        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_SCHEMA, errors=errors,
        )


_TEMPERATURE = {"domain": "sensor", "device_class": "temperature"}
# By unit, not device class: some meter integrations do not set the class.
_POWER = {"domain": "sensor", "unit_of_measurement": ["W", "kW"]}


class HovalCANOptionsFlow(OptionsFlowWithReload):
    """Options in two pages (v0.5.7).

    init     powers of heater, pumps and electronics, model source temperature
    sensors  optional sensors from Home Assistant and the calibration switches

    Everything is saved together at the end of page 2; leaving the dialog
    earlier changes nothing.

    Subclasses OptionsFlowWithReload: Home Assistant reloads the entry
    itself once the options change, so the integration must not also register
    a config-entry update listener (that combination is an error from
    HA 2026.12).
    """

    _page1: dict[str, Any]

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            self._page1 = user_input
            return await self.async_step_sensors()

        opts = self.config_entry.options

        def number(key: str, default: float, low: float, high: float) -> dict:
            return {vol.Required(key, default=float(opts.get(key, default))):
                    vol.All(vol.Coerce(float), vol.Range(min=low, max=high))}

        schema = vol.Schema({
            **number(CONF_HEATER_POWER, DEFAULT_HEATER_POWER_KW,
                     HEATER_POWER_MIN, HEATER_POWER_MAX),
            **number(CONF_COOLING_POWER, DEFAULT_COOLING_POWER_W,
                     COOLING_POWER_MIN, COOLING_POWER_MAX),
            **number(CONF_SOURCE_TEMP, DEFAULT_SOURCE_TEMP_C,
                     SOURCE_TEMP_MIN, SOURCE_TEMP_MAX),
            **number(CONF_BRINE_PUMP_POWER, DEFAULT_BRINE_PUMP_POWER_W,
                     BRINE_PUMP_POWER_MIN, BRINE_PUMP_POWER_MAX),
            **number(CONF_HEATING_PUMP_POWER, DEFAULT_HEATING_PUMP_POWER_W,
                     HEATING_PUMP_POWER_MIN, HEATING_PUMP_POWER_MAX),
            **number(CONF_STANDBY_POWER, DEFAULT_STANDBY_POWER_W,
                     STANDBY_POWER_MIN, STANDBY_POWER_MAX),
        })
        return self.async_show_form(
            step_id="init", data_schema=schema, last_step=False)

    async def async_step_sensors(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if (user_input.get(CONF_AUTO_CORRECTION)
                    and not user_input.get(CONF_HOUSE_ENTITY)):
                errors[CONF_AUTO_CORRECTION] = "house_sensor_needed"
            elif (user_input.get(CONF_HOUSE_ENTITY)
                    and user_input.get(CONF_HOUSE_ENTITY) == user_input.get(CONF_SOLAR_ENTITY)):
                errors[CONF_SOLAR_ENTITY] = "same_sensor"
            else:
                # The whole options dict is replaced, so both pages go in.
                return self.async_create_entry(
                    title="", data={**self._page1, **user_input})

        now = self.config_entry.options if user_input is None else user_input

        def entity(key: str, kind: dict) -> dict:
            # suggested_value, not default: a default would come back when the
            # field is cleared, so the sensor could never be removed again.
            stored = now.get(key)
            return {vol.Optional(
                key, description={"suggested_value": stored} if stored else None,
            ): EntitySelector(EntitySelectorConfig(filter=[kind]))}

        schema = vol.Schema({
            **entity(CONF_BRINE_ENTITY, _TEMPERATURE),
            **entity(CONF_BRINE_OUT_ENTITY, _TEMPERATURE),
            **entity(CONF_HOUSE_ENTITY, _POWER),
            **entity(CONF_SOLAR_ENTITY, _POWER),
            vol.Required(CONF_MINUTE_LOG,
                         default=bool(now.get(CONF_MINUTE_LOG, True))): BooleanSelector(),
            vol.Required(CONF_AUTO_CORRECTION,
                         default=bool(now.get(CONF_AUTO_CORRECTION, False))): BooleanSelector(),
        })
        return self.async_show_form(
            step_id="sensors", data_schema=schema, errors=errors, last_step=True)
