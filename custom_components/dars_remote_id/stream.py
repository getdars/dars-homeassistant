"""Wired feed for D.A.R.S. receivers: USB serial or TCP.

The receiver sends a MAVLink v2 stream (HEARTBEAT once a second plus one
DARS_RID frame per Remote ID message) over:

* USB, when the receiver is in USB mode; Home Assistant opens the serial port.
* RS485 (M5Stack ToughC5), in any mode; an RS485-to-Ethernet bridge such as the
  Waveshare RS485 TO ETH (B) in TCP-server mode turns it into a TCP stream.
* Ethernet (Waveshare ESP32-P4-NANO), TCP port 4196: a login that proves we know the
  access code without sending it, then the same stream plus DARS_STATUS (station
  health) every 10 s.

This coordinator reuses the Bluetooth coordinator's drone registry, entity
helpers and make/model lookup; only the link is different. The link counts as
up while frames arrive, and is reopened when the port or socket closes or when
nothing valid has arrived for ``STREAM_IDLE_S`` seconds.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import logging
import secrets
from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import async_track_time_interval

from .const import (
    AUTH_RETRY_S,
    CONNECTION_NETWORK,
    LOCKED_RETRY_S,
    CONNECTION_USB,
    RECONNECT_S,
    STREAM_BAUD,
    STREAM_IDLE_S,
    TICK_S,
)
from .coordinator import DarsCoordinator
from .decoder import (
    MAV_MSG_DARS_RID,
    MAV_MSG_DARS_STATUS,
    STATION_FAULT_REASONS,
    MavlinkParser,
    parse_dars_rid,
    parse_station,
)

_LOGGER = logging.getLogger(__name__)


class DarsAuthError(Exception):
    """The receiver refused the access code (``locked``: too many wrong codes)."""

    def __init__(self, locked: bool) -> None:
        super().__init__("logins locked for a minute" if locked else "wrong access code")
        self.locked = locked


def login_answer(nonce_line: str, code: str) -> str:
    """Answer to "NONCE <nonce> <board id>": proves we know the access code.

    The code never crosses the network. The 100000 rounds are part of the
    protocol; they make guessing the code from a recorded login slow.
    """
    _, nonce, board = nonce_line.split()
    norm = "".join(c for c in code.upper() if c.isalnum())
    key = hashlib.pbkdf2_hmac("sha256", norm.encode(), f"DARS-P4:{board}".encode(), 100000)
    cnonce = secrets.token_hex(16)
    proof = hmac.new(key, f"DARS-LOGIN1:{nonce}:{cnonce}".encode(), hashlib.sha256)
    return f"LOGIN {cnonce} {proof.hexdigest()}"


async def _async_login(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, code: str
) -> None:
    """P4-NANO login: HELLO, NONCE from the board, LOGIN with our proof, OK."""

    async def ask(text: str) -> bytes:
        writer.write(f"{text}\n".encode())
        await writer.drain()
        return (await asyncio.wait_for(reader.readline(), timeout=8)).strip()

    line = await ask("HELLO")
    if line.startswith(b"NONCE "):
        # ~0.1 s of key stretching: not in the event loop.
        line = await ask(
            await asyncio.to_thread(login_answer, line.decode("ascii", "replace"), code)
        )
    if line == b"OK":
        return
    await _async_close_writer(writer)
    if line == b"LOCKED":
        raise DarsAuthError(True)
    if line == b"DENIED":
        raise DarsAuthError(False)
    raise ConnectionError(f"unexpected login answer {line!r}")


async def async_open_stream(
    connection: str, target: str, port: int | None, code: str | None = None
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Open the serial port or TCP socket (and log in, with a code). Raises on failure."""
    if connection == CONNECTION_NETWORK:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(target, port), timeout=10
        )
        if code:
            try:
                await _async_login(reader, writer, code)
            except DarsAuthError:
                raise
            except Exception:
                await _async_close_writer(writer)
                raise
        return reader, writer
    # Imported here so a missing serial package only affects wired entries.
    import serial_asyncio_fast  # noqa: PLC0415

    reader, writer = await asyncio.wait_for(
        serial_asyncio_fast.open_serial_connection(url=target, baudrate=STREAM_BAUD),
        timeout=10,
    )
    # Leave the ESP32's USB-Serial/JTAG reset lines released. RTS first: the
    # chip resets on RTS asserted with DTR released, so never pass that state.
    ser = getattr(writer.transport, "serial", None)
    if ser is not None:
        with contextlib.suppress(Exception):
            ser.rts = False
            ser.dtr = False
    return reader, writer


