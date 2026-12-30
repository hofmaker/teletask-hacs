"""Teletask TCP client — speaks the binary protocol directly to the central unit."""
from __future__ import annotations

import asyncio
import socket
import logging
import math
import struct
from collections.abc import Callable
from dataclasses import dataclass
from enum import IntEnum
from typing import Any

_LOGGER = logging.getLogger(__name__)

TELETASK_STX = 0x02


class FunctionCode(IntEnum):
    """Function ("device type") codes.

    Sources: TDS LIBRARY V3.4/V3.7 (FNC_* constants) and TDS15132 DoIP API
    (2026). Where they differ, the library wins: PICOS/MICROS+ centrals speak
    the library protocol (e.g. 2-byte sensor values).
    """

    RELAY          = 1
    DIMMER         = 2
    PROCES         = 3    # process function
    TIMEDFNC       = 5    # DoIP spec "TIMEDFUNCTION"
    MOTOR          = 6
    LOCMOOD        = 8
    TIMEDMOOD      = 9
    GENMOOD        = 10
    DIMMERGRP      = 13   # DoIP only
    FLAG           = 15
    CLIMATE        = 17   # DoIP (G3) climate control zone; same number as its sensor zone
    SENSOR         = 20   # sensor zone; also the climate zone in the library protocol
    DIGITALINPUT   = 28   # DoIP only: wired digital input, HIGH/LOW
    AUDIO          = 31
    MOTORGRP       = 40   # DoIP only
    RGBGRP         = 41   # DoIP only
    TWGRP          = 42   # DoIP only
    INPUT          = 52   # library FNC_TPKEY: interface push buttons
    SERVICE        = 53
    DISPLAYMESSAGE = 54   # library FNC_MESSAGE; written with CMD_DISPLAY_MESSAGE
    ALARM          = 59   # DoIP only
    COND           = 60
    ACCESS         = 202  # DoIP only: badge reader reports (subscribe to number 1)
    RGB            = 217  # DoIP only
    TW             = 220  # DoIP only: tunable white


# config.json component type → function code.
TYPE_FUNCTIONS: dict[str, FunctionCode] = {
    "RELAY": FunctionCode.RELAY,
    "DIMMER": FunctionCode.DIMMER,
    "DIMMERGRP": FunctionCode.DIMMERGRP,
    "MOTOR": FunctionCode.MOTOR,
    "MOTORGRP": FunctionCode.MOTORGRP,
    "LOCMOOD": FunctionCode.LOCMOOD,
    "GENMOOD": FunctionCode.GENMOOD,
    "TIMEDMOOD": FunctionCode.TIMEDMOOD,
    "FLAG": FunctionCode.FLAG,
    "SENSOR": FunctionCode.SENSOR,
    "CLIMATE": FunctionCode.CLIMATE,
    "COND": FunctionCode.COND,
    "INPUT": FunctionCode.INPUT,
    "DIGITALINPUT": FunctionCode.DIGITALINPUT,
    "TIMEDFNC": FunctionCode.TIMEDFNC,
    "PROCES": FunctionCode.PROCES,
    "SERVICE": FunctionCode.SERVICE,
    "AUDIO": FunctionCode.AUDIO,
    "RGB": FunctionCode.RGB,
    "RGBGRP": FunctionCode.RGBGRP,
    "TW": FunctionCode.TW,
    "TWGRP": FunctionCode.TWGRP,
    "ALARM": FunctionCode.ALARM,
    "DISPLAYMESSAGE": FunctionCode.DISPLAYMESSAGE,
    "ACCESS": FunctionCode.ACCESS,
}

# Functions the central can't be asked about (no LOG / GET).
WRITE_ONLY_FUNCTIONS = frozenset({FunctionCode.DISPLAYMESSAGE})
# Functions that are not part of the 2026 DoIP API (PROSOFT 5 / G3 centrals).
G3_UNSUPPORTED_FUNCTIONS = frozenset({FunctionCode.INPUT, FunctionCode.DISPLAYMESSAGE})
# Largest number of devices put in one 0x23 frame (frame length is one byte).
SUBSCRIBE_GROUP_MAX = 100
# Temperature sensors report Kelvin on G3: float - 273 = degrees Celsius.
G3_TEMPERATURE_OFFSET = 273.0
# A flag belongs to no central unit: "you must use number 0" (DoIP API 4.2).
G3_FLAG_CENTRAL_ID = 0
# Functions that only report through their own subscription, never on GET.
REPORT_ONLY_FUNCTIONS = frozenset({FunctionCode.ACCESS})

# Function codes whose state is one ON/OFF byte.
ON_OFF_FUNCTIONS = frozenset({
    FunctionCode.RELAY, FunctionCode.PROCES, FunctionCode.TIMEDFNC,
    FunctionCode.LOCMOOD, FunctionCode.TIMEDMOOD, FunctionCode.GENMOOD,
    FunctionCode.FLAG, FunctionCode.COND, FunctionCode.SERVICE,
    FunctionCode.DIGITALINPUT,
})


CMD_LOG             = 0x03
CMD_DISPLAY_MESSAGE = 0x04
CMD_GET             = 0x06
CMD_SET             = 0x07
CMD_GROUPGET        = 0x09  # batch state request; central replies with EVENT per output
CMD_ACK             = 0x0A  # acknowledge byte sent by central after valid checksum
CMD_KEEP_ALIVE      = 0x0B  # must be sent immediately after TCP connect
CMD_REFUSED         = 0x0E  # central refuses the connection, then resets it (not in the docs)
CMD_EVENT           = 0x10  # command byte used in all frames sent BY the central
CMD_ACCESS_REPORT   = 0x14  # DoIP: badge access attempt
CMD_SUBSCRIBE       = 0x22  # DoIP: per-device subscription
CMD_SUBSCRIBE_GROUP = 0x23  # DoIP: subscription for a group of devices of one type

# Refusal (0x0E) codes seen on a Palas (PROSOFT 5.0.272). Not documented by
# Teletask; observed: [02 04 0E 00 14] once the 3-day DoIP test period after a
# project download had passed, AND while another client already held the only
# DoIP connection the (test) licence allows; [02 04 0E 03 17] while the central
# was still starting up after a reboot. The central resets the socket right after.
REFUSED_NO_LICENSE = 0x00
REFUSED_STARTING   = 0x03

