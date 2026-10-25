"""Binary sensor platform for Hoval CAN."""
from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass, BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN, connection_signal, heater_signal
from .coordinator import HovalCANCoordinator, HovalConfigEntry


# Push-only platform (local_push, should_poll False): HA never schedules
# updates, so no parallelism limit applies. Declared explicitly per the HA
# integration quality scale ("parallel-updates"). v0.5.1.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HovalConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coord: HovalCANCoordinator = entry.runtime_data
    async_add_entities([
        HovalElectricHeaterBinarySensor(coord, entry),
        HovalConnectivityBinarySensor(coord, entry),
    ])


class HovalElectricHeaterBinarySensor(BinarySensorEntity):
    """True when the electric DHW heater (Heizstab) is active.

    Detection lives in HovalCANCoordinator.electric_heater_on (v0.5.1): ON
    during a boost charge (DHW setpoint ≥ 55 °C) after the compressor has
    handed over, until the tank reaches setpoint — also while the compressor
    meanwhile runs for space heating. See the coordinator docstring.
    """

    _attr_has_entity_name = True
    _attr_should_poll     = False
    _attr_device_class    = BinarySensorDeviceClass.HEAT
    _attr_icon            = "mdi:water-boiler"

    def __init__(self, coord: HovalCANCoordinator, entry: ConfigEntry) -> None:
        self._coord = coord
        self._entry = entry
        self._attr_unique_id  = f"{entry.entry_id}_electric_heater_active"
        self._attr_name       = "Electric Heater Active"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Hoval CAN",
            manufacturer="Hoval",
            model="WLAN Gateway",
            configuration_url=f"http://{entry.data['host']}",
        )

    @callback
    def _async_signal_write_state(self) -> None:
        """Dispatcher target: write state from the event loop.

        MUST stay decorated with @callback -- see the note on the identically
        named method in sensor.py. An undecorated function or lambda is run in
        the executor thread pool and crashes on HA 2026.9.
        """
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        for sig in (
            heater_signal(self._entry.entry_id),
            connection_signal(self._entry.entry_id),
        ):
            self.async_on_remove(
                async_dispatcher_connect(
                    self.hass, sig, self._async_signal_write_state,
                )
            )

    @property
    def is_on(self) -> bool | None:
        return self._coord.electric_heater_on

    @property
    def available(self) -> bool:
        return self._coord.connected


class HovalConnectivityBinarySensor(BinarySensorEntity):
    """Diagnostic: gateway connection health.

    ON  = coordinator currently connected and receiving frames.
    OFF = disconnected / reconnecting (the watchdog forces this within
          STALE_TIMEOUT of a silent freeze, so OFF is observable instead of
          a silent stall).

    Stays *available* in both states so it can report OFF — an ICS alarm can
    trigger on this entity going OFF, or on `last_data_age_seconds` exceeding
    a threshold. Exposes reconnect count and last failure reason as attributes.
    """

    _attr_has_entity_name = True
    _attr_should_poll     = False
    _attr_device_class    = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon            = "mdi:lan-connect"

    def __init__(self, coord: HovalCANCoordinator, entry: ConfigEntry) -> None:
        self._coord = coord
        self._entry = entry
        self._attr_unique_id  = f"{entry.entry_id}_gateway_connection"
        self._attr_name       = "Gateway Connection"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Hoval CAN",
            manufacturer="Hoval",
            model="WLAN Gateway",
            configuration_url=f"http://{entry.data['host']}",
        )

    @callback
    def _async_signal_write_state(self) -> None:
        """Dispatcher target: write state from the event loop.

        MUST stay decorated with @callback -- see the note in sensor.py.
        """
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, connection_signal(self._entry.entry_id),
                self._async_signal_write_state,
            )
        )

    @property
    def is_on(self) -> bool:
        return self._coord.connected

    @property
    def available(self) -> bool:
        # Always available: the whole point is to report the OFF state.
        return True

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        age = self._coord.last_data_age
        return {
            "last_data_age_seconds": None if age is None else round(age, 1),
            "reconnect_count": self._coord.reconnect_count,
            "framing_errors": self._coord.framing_errors,
            "last_error": self._coord.last_error,
        }