async def _async_close_writer(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(writer.wait_closed(), timeout=2)


async def async_probe_stream(
    connection: str, target: str, port: int | None, timeout: float = 6.0,
    code: str | None = None,
) -> bool:
    """Config-flow check: does a D.A.R.S. MAVLink stream arrive here?
    Raises DarsAuthError when a P4-NANO refuses the access code."""
    _LOGGER.debug("probe %s %s:%s: opening", connection, target, port)
    reader, writer = await async_open_stream(connection, target, port, code)
    _LOGGER.debug("probe %s: opened, waiting for frames", target)
    parser = MavlinkParser()
    got = 0
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while (remaining := deadline - loop.time()) > 0:
            try:
                data = await asyncio.wait_for(reader.read(1024), remaining)
            except asyncio.TimeoutError:
                break
            if not data:
                break
            got += len(data)
            if parser.feed(data):
                _LOGGER.debug("probe %s: D.A.R.S. frames found", target)
                return True
        _LOGGER.debug("probe %s: no frames (%d bytes read)", target, got)
        return False
    finally:
        await _async_close_writer(writer)


class DarsStreamCoordinator(DarsCoordinator):
    """Drone registry fed by a USB-serial or TCP MAVLink stream."""

    def __init__(
        self,
        hass: HomeAssistant,
        connection: str,
        target: str,
        port: int | None,
        name: str,
        *,
        entry_id: str,
        faa_lookup: bool = True,
        code: str | None = None,
    ) -> None:
        label = f"{target}:{port}" if connection == CONNECTION_NETWORK else target
        super().__init__(hass, label, name, entry_id=entry_id, faa_lookup=faa_lookup)
        # Keep the original spelling (the base class upper-cases BLE addresses).
        self.address = label
        self.connection = connection
        self._target = target
        self._port = port
        self.model_hint = (
            "D.A.R.S. receiver (USB)"
            if connection == CONNECTION_USB
            else "D.A.R.S. receiver (RS485 / network)"
        )
        # Shown as the drone's "source": the wired feed doesn't say which radio
        # heard it, so say how it reached Home Assistant instead.
        self._via = "USB" if connection == CONNECTION_USB else "RS485 (network)"
        self._task: asyncio.Task | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._code = code or None
        self._reauth_started = False
        # A wired receiver should never drop, and Home Assistant hides info
        # messages by default: warn.
        self._link_log_level = logging.WARNING

    @property
    def device_connections(self) -> set[tuple[str, str]]:
        # No Bluetooth address; the device is identified by its config entry.
        return set()

    # ----- lifecycle ------------------------------------------------------- #
    async def async_start(self) -> None:
        # The 1 s housekeeping tick only (no Bluetooth callback).
        self._cancel_tick = async_track_time_interval(
            self.hass, self._async_tick, timedelta(seconds=TICK_S)
        )
        self._task = self.hass.async_create_background_task(
            self._async_run(), f"dars_remote_id stream {self.address}"
        )

    async def async_stop(self) -> None:
        self._closing = True
        if self._cancel_tick:
            self._cancel_tick()
            self._cancel_tick = None
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None
        await self._async_close()

    async def _async_close(self) -> None:
        writer, self._writer = self._writer, None
        was = self.connected
        self.connected = False
        if writer is not None:
            await _async_close_writer(writer)
        if was:
            self._async_notify()

    async def _async_run(self) -> None:
        while not self._closing:
            wait = RECONNECT_S
            try:
                reader, self._writer = await async_open_stream(
                    self.connection, self._target, self._port, self._code
                )
                _LOGGER.debug("%s: stream opened", self.address)
                self._log_link_down(await self._async_read(reader))
            except asyncio.CancelledError:
                raise
            except DarsAuthError as err:
                # Never retry a refused code quickly: 5 wrong codes lock every login
                # on the receiver for a minute (the D.A.R.S. Viewer too).
                wait = LOCKED_RETRY_S if err.locked else AUTH_RETRY_S
                self._log_link_down("access code refused")
                _LOGGER.warning(
                    "%s: the receiver refused the access code (%s); trying again in %d s. "
                    "If the code was changed, enter the new one (Reconfigure)",
                    self.address, err, int(wait),
                )
                if not err.locked and not self._reauth_started:
                    self._reauth_started = True
                    entry = self.hass.config_entries.async_get_entry(self.entry_id)
                    if entry is not None:
                        entry.async_start_reauth(self.hass)
            except Exception as err:  # noqa: BLE001 - serial/socket errors vary
                _LOGGER.debug("%s: stream error (%s)", self.address, err)
                self._log_link_down(str(err) or type(err).__name__)
            await self._async_close()
            if self._closing:
                break
            await asyncio.sleep(wait)

    async def _async_read(self, reader: asyncio.StreamReader) -> str:
        """Read until the stream ends; returns why it ended (for the log)."""
        parser = MavlinkParser()
        while not self._closing:
            try:
                data = await asyncio.wait_for(reader.read(1024), STREAM_IDLE_S)
            except asyncio.TimeoutError:
                return f"no data for {STREAM_IDLE_S:.0f} s"
            if not data:
                return "closed by the receiver"
            frames = parser.feed(data)
            self._frames_bad += parser.bad_frames
            parser.bad_frames = 0
            if not frames:
                continue
            if not self.connected:
                self.connected = True
                self._log_link_up()
                self._async_notify()
            for msg_id, payload in frames:
                if msg_id == MAV_MSG_DARS_STATUS:
                    self._on_station(parse_station(payload))
                    continue
                if msg_id != MAV_MSG_DARS_RID:
                    continue  # heartbeat: only keeps the link alive
                parsed = parse_dars_rid(payload)
                if parsed is None:
                    self._frames_bad += 1
                    continue
                self._frames_rx += 1
                self._ingest(*parsed)
                drone = self.drones.get(parsed[0])
                if drone is not None:
                    drone.via = self._via
        return "stopped"

    def _on_station(self, st: dict) -> None:
        """Station health from a P4-NANO. Logs a restart it did by itself."""
        prev = self.station
        self.station = st
        self._via = "Network"
        if self._model != "Waveshare ESP32-P4-NANO (PoE)":
            self._update_model("Waveshare ESP32-P4-NANO (PoE)")
        if prev is not None and prev["starts"] != st["starts"] and st["last_restart_code"] in STATION_FAULT_REASONS:
            _LOGGER.warning("%s restarted by itself: %s", self.address, st["last_restart"])
        elif prev is None and st["last_restart_code"] in STATION_FAULT_REASONS:
            _LOGGER.info("%s: last restart was: %s", self.address, st["last_restart"])
        self._announce_station()
        self._async_notify()

    # ----- no GATT status on a wired feed --------------------------------- #
    async def _async_refresh_status(self) -> None:
        """The wired stream has no status read; liveness is the idle timeout."""
        return
