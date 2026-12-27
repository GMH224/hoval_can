"""Date platform for Hoval CAN: when the last calibration run was made (v0.5.6).

A note for the user, nothing more: it is not used in any calculation and never
sent to the heat pump. Stored with the monthly figures (monthly.py).
"""
from __future__ import annotations

from datetime import date

from homeassistant.components.date import DateEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import HovalConfigEntry
from .sensor import _device_info

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HovalConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([HovalLastCalibrationDate(entry.runtime_data, entry)])


class HovalLastCalibrationDate(DateEntity):
    """Day of the last calibration run against the house meter."""
    _attr_has_entity_name = True
    _attr_should_poll     = False
    _attr_name            = "Last Calibration"
    _attr_icon            = "mdi:calendar-check"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coord, entry) -> None:
        self._coord = coord
        self._attr_unique_id = f"{entry.entry_id}_last_calibration"
        self._attr_device_info = _device_info(entry)

    @property
    def native_value(self) -> date | None:
        return self._coord.monthly_tracker.last_calibration

    async def async_set_value(self, value: date) -> None:
        await self._coord.monthly_tracker.async_set_last_calibration(value)
        self.async_write_ha_state()