# Seconds to wait for the central's answer (ACK or refusal) to the handshake.
# A Palas ACKed after about 0.5 s and refused within 0.1 s.
HANDSHAKE_TIMEOUT = 3.0


def refusal_reason(code: int) -> str:
    """Human-readable reason for a 0x0E refusal from the central."""
    if code == REFUSED_NO_LICENSE:
        return (
            "refused by the central (code 0x0E 0x00): no free DoIP connection. "
            "Either the DoIP licence (TDS15132) is missing or its 3-day test period "
            "after the last project download has expired, or another client (a second "
            "Home Assistant, PROSOFT, the Teletask app) already uses the connection"
        )
    if code == REFUSED_STARTING:
        return "refused by the central (code 0x0E 0x03): the central is probably still starting up"
    return f"refused by the central (code 0x0E 0x{code:02X})"


# How long to wait for the acknowledge of a LOG or keep-alive (jeletask: 2 s).
# Longer here: a Palas took 0.5 s for the handshake, and a needless reconnect
# can be refused when the licence allows one connection.
ACK_TIMEOUT = 5.0
KEEP_ALIVE_INTERVAL = 60  # seconds; the central closes an idle socket after some minutes


STATE_OFF    = 0
STATE_ON     = 255
STATE_TOGGLE = 103

# Motor SET settings (library V3.7, DoIP)
MOTOR_UP             = 1
MOTOR_DOWN           = 2
MOTOR_STOP           = 3
MOTOR_GO_TO_POSITION = 11
MOTOR_SLAT_POSITION  = 12  # DoIP only
MOTOR_SUN_PROTECTION = 15

# Climate (sensor zone) SET settings (library V3.7)
TEMP_UP            = 21
TEMP_DOWN          = 22
TEMP_FROST         = 24
TEMP_NIGHT         = 25
TEMP_DAY           = 26
TEMP_SET_NIGHT     = 27
TEMP_SET_DAY       = 29
TEMP_SET_NIGHTCOOL = 56
TEMP_MANUAL_TARGET = 87
TEMP_SET_STANDBY   = 88
TEMP_STANDBY       = 93
TEMP_ONOFF         = 104

CLIMATE_PRESETS = {TEMP_DAY: "day", TEMP_NIGHT: "night", TEMP_STANDBY: "standby", TEMP_FROST: "frost"}
CLIMATE_MODES = {94: "auto", 95: "heat", 96: "cool", 105: "vent", 106: "stop", 107: "heat_plus", 108: "dry"}
CLIMATE_FAN_SPEEDS = {97: "low", 98: "medium", 99: "high", 89: "auto"}

# Audio SET settings (library V3.7 / DoIP)
AUDIO_VOLUME_UP   = 32
AUDIO_VOLUME_DOWN = 33
AUDIO_ON          = 36
AUDIO_OFF         = 37
AUDIO_MUTE        = 77
AUDIO_PRESET_NEXT = 88  # DoIP only
AUDIO_PRESET_PREV = 89  # DoIP only
# Source N (1-based) → setting; the same byte is reported as the zone's state.
AUDIO_SOURCES = {1: 38, 2: 39, 3: 40, 4: 41, 5: 42, 6: 71, 7: 72, 8: 73}

RGB_COLOR = 231  # DoIP: + R, G, B
TW_COLOR  = 230  # DoIP: + Kelvin (2 bytes) + brightness; 0xFEFE / 0xFE = unchanged
TW_UNCHANGED_KELVIN = 0xFEFE
TW_UNCHANGED_BRIGHTNESS = 0xFE

SENS_MAX = 0x3F00  # temperatures at or above this mean "sensor error"
SENS_ERROR_MIN = 0x7FF0  # other sensors: 32752-32767 are error codes

DISPLAY_ASCII_LINE = 16    # characters per line with ascii
DISPLAY_UNICODE_LINE = 8   # characters per line without (UTF-16)
DISPLAY_LINE_BYTES = 16
_DISPLAY_BREAK_AFTER = "-–—/"  # hyphen, en dash, em dash, slash

# Motor sun (high nibble) / wind (low nibble) protection state.
_PROTECTION = {
    0: "not_defined",
    1: "on_controlling",
    2: "on_not_controlling",
    3: "on_overruled",
    4: "off",
}


@dataclass
class TeletaskEvent:
    function: int
    number: int
    state: dict[str, Any]
    raw: bytes = b""  # state bytes as received, for type-dependent decoding (sensors)
    # The central answered a state request without a state: it has no such
    # component (wrong number, or a function it doesn't know). state is {}.
    not_found: bool = False


# ----------------------------------------------------------------------
# Value conversions (TDS LIBRARY V3.7 §6.8)
# ----------------------------------------------------------------------


def _short(data: bytes, offset: int) -> int | None:
    if len(data) < offset + 2:
        return None
    return (data[offset] << 8) | data[offset + 1]


def short_to_celsius(value: int | None) -> float | None:
    """Report value (tenths of Kelvin) → °C; None for a sensor error."""
    if value is None or value >= SENS_MAX:
        return None
    return round(value / 10.0 - 273.0, 1)


def celsius_to_short(celsius: float) -> int:
    return max(0, min(0xFFFF, round((celsius + 273.0) * 10)))


def celsius_to_preset_byte(celsius: float) -> int:
    """Day/night preset SET value: (°C + 40) × 2, 0.5 °C steps."""
    return max(0, min(255, round((celsius + 40.0) * 2)))


def short_to_lux(value: int) -> int:
    return max(0, round(10 ** (value / 40.0) - 1))


# Raw ranges of the analog inputs: (raw offset, raw span).
_ANALOG_RANGES = {
    "4-20ma": (180, 720),
    "0-20ma": (0, 900),
    "0-10v": (0, 1023),
    "5-10v": (0, 1023),
}


def decode_float(data: bytes, offset: int = 0) -> float | None:
    """Read a big-endian IEEE-754 32-bit float (G3 / PROSOFT 5 sensor value).

    Returns None when there are fewer than 4 bytes or the value is not a finite
    number (NaN or infinity).
    """
    chunk = data[offset:offset + 4]
    if len(chunk) < 4:
        return None
    value = struct.unpack(">f", chunk)[0]
    return value if math.isfinite(value) else None


