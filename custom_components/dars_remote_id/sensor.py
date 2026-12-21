"""Sensors for D.A.R.S.: active drone count, nearest-drone id, nearest RSSI,
and receiver battery (boards that report one: Waveshare ESP32-C5 kit, ToughC5)."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import DarsCoordinator
from .entity import DarsEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: DarsCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            DarsDroneCount(coordinator, entry),
            DarsNearestId(coordinator, entry),
            DarsNearestRssi(coordinator, entry),
        ]
    )
    # Battery only exists on some boards; add it when the receiver reports one.
    coordinator.async_add_battery_listener(
        lambda: async_add_entities([DarsBattery(coordinator, entry)])
    )
    # Station health: Waveshare ESP32-P4-NANO on the network only.
    coordinator.async_add_station_listener(
        lambda: async_add_entities(
            [DarsStationUptime(coordinator, entry), DarsStationRestart(coordinator, entry),
             DarsStationSd(coordinator, entry)]
        )
    )


class DarsDroneCount(DarsEntity, SensorEntity):
    """Number of drones currently detected; the full list rides in attributes."""

    _attr_translation_key = "drone_count"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "drones"
    _attr_icon = "mdi:quadcopter"

    def __init__(self, coordinator: DarsCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.unique_id}_drone_count"

    @property
    def native_value(self) -> int:
        return len(self.coordinator.drones)

    @property
    def extra_state_attributes(self) -> dict:
        return {"drones": self.coordinator.drone_payload()}


class DarsNearestId(DarsEntity, SensorEntity):
    """Identifier of the strongest-signal drone (blank when none)."""

    _attr_translation_key = "nearest_id"
    _attr_icon = "mdi:identifier"

    def __init__(self, coordinator: DarsCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.unique_id}_nearest_id"

    @property
    def native_value(self) -> str | None:
        drone = self.coordinator.nearest()
        if drone is None:
            return None
        return drone.uas_id or drone.mac

    @property
    def extra_state_attributes(self) -> dict:
        drone = self.coordinator.nearest()
        return self.coordinator._faa_merge(drone, drone.as_dict()) if drone else {}


class DarsNearestRssi(DarsEntity, SensorEntity):
    """Signal strength of the strongest currently-detected drone."""

    _attr_translation_key = "nearest_rssi"
    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: DarsCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.unique_id}_nearest_rssi"

    @property
    def native_value(self) -> int | None:
        rssis = [d.rssi for d in self.coordinator.drones.values() if d.rssi is not None]
        return max(rssis) if rssis else None


class DarsBattery(DarsEntity, SensorEntity):
    """Receiver battery level. Unknown while on external power: the charger then
    holds the cell full, so the reading says nothing about its charge."""

    _attr_translation_key = "battery"
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: DarsCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.unique_id}_battery"

    @property
    def native_value(self) -> int | None:
        st = self.coordinator.status
        if st is None or not st.has_battery or st.external_power:
            return None
        return st.battery_pct

    @property
    def extra_state_attributes(self) -> dict:
        st = self.coordinator.status
        if st is None or not st.has_battery:
            return {}
        return {"voltage": round(st.battery_mv / 1000, 2)}


class _DarsStationSensor(DarsEntity, SensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _key = ""

    def __init__(self, coordinator: DarsCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.unique_id}_{self._key}"

    @property
    def available(self) -> bool:
        return self.coordinator.connected and self.coordinator.station is not None


class DarsStationUptime(_DarsStationSensor):
    """Time since the receiver last started. Shown as the start time, so the
    state doesn't change every 10 s."""

    _attr_translation_key = "station_started"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:timer-outline"
    _key = "station_started"

    @property
    def native_value(self):
        st = self.coordinator.station
        if st is None:
            return None
        started = dt_util.utcnow() - timedelta(seconds=st["uptime_s"])
        # Round to the minute: the 10 s status cadence would otherwise jitter it.
        return started.replace(second=0, microsecond=0)

    @property
    def extra_state_attributes(self) -> dict:
        st = self.coordinator.station or {}
        return {k: st[k] for k in ("uptime_s", "starts", "firmware", "radio_ok", "radio_restarts",
                                   "memory_free_kb", "memory_lowest_kb", "network_link",
                                   "weekly_restart", "weekly_restart_utc_offset") if k in st}


class DarsStationRestart(_DarsStationSensor):
    """Why the receiver last restarted."""

    _attr_translation_key = "station_last_restart"
    _attr_icon = "mdi:restart"
    _key = "station_last_restart"

    @property
    def native_value(self) -> str | None:
        st = self.coordinator.station
        return st["last_restart"] if st else None


class DarsStationSd(_DarsStationSensor):
    """microSD log state on the receiver."""

    _attr_translation_key = "station_sd"
    _attr_icon = "mdi:micro-sd"
    _key = "station_sd"

    @property
    def native_value(self) -> str | None:
        st = self.coordinator.station
        return st["sd_card"] if st else None
