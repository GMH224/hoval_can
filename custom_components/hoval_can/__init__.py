"""Hoval CAN integration."""
from __future__ import annotations

import logging

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .brine_monitor import BrineMonitor
from .calibration_tracker import CalibrationTracker
from .coordinator import HovalCANCoordinator, HovalConfigEntry
from .health import HealthTracker
from .monthly import MonthlyTracker

_LOGGER = logging.getLogger(__name__)
PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.DATE]

# HovalConfigEntry is defined in coordinator.py and re-exported here so the
# entry-point module still advertises the integration's public typing surface.
__all__ = ["HovalConfigEntry", "async_setup_entry", "async_unload_entry"]


async def async_setup_entry(hass: HomeAssistant, entry: HovalConfigEntry) -> bool:
    coordinator = HovalCANCoordinator(hass, entry)
    await coordinator.async_start()
    # Health tracker (v0.3.2): attached to the coordinator BEFORE the sensor
    # platform is forwarded so the health entities always find it. Owns its
    # own Store (…_health) and 5-minute sampling timer.
    health = HealthTracker(hass, entry, coordinator)
    await health.async_start()
    coordinator.health_tracker = health
    # Monthly figures (v0.5.6): same pattern, own Store and 60 s timer.
    monthly = MonthlyTracker(hass, entry, coordinator)
    await monthly.async_start()
    coordinator.monthly_tracker = monthly
    # Calibration against the house meter (v0.5.7): only with a house sensor.
    if coordinator.house_entity_id is not None:
        calibration = CalibrationTracker(hass, entry, coordinator)
        await calibration.async_start()
        coordinator.calibration_tracker = calibration
    # Brine monitor (v0.5.8): only with a brine outlet sensor.
    if coordinator.brine_out_entity_id is not None:
        monitor = BrineMonitor(hass, entry, coordinator)
        await monitor.async_start()
        coordinator.brine_monitor = monitor
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Entities are now subscribed to dispatcher signals — replay any state
    # restored from storage in coordinator.async_start() so it shows up
    # immediately instead of waiting for the next CAN broadcast.
    coordinator.async_replay_restored_signals()
    # NOTE (v0.4.0): no entry.add_update_listener() here. Reloading after an
    # options change is owned by HovalCANOptionsFlow(OptionsFlowWithReload).
    # Registering a listener *and* using a reloading config-flow helper is
    # deprecated since HA 2026.6 and an error from HA 2026.12.
    return True


async def async_unload_entry(hass: HomeAssistant, entry: HovalConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        coordinator = entry.runtime_data
        health: HealthTracker | None = getattr(
            coordinator, "health_tracker", None
        )
        if health is not None:
            await health.async_stop()   # cancels timer + final Store save
        monthly: MonthlyTracker | None = getattr(
            coordinator, "monthly_tracker", None
        )
        if monthly is not None:
            await monthly.async_stop()
        calibration: CalibrationTracker | None = getattr(
            coordinator, "calibration_tracker", None
        )
        if calibration is not None:
            await calibration.async_stop()
        monitor: BrineMonitor | None = getattr(coordinator, "brine_monitor", None)
        if monitor is not None:
            await monitor.async_stop()
        await coordinator.async_stop()
    return unloaded