def decode_sensor_g3(sensor_type: str, data: bytes) -> dict[str, Any] | None:
    """Decode a SENSOR report from a G3 central (DoIP API 2026).

    The four state bytes are one big-endian float. Temperatures are sent as
    Kelvin (float - 273 = degrees Celsius); every other sensor type reports its
    value directly (lux, % RH, W, kWh, V, ...).

    TEMPERATURECONTROL (climate zones) is not decoded here: the API describes
    their values as floats in degrees Celsius but does not say whether the 273
    offset applies, so no value is made up.
    """
    sensor_type = (sensor_type or "TEMPERATURE").upper()
    if sensor_type == "TEMPERATURECONTROL":
        return None
    raw = decode_float(data)
    if raw is None:
        return {"state": None, "value": None}
    if sensor_type == "TEMPERATURE":
        value = round(raw - G3_TEMPERATURE_OFFSET, 1)
    elif sensor_type == "PULSECOUNTER":
        value = round(raw)
    else:
        value = round(raw, 2)
    return {"state": value, "value": value}


def decode_sensor(sensor_type: str, data: bytes, config: dict[str, Any] | None = None, *, g3: bool = False) -> dict[str, Any] | None:
    """Decode a SENSOR report according to the sensor type in config.json.

    With ``g3=True`` the report is read the PROSOFT 5 way (4-byte float); the
    default is the G2 layout (2-byte values).

    The central reports every sensor zone in the same layout; only the
    conversion of the 2-byte values depends on the kind of sensor.
    """
    if g3:
        return decode_sensor_g3(sensor_type, data)
    config = config or {}
    sensor_type = (sensor_type or "TEMPERATURE").upper()
    raw = _short(data, 0)
    if raw is None:
        return None
    # Only temperatures are limited to SENS_MAX; pulse counters, power and
    # analog values legitimately go higher, up to the error codes.
    error = raw >= SENS_ERROR_MIN
    result: dict[str, Any]

    if sensor_type in ("TEMPERATURE", "TEMPERATURECONTROL"):
        value = short_to_celsius(raw)
        result = {"state": value, "value": value}
        if sensor_type == "TEMPERATURECONTROL":
            result.update(decode_climate(data))
        return result
    if sensor_type == "HUMIDITY":
        value = None if error else raw
    elif sensor_type == "LIGHT":
        value = None if error else short_to_lux(raw)
    elif sensor_type == "GAS":
        value = None if error else _analog_value(raw, config)
    elif sensor_type == "PULSECOUNTER":
        value = None if error else raw
        result = {"state": value, "value": value}
        if len(data) >= 20:
            total = int.from_bytes(data[16:20], "big")
            ppu = _number(config.get("pulses_per_unit")) or 1
            result["total"] = round(total / ppu, 3)
        return result
    else:
        value = None if error else raw
    return {"state": value, "value": value}


