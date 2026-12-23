"""BLE connection + detection coordinator for D.A.R.S. receivers.

The receiver *pushes* detections over a GATT notify characteristic, so this is a
``local_push`` integration: we hold a long-lived connection, subscribe to
0xFFF2, decode each frame into the drone registry, and notify entities. A
periodic tick prunes stale drones and keeps location/RSSI attributes fresh.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import timedelta

from bleak.backends.device import BLEDevice
from bleak_retry_connector import (
    BleakClientWithServiceCache,
    establish_connection,
)

from homeassistant.components import bluetooth
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later, async_track_time_interval

from .const import (
    DATA_UUID,
    DOMAIN,
    DRONE_EXPIRE_S,
    RECONNECT_S,
    STATUS_REFRESH_S,
    STATUS_UUID,
    TICK_S,
)
from .decoder import (
    DarsDrone,
    DarsStatus,
    apply_message,
    is_licensed,
    parse_frame,
    parse_status,
)
from .faa_lookup import FaaLookup

_LOGGER = logging.getLogger(__name__)


class DarsCoordinator:
    """Owns the BLE link and the live drone registry for one receiver."""

    def __init__(
        self,
        hass: HomeAssistant,
        address: str,
        name: str,
        *,
        entry_id: str,
        faa_lookup: bool = True,
    ) -> None:
        self.hass = hass
        self.entry_id = entry_id
        # When False, drone serials are never sent to uasdoc.faa.gov.
        self.faa_lookup = faa_lookup
        self.address = address.upper()
        self.name = name
        self.drones: dict[str, DarsDrone] = {}
        self.connected = False
        # Assume licensed until a successful status read says otherwise, so the
        # integration still works if the (open) read is momentarily blocked.
        self.licensed = True
        # Board model + battery/power, from the same status read. None until the
        # first successful read.
        self.status: DarsStatus | None = None
        self._model: str | None = None
        self._status_ticks = 0
        self._status_failures = 0
        # Called once, the first time a status read reports a battery, so the
        # sensor platform can add the battery entities for that board only.
        self._battery_listeners: list[Callable[[], None]] = []
        self._battery_announced = False
        # Station health (Waveshare ESP32-P4-NANO over the network only), from
        # DARS_STATUS; None until the first one. Listeners as for the battery.
        self.station: dict | None = None
        self._station_listeners: list[Callable[[], None]] = []
        self._station_announced = False

        # FAA make/model resolver (serial -> declared make/model). Shared HA
        # session so its cookie jar carries the uasdoc.faa.gov session cookie.
        self.faa = FaaLookup(async_get_clientsession(hass))
        self._faa_seen: set[str] = set()

        # Debug counters, logged every 10 s at debug level.
        self._frames_rx = 0
        self._frames_bad = 0
        self._diag_ticks = 0

        self._client: BleakClientWithServiceCache | None = None
        self._listeners: list[CALLBACK_TYPE] = []
        self._cancel_bt: CALLBACK_TYPE | None = None
        self._cancel_tick: CALLBACK_TYPE | None = None
        self._closing = False
        self._connecting = False
        # Link log: one line when the link drops, one when it is back (never one
        # per retry). Bluetooth drops are routine at the edge of range: info only.
        self._link_log_level = logging.INFO
        self._link_down_at: float | None = None
        self._link_was_up = False

    # ----- entity subscription --------------------------------------------- #
    @callback
    def async_add_listener(self, update_callback: CALLBACK_TYPE) -> Callable[[], None]:
        """Register an entity's state-write callback; returns an unsubscribe."""
        self._listeners.append(update_callback)

        def _remove() -> None:
            if update_callback in self._listeners:
                self._listeners.remove(update_callback)

        return _remove

    @callback
    def _async_notify(self) -> None:
        for update_callback in list(self._listeners):
            update_callback()

    # ----- link log -------------------------------------------------------- #
    def _log_link_up(self) -> None:
        down_at, self._link_down_at = self._link_down_at, None
        if down_at is None:
            _LOGGER.info("%s: receiver connected", self.address)
        else:
            _LOGGER.log(
                self._link_log_level,
                "%s: receiver connected%s after %d s",
                self.address,
                " again" if self._link_was_up else "",
                round(time.monotonic() - down_at),
            )
        self._link_was_up = True

    def _log_link_down(self, reason: object) -> None:
        if self._closing or self._link_down_at is not None:
            return  # unloading, or this outage is logged already
        self._link_down_at = time.monotonic()
        _LOGGER.log(
            self._link_log_level,
            "%s: %s (%s); retrying until it is back",
            self.address,
            "connection to the receiver lost"
            if self._link_was_up
            else "cannot connect to the receiver",
            reason,
        )

    # ----- lifecycle ------------------------------------------------------- #
    async def async_start(self) -> None:
        self._cancel_tick = async_track_time_interval(
            self.hass, self._async_tick, timedelta(seconds=TICK_S)
        )
        # Re-attempt whenever the adapter sees the device advertise.
        self._cancel_bt = bluetooth.async_register_callback(
            self.hass,
            self._async_device_seen,
            bluetooth.BluetoothCallbackMatcher(address=self.address, connectable=True),
            bluetooth.BluetoothScanningMode.ACTIVE,
        )
        # Try now in case it is already in range.
        self.hass.async_create_task(self._async_connect())

    async def async_stop(self) -> None:
        self._closing = True
        if self._cancel_bt:
            self._cancel_bt()
            self._cancel_bt = None
        if self._cancel_tick:
            self._cancel_tick()
            self._cancel_tick = None
        await self._async_disconnect()

    @callback
    def _async_device_seen(
        self,
        service_info: bluetooth.BluetoothServiceInfoBleak,
        change: bluetooth.BluetoothChange,
    ) -> None:
        if not self.connected and not self._connecting:
            self.hass.async_create_task(self._async_connect())

    # ----- connection ------------------------------------------------------ #
    async def _async_connect(self) -> None:
        if self._closing or self.connected or self._connecting:
            return
        self._connecting = True
        try:
            ble_device: BLEDevice | None = bluetooth.async_ble_device_from_address(
                self.hass, self.address, connectable=True
            )
            if ble_device is None:
                return  # not in range; the bluetooth callback will retry

            client = await establish_connection(
                BleakClientWithServiceCache,
                ble_device,
                self.name,
                self._on_disconnect,
            )
            self._client = client

            await client.start_notify(DATA_UUID, self._on_frame)

            # Best-effort licence gate — the status read is open (no bond) on the
            # firmware, but proceed if a stack blocks it before bonding.
            if not await self._async_read_status():
                self.licensed = True

            self.connected = True
            _LOGGER.debug(
                "%s: connected (licensed=%s)", self.address, self.licensed
            )
            self._log_link_up()
            self._async_notify()
        except Exception as err:  # noqa: BLE001 - many bleak error types
            _LOGGER.debug("%s: connect failed (%s)", self.address, err)
            await self._async_disconnect()
            self._schedule_reconnect()
        finally:
            self._connecting = False

    @callback
    def _on_disconnect(self, _client: BleakClientWithServiceCache) -> None:
        was_connected = self.connected
        self.connected = False
        self._client = None
        if was_connected:
            self._log_link_down("Bluetooth disconnected")
            self._async_notify()
        if not self._closing:
            self._schedule_reconnect()

    def _schedule_reconnect(self) -> None:
        if self._closing:
            return

        @callback
        def _retry(_now) -> None:
            self.hass.async_create_task(self._async_connect())

        async_call_later(self.hass, RECONNECT_S, _retry)

    async def _async_disconnect(self) -> None:
        client, self._client = self._client, None
        self.connected = False
        if client is not None:
            try:
                await client.disconnect()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("%s: disconnect error (%s)", self.address, err)

    # ----- status ---------------------------------------------------------- #
    @callback
    def async_add_battery_listener(self, cb: Callable[[], None]) -> None:
        """Run ``cb`` once when the receiver first reports a battery (now, if it
        already has)."""
        if self._battery_announced:
            cb()
        else:
            self._battery_listeners.append(cb)

    @property
    def known_model(self) -> str | None:
        """Board model for new entities' device info: detected, else the hint."""
        if self._model:
            return self._model
        if self.status is not None:
            return self.status.model
        return self.model_hint

    def async_add_station_listener(self, cb: Callable[[], None]) -> None:
        """Run ``cb`` once when the receiver first reports station health."""
        if self._station_announced:
            cb()
        else:
            self._station_listeners.append(cb)

    def _announce_station(self) -> None:
        if self._station_announced:
            return
        self._station_announced = True
        for cb in self._station_listeners:
            cb()
        self._station_listeners.clear()

    async def _async_read_status(self) -> bool:
        """Read 0xFFF3: licence flag, board model, battery and power. Returns
        False if the read failed (it is best-effort and never drops the link)."""
        client = self._client
        if client is None:
            return False
        try:
            raw = await client.read_gatt_char(STATUS_UUID)
        except Exception as err:  # noqa: BLE001 - read is optional
            _LOGGER.debug("%s: status read skipped (%s)", self.address, err)
            return False
        self.licensed = is_licensed(raw)
        self.status = parse_status(raw)
        self._update_model(self.status.model)
        if self.status.has_battery and not self._battery_announced:
            self._battery_announced = True
            for cb in self._battery_listeners:
                cb()
            self._battery_listeners.clear()
        return True

    @callback
    def _update_model(self, model: str) -> None:
        """Show the detected board on the device page."""
        if model == self._model:
            return
        reg = dr.async_get(self.hass)
        # This entry's own devices (async_get_device(connections=...) and
        # registry.devices lookups are deprecated). Runs until the model is set.
        # Bluetooth receivers are found by address; wired ones (no connections)
        # by the entry's identifier.
        conn = (dr.CONNECTION_BLUETOOTH, self.address)
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        ident = (DOMAIN, entry.unique_id) if entry is not None else None
        device = next(
            (
                d
                for d in dr.async_entries_for_config_entry(reg, self.entry_id)
                if conn in d.connections or (ident is not None and ident in d.identifiers)
            ),
            None,
        )
        if device is None:
            return  # entities not registered yet; the next status read retries
        if device.model != model:
            reg.async_update_device(device.id, model=model)
        self._model = model

    async def _async_refresh_status(self) -> None:
        if not self.connected:
            return
        if await self._async_read_status():
            self._status_failures = 0
            self._async_notify()
            return
        # The once-a-minute status read doubles as a link check: if the receiver
        # rebooted or vanished without the stack reporting a disconnect, HA would
        # otherwise show "connected" forever and never reconnect. Two misses in a
        # row (a single one can be a busy receiver) drop the link and reconnect.
        self._status_failures += 1
        if self._status_failures >= 2:
            _LOGGER.debug(
                "%s: status read failed twice, reconnecting", self.address
            )
            self._status_failures = 0
            self._log_link_down("no answer to two status reads")
            await self._async_disconnect()
            self._async_notify()
            self._schedule_reconnect()

    # ----- data ------------------------------------------------------------ #
    @callback
    def _on_frame(self, _char, data: bytearray) -> None:
        self._frames_rx += 1
        parsed = parse_frame(data)
        if parsed is None:
            self._frames_bad += 1
            return
        self._ingest(*parsed)

    @callback
    def _ingest(self, mac: str, rssi: int, channel: int | None, msg: bytes) -> None:
        """Merge one ODID message (from any transport) into the registry."""
        now = time.monotonic()
        drone = self.drones.get(mac)
        is_new = drone is None
        if drone is None:
            drone = DarsDrone(mac=mac, first=now)
            self.drones[mac] = drone
        drone.rssi = rssi
        drone.channel = channel
        drone.last = now
        apply_message(drone, msg)
        # First time we see a real serial (Basic-ID id_type 1), kick off a
        # one-shot FAA make/model lookup in the background (if the option is on).
        serial = drone.uas_id
        if (
            self.faa_lookup
            and drone.id_type == 1
            and serial
            and serial not in self._faa_seen
        ):
            self._faa_seen.add(serial)
            self.hass.async_create_task(self._async_faa(serial))
        # Surface a brand-new drone immediately; steady-state refreshes ride the
        # 1 s tick so we don't rewrite entity state on every single frame.
        if is_new:
            self._async_notify()

    async def _async_faa(self, serial: str) -> None:
        """Resolve a serial's FAA make/model, then refresh entities if found."""
        info = await self.faa.async_lookup(serial)
        if info.get("found"):
            self._async_notify()

    @callback
    def _async_tick(self, _now) -> None:
        cutoff = time.monotonic() - DRONE_EXPIRE_S
        stale = [mac for mac, drone in self.drones.items() if drone.last < cutoff]
        for mac in stale:
            del self.drones[mac]
        self._diag_ticks += 1
        if self._diag_ticks * TICK_S >= 10:
            self._diag_ticks = 0
            _LOGGER.debug(
                "%s: connected=%s frames=%d bad=%d drones=%d",
                self.address,
                self.connected,
                self._frames_rx,
                self._frames_bad,
                len(self.drones),
            )
            self._frames_rx = 0
            self._frames_bad = 0
        # Battery and power change slowly; re-read the status once a minute.
        self._status_ticks += 1
        if self.connected and self._status_ticks * TICK_S >= STATUS_REFRESH_S:
            self._status_ticks = 0
            self.hass.async_create_task(self._async_refresh_status())
        self._async_notify()

    # ----- helpers for entities ------------------------------------------- #
    @property
    def device_connections(self) -> set[tuple[str, str]]:
        """Device-registry connections for this receiver (its BLE address)."""
        return {(dr.CONNECTION_BLUETOOTH, self.address)}

    # Model shown on the device page when the transport has no status read.
    model_hint: str | None = None

    @callback
    def _faa_merge(self, drone: DarsDrone, item: dict) -> dict:
        """Add cached FAA make/model/registration onto a drone's dict view."""
        info = self.faa.cached(drone.uas_id)
        if info and info.get("found"):
            if info.get("make"):
                item["make"] = info["make"]
            if info.get("model"):
                item["model"] = info["model"]
            if info.get("registration"):
                item["faa_registration"] = info["registration"]
        return item

    @callback
    def drone_payload(self) -> list[dict]:
        """Full drone list (strongest signal first) for the count sensor's
        `drones` attribute, each enriched with FAA make/model when known."""
        drones = sorted(
            self.drones.values(),
            key=lambda d: d.rssi if d.rssi is not None else -999,
            reverse=True,
        )
        return [self._faa_merge(d, d.as_dict()) for d in drones]

    @callback
    def nearest(self) -> DarsDrone | None:
        """Drone with the strongest signal (RSSI closest to 0) that has a
        position fix — used for the map tracker and 'nearest' sensors."""
        located = [d for d in self.drones.values() if d.lat is not None]
        if not located:
            return None
        return max(located, key=lambda d: d.rssi if d.rssi is not None else -999)

    @callback
    def active_serials(self) -> set[str]:
        """Serials (uasId) of currently-detected, serial-identified drones.
        Per-drone trackers are keyed by serial so a drone that rotates its BLE
        MAC keeps ONE tracker rather than spawning a new entity each time."""
        return {d.uas_id for d in self.drones.values() if d.uas_id}

    @callback
    def drone_for_serial(self, serial: str) -> DarsDrone | None:
        """The freshest currently-active drone reporting this serial, or None if
        no active drone has it right now."""
        best: DarsDrone | None = None
        for d in self.drones.values():
            if d.uas_id == serial and (best is None or d.last > best.last):
                best = d
        return best