def _number(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _analog_value(raw: int, config: dict[str, Any]) -> float:
    lo, hi = _number(config.get("gas_min")), _number(config.get("gas_max"))
    kind = str(config.get("gas_type", "")).lower()
    if lo is None or hi is None or kind not in _ANALOG_RANGES:
        return raw
    offset, span = _ANALOG_RANGES[kind]
    return round((hi - lo) / span * (raw - offset) + lo, 2)


def decode_climate(data: bytes) -> dict[str, Any]:
    """Decode the climate part of a sensor-zone report (library V3.7 §3.9).

    [0-1] value  [2-3] target  [4-5] day  [6-7] night  [8] standby offset
    [9] active preset  [10] mode  [11] fan speed  [12] power  [13] frost
    protection / window (DoIP)  [14] heating/cooling (DoIP)  [15] direction
    [16-17] night preset when cooling
    """
    result: dict[str, Any] = {
        "current_temperature": short_to_celsius(_short(data, 0)),
        "target_temperature": short_to_celsius(_short(data, 2)),
        "day_preset": short_to_celsius(_short(data, 4)),
        "night_preset": short_to_celsius(_short(data, 6)),
    }
    if len(data) > 8:
        result["standby_offset"] = data[8] / 10.0
    if len(data) > 12:
        result["preset"] = CLIMATE_PRESETS.get(data[9])
        result["mode"] = CLIMATE_MODES.get(data[10])
        result["fan_speed"] = CLIMATE_FAN_SPEEDS.get(data[11])
        result["power"] = "ON" if data[12] == STATE_ON else "OFF"
    if len(data) > 15:
        result["frost_or_window"] = data[13]
        result["output"] = data[14]  # DoIP: 128 = cooling, 8 = heating
        result["direction"] = data[15]
    if len(data) > 17:
        result["night_cool_preset"] = short_to_celsius(_short(data, 16))
    return result


def _g3_celsius(data: bytes, offset: int) -> float | None:
    """A G3 climate temperature float, in °C.

    The DoIP API says climate values are °C, but sensor zones of the same
    central report Kelvin. A value above 150 can't be °C indoors, so it is read
    as Kelvin; that way both cases come out right.
    """
    value = decode_float(data, offset)
    if value is None:
        return None
    if value > 150:
        value -= G3_TEMPERATURE_OFFSET
    return round(value, 1)


def decode_climate_g3(data: bytes) -> dict[str, Any] | None:
    """Decode a DoIP (G3) Climate Control zone report (DoIP API 2026, §5.4).

    [0-3] value  [4-7] target  [8-11] day  [12-15] night (floats, °C)
    [16] standby offset (0.1 °C)  [17] active preset  [18] mode  [19] speed
    [20] power  [21] window (255 = open)  [22] 128 cooling / 8 heating
    [23] unused  [24-27] night preset when cooling
    """
    if len(data) < 16:
        return None
    result: dict[str, Any] = {
        "current_temperature": _g3_celsius(data, 0),
        "target_temperature": _g3_celsius(data, 4),
        "day_preset": _g3_celsius(data, 8),
        "night_preset": _g3_celsius(data, 12),
    }
    if len(data) > 16:
        result["standby_offset"] = data[16] / 10.0
    if len(data) > 20:
        result["preset"] = CLIMATE_PRESETS.get(data[17])
        result["mode"] = CLIMATE_MODES.get(data[18])
        result["fan_speed"] = CLIMATE_FAN_SPEEDS.get(data[19])
        result["power"] = "ON" if data[20] == STATE_ON else "OFF"
    if len(data) > 22:
        result["window_open"] = data[21] == STATE_ON
        result["output"] = data[22]  # 128 = cooling, 8 = heating
    if len(data) > 27:
        result["night_cool_preset"] = _g3_celsius(data, 24)
    return result


def _text_fields(data: bytes, offset: int, count: int) -> list[str]:
    """Read ``count`` length-prefixed UTF-8 strings starting at ``offset``."""
    texts: list[str] = []
    for _ in range(count):
        if offset >= len(data):
            break
        length = data[offset]
        texts.append(data[offset + 1:offset + 1 + length].decode("utf-8", "replace"))
        offset += 1 + length
    return texts


# ----------------------------------------------------------------------
# Display messages (TDS LIBRARY V3.7 §3.6 / §6.6)
# ----------------------------------------------------------------------


def _number_list(value: Any) -> list[int]:
    if value is None or value == "":
        return []
    if isinstance(value, int) and not isinstance(value, bool):
        return [value]
    if isinstance(value, str):
        value = value.split(",")
    return [int(str(v).strip()) for v in value]


def display_targets(config: dict[str, Any]) -> tuple[list[int], list[int]]:
    """Bus and interface address lists of a DISPLAYMESSAGE component.

    ``bus_numbers``/``address_numbers`` are comma-separated strings or lists. Left out, the message goes to every display (0, 0).
    """
    buses = _number_list(config.get("bus_numbers"))
    addresses = _number_list(config.get("address_numbers"))
    if not buses and not addresses:
        return [0], [0]
    if len(buses) != len(addresses):
        raise ValueError("bus_numbers and address_numbers must list the same number of entries")
    return buses, addresses


def display_line_length(ascii_mode: bool) -> int:
    return DISPLAY_ASCII_LINE if ascii_mode else DISPLAY_UNICODE_LINE


def wrap_display_text(text: str, length: int) -> tuple[str, str]:
    """Spread one text over the two display lines.

    Line 1 ends at the last space (dropped), or after a hyphen, dash or slash
    (kept), that still fits; a word longer than a line is split.
    """
    text = " ".join(text.split())
    if len(text) <= length:
        return text, ""
    end = length
    while end > 0 and text[end] != " " and text[end - 1] not in _DISPLAY_BREAK_AFTER:
        end -= 1
    if end == 0:
        end = length
    return text[:end].rstrip(), text[end:].strip()


def _display_line_bytes(text: str, ascii_mode: bool) -> bytes:
    if ascii_mode:
        encoded = text.encode("ascii", "replace")[:DISPLAY_LINE_BYTES]
        return encoded.ljust(DISPLAY_LINE_BYTES, b" ")
    encoded = b""
    for char in text:
        unit = char.encode("utf-16-be")
        if len(encoded) + len(unit) > DISPLAY_LINE_BYTES:
            break
        encoded += unit
    while len(encoded) < DISPLAY_LINE_BYTES:
        encoded += " ".encode("utf-16-be")
    return encoded


class TeletaskNotConnectedError(Exception):
    """A command could not be sent because the central is not connected."""


class TeletaskNoAckError(TeletaskNotConnectedError):
    """The central did not acknowledge a frame; the connection was dropped."""


class TeletaskClient:
    """Async TCP client for the Teletask binary protocol."""

    def __init__(
        self,
        host: str,
        port: int,
        event_callback: Callable[[TeletaskEvent], None],
        disconnect_callback: Callable[[], None] | None = None,
        central_id: int = 1,
        send_checksum: bool = True,
        send_gap: float = 0.0,
        flag_central_id: int | None = None,
    ) -> None:
        # G3 centrals (PROSOFT 5) no longer want the trailing checksum byte on
        # frames we send; with it they stay silent and close the connection.
        self._send_checksum = send_checksum
        # G3 centrals drop frames that arrive close together (observed on a Palas:
        # keep-alive + subscribe + state request within 20 ms gave 2 ACKs and no
        # reports). With a gap every frame is sent alone and the next one waits.
        self._send_gap = send_gap
        self._send_lock = asyncio.Lock()
        self.host = host
        self.port = port
        self._central_id = central_id
        # Central number for flags, when it differs from central_id (G3 uses 0).
        self._flag_central_id = flag_central_id
        self._event_callback = event_callback
        self._disconnect_callback = disconnect_callback
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._connected = False
        self._keep_alive_task: asyncio.Task | None = None
        self._receive_task: asyncio.Task | None = None
        self._subscribed_components: list[tuple[int, int]] = []
        # (function, number) we asked the state of: a reply without a state
        # for one of these means the central has no such component.
        self._requested: set[tuple[int, int]] = set()
        # The frame that waits for its acknowledge; _send_lock keeps other
        # frames off the wire meanwhile.
        self._ack_waiter: asyncio.Future[None] | None = None
        self.last_error: str | None = None  # why the last connect failed or the connection dropped
        self.refusal_code: int | None = None  # code of the last 0x0E refusal, if any

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------

    async def connect(self) -> bool:
        """Open the connection and check that the central accepts it.

        Returns True only when the central answered the handshake with an ACK.
        A refusal (0x0E), silence, a reset or a close right after connecting
        returns False, with the reason
        in ``last_error`` and, for a refusal, the code in ``refusal_code``.
        """
        # A previous connection may still be half open (reset by the central,
        # or left behind after a failed send). Close it first so it can't
        # linger on the central or feed a stale receive loop.
        await self._close_transport()
        self.refusal_code = None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port),
                timeout=10,
            )
        except (OSError, asyncio.TimeoutError) as exc:
            return self._connect_failed(str(exc) or type(exc).__name__)

        sock = writer.get_extra_info("socket")
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        self._reader, self._writer = reader, writer

        # Send the mandatory handshake and wait for the central's verdict.
        try:
            _LOGGER.debug("TX KEEP_ALIVE   raw: %s (handshake)", self._build_keep_alive().hex(" "))
            writer.write(self._build_keep_alive())
            await writer.drain()
            pending = await self._read_handshake_reply(reader)
        except (OSError, asyncio.IncompleteReadError) as exc:
            await self._close_transport()
            return self._connect_failed(
                f"connection closed by the central right after connecting ({exc or type(exc).__name__})"
            )
        if pending is None:
            await self._close_transport()
            return self._connect_failed(self.last_error or "refused by the central")

        self._connected = True
        self.last_error = None
        _LOGGER.info("Connected to Teletask central at %s:%s", self.host, self.port)
        self._receive_task = asyncio.ensure_future(self._receive_loop(reader, pending))
        self._keep_alive_task = asyncio.ensure_future(self._keep_alive_loop())
        if self._send_gap:
            await asyncio.sleep(self._send_gap)
        return True

    def _connect_failed(self, reason: str) -> bool:
        # The hub decides what to log: it reports the first failure of an
        # outage, not every 30-second retry.
        self.last_error = reason
        _LOGGER.debug("Failed to connect to Teletask central: %s", reason)
        return False

    async def _read_handshake_reply(self, reader: asyncio.StreamReader) -> bytearray | None:
        """Wait for the central's answer to the handshake KEEP_ALIVE.

        Returns the bytes received after the ACK (handed to the receive loop),
        or None when the central refused or closed the connection or stayed
        silent (``last_error`` says why).
        """
        buf = bytearray()
        deadline = asyncio.get_running_loop().time() + HANDSHAKE_TIMEOUT
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                # Every frame is acknowledged, so this central isn't usable.
                self.last_error = "no acknowledge for KEEP_ALIVE"
                return None
            try:
                data = await asyncio.wait_for(reader.read(256), timeout=remaining)
            except asyncio.TimeoutError:
                continue
            if not data:
                if buf and self._take_refusal(buf):
                    return None
                self.last_error = "connection closed by the central right after connecting"
                return None
            _LOGGER.debug("RX raw (%d bytes): %s (handshake)", len(data), data.hex(" "))
            buf.extend(data)
            if buf[0] == CMD_ACK:
                return buf[1:]
            if self._take_refusal(buf):
                return None
            if buf[0] == TELETASK_STX and len(buf) >= 2 and len(buf) >= buf[1] + 1:
                return buf  # a complete frame that isn't a refusal: accepted

    def _take_refusal(self, buf: bytes | bytearray) -> bool:
        """True (and last_error set) when buf starts with a 0x0E refusal frame."""
        if len(buf) < 4 or buf[0] != TELETASK_STX or buf[2] != CMD_REFUSED:
            return False
        self._note_refusal(buf[3])
        return True

    def _note_refusal(self, code: int) -> None:
        self.refusal_code = code
        self.last_error = refusal_reason(code)
        _LOGGER.debug("RX REFUSED code 0x%02X: %s", code, self.last_error)

    @property
    def license_refused(self) -> bool:
        """Refused with code 0x00: no licence, test period over, or connection in use."""
        return self.refusal_code == REFUSED_NO_LICENSE

    async def disconnect(self) -> None:
        await self._close_transport()

    async def _close_transport(self) -> None:
        """Stop the background tasks and close the socket, without callbacks."""
        self._connected = False
        self._fail_ack_waiter()
        self._stop_tasks()
        writer, self._writer, self._reader = self._writer, None, None
        if writer is not None:
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=2)
            except Exception:  # already reset or closed
                pass

    def _stop_tasks(self) -> None:
        try:
            current = asyncio.current_task()
        except RuntimeError:  # called outside the event loop
            current = None
        for task in (self._keep_alive_task, self._receive_task):
            if task is not None and task is not current and not task.done():
                task.cancel()
        self._keep_alive_task = None
        self._receive_task = None

    @property
    def connected(self) -> bool:
        return self._connected

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------

    async def set_state(self, function: int, number: int, param1: int, *data: int | None) -> None:
        await self._send(self._build_set(function, number, param1, *data), strict=True)

    async def display_message(
        self,
        buses: list[int],
        addresses: list[int],
        line1: str,
        line2: str,
        *,
        is_message: bool,
        ascii_mode: bool,
        beeps: int,
    ) -> None:
        await self._send(self._build_display_message(
            buses, addresses, line1, line2,
            is_message=is_message, ascii_mode=ascii_mode, beeps=beeps,
        ), strict=True)

    async def subscribe_device(self, function: int, number: int) -> None:
        """DoIP per-device subscription (0x22); needed for badge access reports."""
        await self._send(self._frame(bytes([
            CMD_SUBSCRIBE, self._central_for(function), function,
            (number >> 8) & 0xFF, number & 0xFF, STATE_ON,
        ])))

    async def subscribe_devices(self, function: int, numbers: list[int]) -> None:
        """DoIP subscription for several devices of one type (0x23).

        Sent in chunks so a frame never exceeds the one-byte length field. A single
        device is sent as 0x22.
        """
        for start in range(0, len(numbers), SUBSCRIBE_GROUP_MAX):
            chunk = numbers[start:start + SUBSCRIBE_GROUP_MAX]
            if len(chunk) == 1:
                await self.subscribe_device(function, chunk[0])
                continue
            payload = bytes([CMD_SUBSCRIBE_GROUP, self._central_for(function), function])
            for number in chunk:
                payload += bytes([(number >> 8) & 0xFF, number & 0xFF])
            payload += bytes([STATE_ON])
            await self._send(self._frame(payload))

    async def get_state(self, function: int, number: int) -> None:
        self._requested.add((function, number))
        await self._send(self._build_get(function, number))

    async def groupget(self, function: int, number: int) -> None:
        self._requested.add((function, number))
        await self._send(self._build_groupget(function, [number]))

    async def log_subscribe(self, function: int) -> None:
        """Subscribe for push events for ALL components of a function type.

        The central only reports changes after this, so a LOG it doesn't
        acknowledge leaves us deaf for the whole function type while the
        connection looks fine. Without an acknowledge the connection is
        dropped (TeletaskNoAckError) and the hub reconnects and subscribes
        again.
        """
        await self._send(self._build_log(function), ack=True)

    def clear_subscriptions(self) -> None:
        self._subscribed_components.clear()

    async def subscribe(self, function: int, number: int) -> None:
        self._subscribed_components.append((function, number))

    # ------------------------------------------------------------------
    # Framing
    # ------------------------------------------------------------------

    def _central_for(self, function: int) -> int:
        """Central number to address a device of this type with."""
        if function == FunctionCode.FLAG and self._flag_central_id is not None:
            return self._flag_central_id
        return self._central_id

    def _build_keep_alive(self) -> bytes:
        # KEEP_ALIVE has no parameters — LENGTH=3 means just [CMD_KEEP_ALIVE].
        payload = bytes([CMD_KEEP_ALIVE])
        return self._frame(payload)

    def _build_set(self, function: int, number: int, param1: int, *data: int | None) -> bytes:
        payload = bytes([CMD_SET, self._central_for(function), function, (number >> 8) & 0xFF, number & 0xFF, param1])
        payload += bytes(d & 0xFF for d in data if d is not None)
        return self._frame(payload)

    def _build_display_message(
        self,
        buses: list[int],
        addresses: list[int],
        line1: str,
        line2: str,
        *,
        is_message: bool,
        ascii_mode: bool,
        beeps: int,
    ) -> bytes:
        # [0x04, CEN, bus..., address..., message, ascii, line1 (16), line2 (16), beeps]
        if len(buses) != len(addresses) or not buses:
            raise ValueError("bus and address lists must have the same, non-zero length")
        payload = bytes([CMD_DISPLAY_MESSAGE, self._central_id])
        payload += bytes(b & 0xFF for b in buses) + bytes(a & 0xFF for a in addresses)
        payload += bytes([1 if is_message else 0, 1 if ascii_mode else 0])
        payload += _display_line_bytes(line1, ascii_mode) + _display_line_bytes(line2, ascii_mode)
        payload += bytes([max(0, min(255, beeps))])
        return self._frame(payload)

    def _build_get(self, function: int, number: int) -> bytes:
        payload = bytes([CMD_GET, self._central_for(function), function, (number >> 8) & 0xFF, number & 0xFF])
        return self._frame(payload)

    def _build_log(self, function: int) -> bytes:
        # LOG subscribes for ALL components of a function type: [CMD, FN, 0xFF=subscribe].
        # No component number — this matches the Teletask protocol spec.
        payload = bytes([CMD_LOG, function, 0xFF])
        return self._frame(payload)

    def _build_groupget(self, function: int, numbers: list[int]) -> bytes:
        payload = bytes([CMD_GROUPGET, self._central_for(function), function])
        for n in numbers:
            payload += bytes([(n >> 8) & 0xFF, n & 0xFF])
        return self._frame(payload)

    def _frame(self, payload: bytes) -> bytes:
        # LENGTH includes the STX and LENGTH bytes themselves but NOT the checksum.
        # So: LENGTH = len(payload) + 2 (for STX + LENGTH byte).
        length = len(payload) + 2
        msg = bytes([TELETASK_STX, length]) + payload
        if not self._send_checksum:
            return msg
        checksum = sum(msg) & 0xFF
        return msg + bytes([checksum])

    # ------------------------------------------------------------------
    # Human-readable log helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _cmd_name(cmd: int) -> str:
        return {
            CMD_SET: "SET", CMD_GET: "GET", CMD_LOG: "LOG",
            CMD_GROUPGET: "GROUPGET", CMD_KEEP_ALIVE: "KEEP_ALIVE",
            CMD_EVENT: "EVENT", CMD_ACK: "ACK",
            CMD_DISPLAY_MESSAGE: "DISPLAYMSG", CMD_SUBSCRIBE: "SUBSCRIBE",
            CMD_SUBSCRIBE_GROUP: "SUBSCRIBE_GROUP",
            CMD_ACCESS_REPORT: "ACCESS", CMD_REFUSED: "REFUSED",
        }.get(cmd, f"0x{cmd:02X}")

    @staticmethod
    def _fn_name(fn: int) -> str:
        try:
            return FunctionCode(fn).name
        except ValueError:
            return f"fn={fn}"

    def _describe_tx(self, data: bytes) -> str:
        if len(data) < 3:
            return data.hex(" ")
        cmd = data[2]
        name = self._cmd_name(cmd)
        if cmd == CMD_KEEP_ALIVE:
            return f"{name}"
        if cmd in (CMD_SET, CMD_GET, CMD_GROUPGET) and len(data) >= 8:
            fn  = data[4]
            num = (data[5] << 8) | data[6]
            extra = f" state=0x{data[7]:02X}" if cmd == CMD_SET and len(data) >= 9 else ""
            return f"{name} {self._fn_name(fn)}/{num}{extra}"
        if cmd == CMD_LOG and len(data) >= 5:
            fn = data[3]
            return f"{name} {self._fn_name(fn)}"
        return f"{name} {data.hex(' ')}"

    async def _send(self, data: bytes, *, strict: bool = False, ack: bool = False) -> None:
        """Write a frame to the central.

        With ``strict`` (commands a user asked for) a frame that can't be sent
        raises TeletaskNotConnectedError, so the caller can report it instead
        of pretending it worked. Background traffic (state requests) only logs.

        With ``ack`` (LOG and keep-alive, implies strict) the central must
        acknowledge the frame within ACK_TIMEOUT. The protocol guarantees an
        acknowledge for every frame with a valid checksum, so a missing one
        means the connection no longer works: it is dropped, which makes the
        hub reconnect, and TeletaskNoAckError is raised.
        """
        strict = strict or ack
        if not self._connected or self._writer is None:
            if strict:
                raise TeletaskNotConnectedError(self.last_error or "not connected")
            # Not a warning: while the central is unreachable every entity
            # update would log this, thousands of times. The hub already
            # warns once when the connection is lost.
            _LOGGER.debug("Cannot send %s: not connected", self._describe_tx(data))
            return
        async with self._send_lock:
            if not self._connected or self._writer is None:
                if strict:
                    raise TeletaskNotConnectedError(self.last_error or "not connected")
                return
            _LOGGER.debug("TX %-10s  raw: %s", self._describe_tx(data), data.hex(" "))
            if ack:
                # Set before writing: the acknowledge can arrive during drain().
                self._ack_waiter = asyncio.get_running_loop().create_future()
            try:
                try:
                    self._writer.write(data)
                    await self._writer.drain()
                except (OSError, ConnectionResetError) as exc:
                    _LOGGER.debug("Send failed: %s", exc)
                    self._handle_disconnect(f"send failed: {str(exc) or type(exc).__name__}")
                    if strict:
                        raise TeletaskNotConnectedError(str(exc) or type(exc).__name__) from exc
                    return
                if ack:
                    await self._wait_for_ack(data)
                if self._send_gap:
                    await asyncio.sleep(self._send_gap)
            finally:
                waiter, self._ack_waiter = self._ack_waiter, None
                if waiter is not None and waiter.done() and not waiter.cancelled():
                    waiter.exception()  # read, so asyncio doesn't log it as lost

    async def _wait_for_ack(self, data: bytes) -> None:
        try:
            await asyncio.wait_for(self._ack_waiter, ACK_TIMEOUT)
        except asyncio.TimeoutError:
            reason = f"no acknowledge for {self._describe_tx(data).strip()}"
            # Not logged here: the hub reports the lost connection and why.
            self._handle_disconnect(reason)
            raise TeletaskNoAckError(reason) from None

    def _fail_ack_waiter(self) -> None:
        """A frame waiting for its acknowledge won't get one on a closed connection."""
        if self._ack_waiter is not None and not self._ack_waiter.done():
            self._ack_waiter.set_exception(
                TeletaskNotConnectedError(self.last_error or "connection lost")
            )

    # ------------------------------------------------------------------
    # Receiving
    # ------------------------------------------------------------------

    async def _receive_loop(
        self, reader: asyncio.StreamReader, pending: bytes | bytearray = b""
    ) -> None:
        buffer = bytearray(pending)
        reason = "connection closed by the central"
        handle_pending = bool(buffer)  # first handle what arrived with the handshake
        # Stop when this connection is replaced: a stale loop must never read
        # from (or report the loss of) a newer connection.
        while self._connected and reader is self._reader:
            try:
                if handle_pending:
                    handle_pending = False
                    data = b""
                else:
                    data = await asyncio.wait_for(reader.read(256), timeout=60)
                    if not data:
                        break
                    _LOGGER.debug("RX raw (%d bytes): %s", len(data), data.hex(" "))
                buffer.extend(data)
                while buffer:
                    if buffer[0] == CMD_ACK:
                        _LOGGER.debug("RX ACK")
                        buffer = buffer[1:]
                        if self._ack_waiter is not None and not self._ack_waiter.done():
                            self._ack_waiter.set_result(None)
                        continue
                    event, consumed = self._parse_frame(buffer)
                    if consumed == 0:
                        break
                    buffer = buffer[consumed:]
                    if event is not None:
                        _LOGGER.debug(
                            "RX EVENT  %-8s #%-3d  state=%s",
                            self._fn_name(event.function),
                            event.number,
                            event.state,
                        )
                        try:
                            self._event_callback(event)
                        except Exception as exc:
                            _LOGGER.exception("Event callback error: %s", exc)
                if self.refusal_code is not None:
                    reason = self.last_error or reason
                    break
            except asyncio.TimeoutError:
                continue
            except (OSError, ConnectionResetError) as exc:
                reason = f"connection lost: {str(exc) or type(exc).__name__}"
                break
            except asyncio.CancelledError:
                return
        if reader is self._reader:
            self._handle_disconnect(reason)

    def drop(self, reason: str) -> None:
        """Give up this connection, so the hub makes a new one."""
        self._handle_disconnect(reason)

    def _handle_disconnect(self, reason: str = "connection lost") -> None:
        """Close this connection and notify the hub so it schedules a reconnect."""
        if not self._connected:
            return  # already handled
        self._connected = False
        if self.refusal_code is None:
            self.last_error = reason
        self._fail_ack_waiter()
        # Close the socket and stop the keep-alive now: a connection the
        # central has dropped must not stay half open on our side.
        self._stop_tasks()
        writer, self._writer, self._reader = self._writer, None, None
        if writer is not None:
            try:
                writer.close()
            except Exception:
                pass
        if self._disconnect_callback:
            self._disconnect_callback()

    def _parse_frame(self, buf: bytearray) -> tuple[TeletaskEvent | None, int]:
        if len(buf) < 2:
            return None, 0
        if buf[0] != TELETASK_STX:
            try:
                idx = buf.index(TELETASK_STX, 1)
                _LOGGER.debug("Skipping %d non-STX bytes in buffer", idx)
                return None, idx
            except ValueError:
                return None, len(buf)

        length = buf[1]
        # LENGTH already counts STX + LENGTH byte; total frame = LENGTH + 1 (just the CS byte).
        total = length + 1
        if len(buf) < total:
            return None, 0

        frame = buf[:total]
        expected_cs = sum(frame[:-1]) & 0xFF
        if frame[-1] != expected_cs:
            _LOGGER.warning(
                "Checksum mismatch in frame %s (expected 0x%02X got 0x%02X), skipping byte",
                frame.hex(" "), expected_cs, frame[-1],
            )
            return None, 1

        if frame[2] == CMD_REFUSED and len(frame) >= 5:
            self._note_refusal(frame[3])
            return None, total

        event = self._decode_frame(frame)
        if event is None and len(frame) >= 3:
            _LOGGER.debug("Ignored frame cmd=0x%02X (%s): %s",
                          frame[2], self._cmd_name(frame[2]), frame.hex(" "))
        return event, total

    def _decode_frame(self, frame: bytes) -> TeletaskEvent | None:
        if len(frame) < 4:
            return None
        command = frame[2]

        if command == CMD_ACCESS_REPORT:
            state = self._decode_access(bytes(frame[3:-1]))
            if state is None:
                return None
            return TeletaskEvent(function=FunctionCode.ACCESS, number=1, state=state)

        if len(frame) < 8:
            return None
        if command == CMD_EVENT:
            # [STX, LEN, 0x10, CID, FN, NUM_HI, NUM_LO, ERROR, STATE..., CS]
            if len(frame) < 10:
                return None
            function = frame[4]
            number   = (frame[5] << 8) | frame[6]
            # State bytes start at index 8 (after ERROR byte at [7]).
            state_bytes = bytes(frame[8:-1])
        elif command == CMD_GET:
            if len(frame) == 8 and frame[3] == self._central_for(frame[4]):
                # [STX, 07, 0x06, CID, FN, NUM_HI, NUM_LO, CS]: a PICOS sends a
                # state request back like this, without a state, when it has
                # no such component. A no-CID push has the same length, so it
                # only counts as this when it names a component we asked for.
                key = (frame[4], (frame[5] << 8) | frame[6])
                if key in self._requested:
                    return TeletaskEvent(
                        function=key[0], number=key[1], state={}, not_found=True
                    )
            # PICOS LOG push: [STX, LEN, 0x06, FN, NUM_HI, NUM_LO, STATE..., CS]
            # (PICOS omits the CID byte that MICROS+ includes)
            function = frame[3]
            number   = (frame[4] << 8) | frame[5]
            state_bytes = bytes(frame[6:-1])
        else:
            return None

        state = self._decode_state(function, state_bytes)
        if state is None:
            return None
        return TeletaskEvent(function=function, number=number, state=state, raw=state_bytes)

    @staticmethod
    def _decode_access(data: bytes) -> dict[str, Any] | None:
        # [result, card id (4), unix timestamp (6), len, user, len, reader]
        if len(data) < 12:
            return None
        texts = _text_fields(data, 11, 2)
        return {
            "state": "ALLOWED" if data[0] == STATE_ON else "DENIED",
            "card_id": int.from_bytes(data[1:5], "big"),
            "timestamp": int.from_bytes(data[5:11], "big"),
            "user": texts[0] if texts else "",
            "reader": texts[1] if len(texts) > 1 else "",
        }

    @staticmethod
    def _decode_state(function: int, state_bytes: bytes) -> dict[str, Any] | None:
        if not state_bytes:
            return None
        param1 = state_bytes[0]
        param2 = state_bytes[1] if len(state_bytes) > 1 else 0

        if function in ON_OFF_FUNCTIONS:
            return {"state": "ON" if param1 == STATE_ON else "OFF"}
        if function in (FunctionCode.DIMMER, FunctionCode.DIMMERGRP):
            # Some firmware versions send 0xFF (relay-style "full on") instead of 100.
            # While dimming, 3 more bytes follow (start level, time); byte 0 is the target.
            brightness = 100 if param1 == 0xFF else min(param1, 100)
            return {"state": "ON" if param1 > 0 else "OFF", "brightness": brightness}
        if function in (FunctionCode.MOTOR, FunctionCode.MOTORGRP):
            # [direction, power, protection, requested_pos, current_pos,
            #  time to finish (2, 1/100 s), correction 0 %, correction 100 %]
            direction_map = {1: "UP", 2: "DOWN", 3: "STOP", 6: "START_STOP", 7: "UP_STOP", 8: "DOWN_STOP"}
            direction = direction_map.get(param1, "STOP")
            is_on = param2 == STATE_ON if len(state_bytes) > 1 else param1 in (1, 2)
            result: dict[str, Any] = {
                "state": "ON" if is_on else "OFF",
                "last_direction": direction,
            }
            if len(state_bytes) > 2:
                protection = state_bytes[2]
                result["sun_protection"] = _PROTECTION.get(protection >> 4, "not_defined")
                result["wind_protection"] = _PROTECTION.get(protection & 0x0F, "not_defined")
            if len(state_bytes) > 3:
                result["requested_position"] = state_bytes[3]
            if len(state_bytes) > 4:
                result["current_position"] = state_bytes[4]
            if len(state_bytes) > 6:
                result["seconds_to_finish"] = _short(state_bytes, 5) / 100.0
            return result
        if function == FunctionCode.INPUT:
            # FNC_TPKEY: 1 = short press, 2 = long press (closed), 3 = end of long press
            input_map = {1: "SHORT_PRESS", 2: "CLOSED", 3: "OPEN"}
            return {"state": input_map.get(param1, "OPEN")}
        if function == FunctionCode.CLIMATE:
            return decode_climate_g3(state_bytes)
        if function == FunctionCode.SENSOR:
            # Default decoding (temperature); the hub re-decodes per sensor type.
            return decode_sensor("TEMPERATURE", state_bytes)
        if function == FunctionCode.AUDIO:
            return TeletaskClient._decode_audio(state_bytes)
        if function in (FunctionCode.RGB, FunctionCode.RGBGRP):
            if len(state_bytes) < 3:
                return None
            r, g, b = state_bytes[0], state_bytes[1], state_bytes[2]
            return {"state": "ON" if (r or g or b) else "OFF", "rgb": [r, g, b]}
        if function in (FunctionCode.TW, FunctionCode.TWGRP):
            if len(state_bytes) < 7:
                return None
            brightness = min(state_bytes[6], 100)
            return {
                "state": "ON" if brightness > 0 else "OFF",
                "min_kelvin": _short(state_bytes, 0),
                "max_kelvin": _short(state_bytes, 2),
                "kelvin": _short(state_bytes, 4),
                "brightness": brightness,
            }
        if function == FunctionCode.ALARM:
            result = {"state": "ON" if param1 == STATE_ON else "OFF"}
            if param1 == STATE_ON and len(state_bytes) > 3:
                result["beeps"] = state_bytes[2]
                lines = _text_fields(state_bytes, 4, state_bytes[3])
                result["line1"] = lines[0] if lines else ""
                result["line2"] = lines[1] if len(lines) > 1 else ""
            return result
        return None

    @staticmethod
    def _decode_audio(data: bytes) -> dict[str, Any]:
        # [state/source, volume, field count, source name, track line 1, track line 2]
        code = data[0]
        source = next((n for n, c in AUDIO_SOURCES.items() if c == code), None)
        result: dict[str, Any] = {"state": "OFF" if code == AUDIO_OFF else "ON", "source": source}
        if len(data) > 1:
            result["volume"] = min(data[1], 100)
        if len(data) > 2:
            texts = _text_fields(data, 3, data[2])
            for key, text in zip(("source_name", "track_line1", "track_line2"), texts):
                result[key] = text
        return result

    # ------------------------------------------------------------------
    # Keep-alive
    # ------------------------------------------------------------------

    async def _keep_alive_loop(self) -> None:
        """Send a KEEP_ALIVE every 60s to prevent the central from timing out.

        It must be acknowledged: that also notices a connection that still
        looks open but no longer reaches the central.
        """
        while self._connected:
            await asyncio.sleep(KEEP_ALIVE_INTERVAL)
            if not self._connected:
                return
            try:
                await self._send(self._build_keep_alive(), ack=True)
            except TeletaskNotConnectedError:
                return  # the connection was dropped; the hub reconnects
