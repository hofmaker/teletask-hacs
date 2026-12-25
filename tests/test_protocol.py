"""Unit tests for the Teletask protocol layer — no live central required.

Run with:
    pytest tests/test_protocol.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

# Import client.py directly — avoids homeassistant imports from __init__.py.
sys.path.insert(0, str(Path(__file__).parent.parent / "custom_components" / "teletask"))

from client import (  # noqa: E402
    FunctionCode,
    TeletaskClient,
    TeletaskEvent,
    TELETASK_STX,
    CMD_SET, CMD_GET, CMD_LOG, CMD_GROUPGET, CMD_KEEP_ALIVE, CMD_EVENT, CMD_ACK,
    STATE_ON, STATE_OFF,
    MOTOR_STOP, MOTOR_GO_TO_POSITION,
    TYPE_FUNCTIONS,
    decode_sensor, decode_climate, display_targets, wrap_display_text,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _client() -> TeletaskClient:
    """Return a TeletaskClient that is never actually connected (for framing tests)."""
    return TeletaskClient("localhost", 55957, lambda _: None)


def _checksum(data: bytes) -> int:
    return sum(data) & 0xFF


def _make_event_frame(fn: int, number: int, *state_bytes: int) -> bytes:
    """Build a CMD_EVENT (0x10) frame as the central would send it."""
    body = bytes([
        TELETASK_STX, 0,            # STX + LENGTH placeholder
        CMD_EVENT,                   # 0x10
        1,                           # CID
        fn,                          # function
        (number >> 8) & 0xFF,        # NUM_HI
        number & 0xFF,               # NUM_LO
        0,                           # ERROR byte
        *state_bytes,
    ])
    length = len(body)               # LENGTH = STX(1) + LENGTH(1) + payload bytes
    body = bytes([body[0], length]) + body[2:]
    return body + bytes([_checksum(body)])


def _make_push_frame(fn: int, number: int, *state_bytes: int) -> bytes:
    """Build a CMD_GET (0x06) push frame as PICOS sends it (no CID)."""
    body = bytes([
        TELETASK_STX, 0,
        CMD_GET,                     # 0x06
        fn,
        (number >> 8) & 0xFF,
        number & 0xFF,
        *state_bytes,
    ])
    length = len(body)
    body = bytes([body[0], length]) + body[2:]
    return body + bytes([_checksum(body)])


# ---------------------------------------------------------------------------
# 1. Frame building
# ---------------------------------------------------------------------------

class TestFrameBuilding:
    def test_keep_alive_frame(self):
        c = _client()
        frame = c._build_keep_alive()
        # Expected: [0x02, 0x03, 0x0B, CS]
        assert frame[0] == TELETASK_STX
        assert frame[2] == CMD_KEEP_ALIVE
        assert frame[-1] == _checksum(frame[:-1])
        assert len(frame) == 4

    def test_keep_alive_known_bytes(self):
        """Verified against live central: keep-alive = 02 03 0b 10."""
        frame = _client()._build_keep_alive()
        assert frame == bytes([0x02, 0x03, 0x0B, 0x10])

    def test_set_relay_on(self):
        c = _client()
        frame = c._build_set(FunctionCode.RELAY, 5, STATE_ON)
        assert frame[2] == CMD_SET
        assert frame[3] == 1           # CID
        assert frame[4] == FunctionCode.RELAY
        assert frame[5] == 0x00        # NUM_HI
        assert frame[6] == 0x05        # NUM_LO
        assert frame[7] == STATE_ON
        assert frame[-1] == _checksum(frame[:-1])

    def test_set_relay_off(self):
        frame = _client()._build_set(FunctionCode.RELAY, 5, STATE_OFF)
        assert frame[7] == STATE_OFF
        assert frame[-1] == _checksum(frame[:-1])

    def test_set_dimmer_brightness_50(self):
        frame = _client()._build_set(FunctionCode.DIMMER, 2, 50)
        assert frame[4] == FunctionCode.DIMMER
        assert frame[6] == 0x02        # NUM_LO
        assert frame[7] == 50
        assert len(frame) == 9

    def test_set_with_param2_appended(self):
        """Motor GOTO_POSITION sends two state bytes: [cmd=11, position]."""
        frame = _client()._build_set(FunctionCode.MOTOR, 1, MOTOR_GO_TO_POSITION, 75)
        assert frame[7] == MOTOR_GO_TO_POSITION   # param1 = 11
        assert frame[8] == 75                     # param2 = position
        assert len(frame) == 10
        assert frame[-1] == _checksum(frame[:-1])

    def test_set_motor_stop(self):
        frame = _client()._build_set(FunctionCode.MOTOR, 1, MOTOR_STOP)
        assert frame[7] == 3           # MOTOR_STOP = 3
        assert len(frame) == 9

    def test_get_frame(self):
        frame = _client()._build_get(FunctionCode.RELAY, 5)
        assert frame[2] == CMD_GET
        assert frame[3] == 1           # CID
        assert frame[4] == FunctionCode.RELAY
        assert frame[5] == 0x00
        assert frame[6] == 0x05
        assert frame[-1] == _checksum(frame[:-1])

    def test_log_frame_no_component_number(self):
        """LOG must contain only [CMD_LOG, FN, 0xFF] — no component number."""
        frame = _client()._build_log(FunctionCode.RELAY)
        assert frame[2] == CMD_LOG
        assert frame[3] == FunctionCode.RELAY
        assert frame[4] == 0xFF        # subscribe flag
        assert len(frame) == 6         # STX + LEN + CMD + FN + 0xFF + CS
        assert frame[-1] == _checksum(frame[:-1])

    def test_log_known_bytes_relay(self):
        """Spot-check against hand-calculated value for RELAY log subscribe."""
        frame = _client()._build_log(FunctionCode.RELAY)
        # payload = [0x03, 0x01, 0xFF], length=5
        # msg = [0x02, 0x05, 0x03, 0x01, 0xFF], cs=(2+5+3+1+255)&0xFF=10
        assert frame == bytes([0x02, 0x05, 0x03, 0x01, 0xFF, 0x0A])

    def test_groupget_frame(self):
        frame = _client()._build_groupget(FunctionCode.RELAY, [5])
        assert frame[2] == CMD_GROUPGET
        assert frame[3] == 1           # CID
        assert frame[4] == FunctionCode.RELAY
        assert frame[5] == 0x00
        assert frame[6] == 0x05
        assert frame[-1] == _checksum(frame[:-1])

    def test_checksum_all_frames(self):
        """Every built frame must have a valid checksum."""
        c = _client()
        frames = [
            c._build_keep_alive(),
            c._build_set(FunctionCode.RELAY, 1, STATE_ON),
            c._build_set(FunctionCode.DIMMER, 2, 75),
            c._build_set(FunctionCode.MOTOR, 1, MOTOR_STOP),
            c._build_set(FunctionCode.MOTOR, 1, MOTOR_GO_TO_POSITION, 50),
            c._build_get(FunctionCode.RELAY, 1),
            c._build_log(FunctionCode.RELAY),
            c._build_log(FunctionCode.DIMMER),
            c._build_groupget(FunctionCode.RELAY, [1, 2, 3]),
        ]
        for frame in frames:
            assert frame[-1] == _checksum(frame[:-1]), f"Bad CS in {frame.hex(' ')}"


# ---------------------------------------------------------------------------
# 2. Frame parsing — CMD_EVENT (0x10)
# ---------------------------------------------------------------------------

class TestParseEventFrame:
    def _parse(self, frame: bytes) -> TeletaskEvent | None:
        c = _client()
        buf = bytearray(frame)
        event, consumed = c._parse_frame(buf)
        assert consumed == len(frame)
        return event

    def test_relay_on(self):
        frame = _make_event_frame(FunctionCode.RELAY, 5, STATE_ON)
        evt = self._parse(frame)
        assert evt is not None
        assert evt.function == FunctionCode.RELAY
        assert evt.number == 5
        assert evt.state == {"state": "ON"}

    def test_relay_off(self):
        frame = _make_event_frame(FunctionCode.RELAY, 5, STATE_OFF)
        evt = self._parse(frame)
        assert evt.state == {"state": "OFF"}

    def test_dimmer_brightness_50(self):
        frame = _make_event_frame(FunctionCode.DIMMER, 2, 50)
        evt = self._parse(frame)
        assert evt.function == FunctionCode.DIMMER
        assert evt.number == 2
        assert evt.state["state"] == "ON"
        assert evt.state["brightness"] == 50

    def test_dimmer_off(self):
        frame = _make_event_frame(FunctionCode.DIMMER, 3, 0)
        evt = self._parse(frame)
        assert evt.state["state"] == "OFF"
        assert evt.state["brightness"] == 0

    def test_dimmer_0xff_mapped_to_100(self):
        """PICOS firmware quirk: 0xFF in dimmer event means 100% (not 255%)."""
        frame = _make_event_frame(FunctionCode.DIMMER, 2, 0xFF)
        evt = self._parse(frame)
        assert evt.state["brightness"] == 100
        assert evt.state["state"] == "ON"

    def test_sensor_temperature(self):
        """Temperature: 2-byte big-endian tenths of Kelvin → Celsius.
        0x0B86 = 2950 → 2950/10 - 273 = 22.0°C  (from a live central log)."""
        frame = _make_event_frame(FunctionCode.SENSOR, 19, 0x0B, 0x86)
        evt = self._parse(frame)
        assert evt.function == FunctionCode.SENSOR
        assert evt.state["value"] == pytest.approx(22.0)

    def test_motor_moving_up(self):
        """MOTOR: byte[0]=direction, byte[1]=power, byte[4]=position."""
        frame = _make_event_frame(FunctionCode.MOTOR, 1, 1, STATE_ON, 0, 0, 80)
        evt = self._parse(frame)
        assert evt.state["last_direction"] == "UP"
        assert evt.state["state"] == "ON"
        assert evt.state["current_position"] == 80

    def test_motor_stopped(self):
        """MOTOR STOP: direction=3, power=OFF."""
        frame = _make_event_frame(FunctionCode.MOTOR, 1, 3, STATE_OFF, 0, 0, 50)
        evt = self._parse(frame)
        assert evt.state["last_direction"] == "STOP"
        assert evt.state["state"] == "OFF"
        assert evt.state["current_position"] == 50

    def test_flag_on(self):
        frame = _make_event_frame(FunctionCode.FLAG, 4, STATE_ON)
        evt = self._parse(frame)
        assert evt.state == {"state": "ON"}

    def test_genmood_off(self):
        frame = _make_event_frame(FunctionCode.GENMOOD, 2, STATE_OFF)
        evt = self._parse(frame)
        assert evt.state == {"state": "OFF"}

    def test_bad_checksum_returns_none(self):
        frame = bytearray(_make_event_frame(FunctionCode.RELAY, 5, STATE_ON))
        frame[-1] ^= 0xFF              # corrupt checksum
        c = _client()
        event, consumed = c._parse_frame(frame)
        assert event is None
        assert consumed == 1           # skip one byte

    def test_too_short_frame_waits(self):
        frame = _make_event_frame(FunctionCode.RELAY, 5, STATE_ON)
        truncated = bytearray(frame[:-2])  # missing last 2 bytes
        c = _client()
        event, consumed = c._parse_frame(truncated)
        assert event is None
        assert consumed == 0           # wait for more data

    def test_leading_garbage_skipped(self):
        frame = _make_event_frame(FunctionCode.RELAY, 5, STATE_ON)
        garbage = bytes([0xDE, 0xAD]) + frame
        c = _client()
        event, consumed = c._parse_frame(bytearray(garbage))
        assert event is None
        assert consumed == 2           # skip garbage, stop at STX


# ---------------------------------------------------------------------------
# 3. Frame parsing — CMD_GET (0x06) LOG push (PICOS, no CID)
# ---------------------------------------------------------------------------

class TestParsePushFrame:
    def _parse(self, frame: bytes) -> TeletaskEvent | None:
        c = _client()
        buf = bytearray(frame)
        event, consumed = c._parse_frame(buf)
        assert consumed == len(frame)
        return event

    def test_relay_push_on(self):
        frame = _make_push_frame(FunctionCode.RELAY, 5, STATE_ON)
        evt = self._parse(frame)
        assert evt is not None
        assert evt.function == FunctionCode.RELAY
        assert evt.number == 5
        assert evt.state == {"state": "ON"}

    def test_relay_push_off(self):
        frame = _make_push_frame(FunctionCode.RELAY, 5, STATE_OFF)
        evt = self._parse(frame)
        assert evt.state == {"state": "OFF"}

    def test_dimmer_push_with_multi_state_bytes(self):
        """PICOS dimmer push includes extra trailing bytes — parser must not crash."""
        # From live log: State: 32 01 00 1E 00 01 00 FF  (brightness=50, power=ON, ...)
        frame = _make_push_frame(FunctionCode.DIMMER, 2, 0x32, 0x01, 0x00, 0x1E, 0x00, 0x01, 0x00, 0xFF)
        evt = self._parse(frame)
        assert evt.state["state"] == "ON"
        assert evt.state["brightness"] == 50

    def test_high_component_number(self):
        """Numbers above 255 use both NUM_HI and NUM_LO correctly."""
        frame = _make_push_frame(FunctionCode.RELAY, 300, STATE_ON)
        evt = self._parse(frame)
        assert evt.number == 300


# ---------------------------------------------------------------------------
# 4. State decoding — _decode_state
# ---------------------------------------------------------------------------

class TestDecodeState:
    def _decode(self, fn: int, *bytes_: int):
        return TeletaskClient._decode_state(fn, bytes(bytes_))

    def test_relay_on(self):
        assert self._decode(FunctionCode.RELAY, STATE_ON) == {"state": "ON"}

    def test_relay_off(self):
        assert self._decode(FunctionCode.RELAY, STATE_OFF) == {"state": "OFF"}

    def test_relay_non_255_is_off(self):
        assert self._decode(FunctionCode.RELAY, 1)["state"] == "OFF"

    def test_dimmer_brightness(self):
        s = self._decode(FunctionCode.DIMMER, 75)
        assert s["state"] == "ON"
        assert s["brightness"] == 75

    def test_dimmer_0xff(self):
        s = self._decode(FunctionCode.DIMMER, 0xFF)
        assert s["brightness"] == 100
        assert s["state"] == "ON"

    def test_dimmer_zero(self):
        s = self._decode(FunctionCode.DIMMER, 0)
        assert s["state"] == "OFF"
        assert s["brightness"] == 0

    def test_dimmer_clamps_above_100(self):
        # Values 101-254 should be clamped to 100
        s = self._decode(FunctionCode.DIMMER, 120)
        assert s["brightness"] == 100

    def test_sensor_temperature_22(self):
        # 0x0B86 = 2950 → 295.0 - 273 = 22.0°C
        s = self._decode(FunctionCode.SENSOR, 0x0B, 0x86)
        assert s["value"] == pytest.approx(22.0)

    def test_sensor_temperature_0(self):
        # 0x0AAE = 2734 → 273.4 - 273 = 0.4°C (not exactly 0 but close)
        s = self._decode(FunctionCode.SENSOR, 0x0A, 0xAE)
        assert abs(s["value"] - 0.4) < 0.1

    def test_locmood_on(self):
        assert self._decode(FunctionCode.LOCMOOD, STATE_ON) == {"state": "ON"}

    def test_locmood_off(self):
        assert self._decode(FunctionCode.LOCMOOD, STATE_OFF) == {"state": "OFF"}

    def test_genmood_on(self):
        assert self._decode(FunctionCode.GENMOOD, STATE_ON) == {"state": "ON"}

    def test_genmood_off(self):
        assert self._decode(FunctionCode.GENMOOD, STATE_OFF) == {"state": "OFF"}

    def test_timedmood_on(self):
        assert self._decode(FunctionCode.TIMEDMOOD, STATE_ON) == {"state": "ON"}

    def test_timedmood_off(self):
        assert self._decode(FunctionCode.TIMEDMOOD, STATE_OFF) == {"state": "OFF"}

    def test_timedfnc_on(self):
        assert self._decode(FunctionCode.TIMEDFNC, STATE_ON) == {"state": "ON"}

    def test_timedfnc_off(self):
        assert self._decode(FunctionCode.TIMEDFNC, STATE_OFF) == {"state": "OFF"}

    def test_flag_on(self):
        assert self._decode(FunctionCode.FLAG, STATE_ON) == {"state": "ON"}

    def test_flag_off(self):
        assert self._decode(FunctionCode.FLAG, STATE_OFF) == {"state": "OFF"}

    def test_cond_on(self):
        assert self._decode(FunctionCode.COND, STATE_ON) == {"state": "ON"}

    def test_cond_off(self):
        assert self._decode(FunctionCode.COND, STATE_OFF) == {"state": "OFF"}

    def test_input_closed(self):
        # Value 2 = CLOSED per protocol docs
        assert self._decode(FunctionCode.INPUT, 2) == {"state": "CLOSED"}

    def test_input_open(self):
        # Value 3 = OPEN
        assert self._decode(FunctionCode.INPUT, 3) == {"state": "OPEN"}

    def test_input_short_press(self):
        assert self._decode(FunctionCode.INPUT, 1) == {"state": "SHORT_PRESS"}

    def test_motor_up_power_on(self):
        # direction=1(UP), power=255(ON), skip protection, req_pos, cur_pos=80
        s = self._decode(FunctionCode.MOTOR, 1, STATE_ON, 0, 0, 80)
        assert s["last_direction"] == "UP"
        assert s["state"] == "ON"
        assert s["current_position"] == 80

    def test_motor_stop_power_off(self):
        s = self._decode(FunctionCode.MOTOR, MOTOR_STOP, STATE_OFF, 0, 0, 0)
        assert s["last_direction"] == "STOP"
        assert s["state"] == "OFF"

    def test_motor_no_position_bytes(self):
        """When central sends only direction+power, position key is absent."""
        s = self._decode(FunctionCode.MOTOR, 1, STATE_ON)
        assert "current_position" not in s

    def test_unknown_function_returns_none(self):
        assert TeletaskClient._decode_state(99, bytes([0xFF])) is None

    def test_empty_state_bytes_returns_none(self):
        assert TeletaskClient._decode_state(FunctionCode.RELAY, b"") is None


# ---------------------------------------------------------------------------
# 5. Protocol constants
# ---------------------------------------------------------------------------

class TestConstants:
    def test_motor_stop_is_3(self):
        assert MOTOR_STOP == 3

    def test_motor_goto_position_is_11(self):
        assert MOTOR_GO_TO_POSITION == 11

    def test_state_on_is_255(self):
        assert STATE_ON == 255

    def test_state_off_is_0(self):
        assert STATE_OFF == 0

    def test_function_codes(self):
        assert FunctionCode.RELAY     == 1
        assert FunctionCode.DIMMER    == 2
        assert FunctionCode.MOTOR     == 6
        assert FunctionCode.LOCMOOD   == 8
        assert FunctionCode.TIMEDMOOD == 9
        assert FunctionCode.GENMOOD   == 10
        assert FunctionCode.FLAG      == 15
        assert FunctionCode.SENSOR    == 20
        assert FunctionCode.COND      == 60
        # TDS LIBRARY V3.7: FNC_TPKEY = 52 (push buttons); DoIP: TIMEDFUNCTION = 5
        assert FunctionCode.INPUT     == 52
        assert FunctionCode.TIMEDFNC  == 5

    def test_doip_function_codes(self):
        assert FunctionCode.PROCES         == 3
        assert FunctionCode.DIMMERGRP      == 13
        assert FunctionCode.DIGITALINPUT   == 28
        assert FunctionCode.AUDIO          == 31
        assert FunctionCode.MOTORGRP       == 40
        assert FunctionCode.RGBGRP         == 41
        assert FunctionCode.TWGRP          == 42
        assert FunctionCode.SERVICE        == 53
        assert FunctionCode.DISPLAYMESSAGE == 54
        assert FunctionCode.ALARM          == 59
        assert FunctionCode.ACCESS         == 202
        assert FunctionCode.RGB            == 217
        assert FunctionCode.TW             == 220

    def test_every_config_type_has_a_function(self):
        import configfile
        assert set(TYPE_FUNCTIONS) == set(configfile.KNOWN_COMPONENT_TYPES)


# ---------------------------------------------------------------------------
# 6. Buffer parsing — multiple frames and edge cases
# ---------------------------------------------------------------------------

class TestBufferParsing:
    def test_ack_byte_not_parsed_as_frame(self):
        """CMD_ACK (0x0A) must be handled in the receive loop, not _parse_frame."""
        buf = bytearray([CMD_ACK])
        c = _client()
        event, consumed = c._parse_frame(buf)
        # ACK byte is not STX, so it should be skipped
        assert event is None

    def test_two_consecutive_frames(self):
        """Parser processes first frame, leaves second in buffer."""
        f1 = _make_event_frame(FunctionCode.RELAY, 1, STATE_ON)
        f2 = _make_event_frame(FunctionCode.RELAY, 2, STATE_OFF)
        buf = bytearray(f1 + f2)
        c = _client()

        event1, consumed1 = c._parse_frame(buf)
        assert event1 is not None
        assert consumed1 == len(f1)

        event2, consumed2 = c._parse_frame(buf[consumed1:])
        assert event2 is not None
        assert event2.number == 2

    def test_partial_frame_waits(self):
        frame = _make_event_frame(FunctionCode.RELAY, 5, STATE_ON)
        c = _client()
        for cut in range(1, len(frame)):
            event, consumed = c._parse_frame(bytearray(frame[:cut]))
            assert consumed == 0, f"Should wait at cut={cut}"

    def test_full_frame_after_ack(self):
        """ACK followed by a real frame: the receive loop skips ACK first."""
        frame = _make_event_frame(FunctionCode.RELAY, 5, STATE_ON)
        # Simulate receive loop: ACK is stripped before _parse_frame is called.
        buf = bytearray(frame)
        c = _client()
        event, consumed = c._parse_frame(buf)
        assert event is not None
        assert consumed == len(frame)


# ---------------------------------------------------------------------------
# 7. Component-specific tests — real components from config.json
# ---------------------------------------------------------------------------

class TestEettafelRelay5:
    """RELAY 5 — Eettafel (kitchen table light)."""

    FUNCTION = FunctionCode.RELAY
    NUMBER = 5

    def test_event_on(self):
        frame = _make_event_frame(self.FUNCTION, self.NUMBER, STATE_ON)
        c = _client()
        event, consumed = c._parse_frame(bytearray(frame))
        assert consumed == len(frame)
        assert event is not None
        assert event.function == self.FUNCTION
        assert event.number == self.NUMBER
        assert event.state == {"state": "ON"}

    def test_event_off(self):
        frame = _make_event_frame(self.FUNCTION, self.NUMBER, STATE_OFF)
        c = _client()
        event, _ = c._parse_frame(bytearray(frame))
        assert event is not None
        assert event.state == {"state": "OFF"}

    def test_picos_push_on(self):
        frame = _make_push_frame(self.FUNCTION, self.NUMBER, STATE_ON)
        c = _client()
        event, consumed = c._parse_frame(bytearray(frame))
        assert consumed == len(frame)
        assert event is not None
        assert event.function == self.FUNCTION
        assert event.number == self.NUMBER
        assert event.state == {"state": "ON"}

    def test_picos_push_off(self):
        frame = _make_push_frame(self.FUNCTION, self.NUMBER, STATE_OFF)
        c = _client()
        event, _ = c._parse_frame(bytearray(frame))
        assert event is not None
        assert event.state == {"state": "OFF"}

    def test_set_on_bytes(self):
        frame = _client()._build_set(self.FUNCTION, self.NUMBER, STATE_ON)
        assert frame[2] == CMD_SET
        assert frame[4] == self.FUNCTION
        assert frame[5] == 0x00        # NUM_HI
        assert frame[6] == 0x05        # NUM_LO = 5
        assert frame[7] == STATE_ON
        assert frame[-1] == _checksum(frame[:-1])

    def test_set_off_bytes(self):
        frame = _client()._build_set(self.FUNCTION, self.NUMBER, STATE_OFF)
        assert frame[7] == STATE_OFF
        assert frame[-1] == _checksum(frame[:-1])


class TestTemperatureSensor19:
    """SENSOR 19 — Temperature Sensor."""

    FUNCTION = FunctionCode.SENSOR
    NUMBER = 19

    # 22.0°C → (22.0 + 273.0) × 10 = 2950 = 0x0B86
    _22C = (0x0B, 0x86)
    # 20.5°C → (20.5 + 273.0) × 10 = 2935 = 0x0B77
    _20_5C = (0x0B, 0x77)

    def test_event_22c(self):
        frame = _make_event_frame(self.FUNCTION, self.NUMBER, *self._22C)
        c = _client()
        event, consumed = c._parse_frame(bytearray(frame))
        assert consumed == len(frame)
        assert event is not None
        assert event.function == self.FUNCTION
        assert event.number == self.NUMBER
        assert event.state["value"] == pytest.approx(22.0)

    def test_event_20_5c(self):
        frame = _make_event_frame(self.FUNCTION, self.NUMBER, *self._20_5C)
        c = _client()
        event, _ = c._parse_frame(bytearray(frame))
        assert event is not None
        assert event.state["value"] == pytest.approx(20.5)

    def test_picos_push_22c(self):
        frame = _make_push_frame(self.FUNCTION, self.NUMBER, *self._22C)
        c = _client()
        event, consumed = c._parse_frame(bytearray(frame))
        assert consumed == len(frame)
        assert event is not None
        assert event.state["value"] == pytest.approx(22.0)

    def test_decode_has_both_keys(self):
        """_decode_state returns both 'state' and 'value' for sensors."""
        s = TeletaskClient._decode_state(self.FUNCTION, bytes(self._22C))
        assert s["value"] == pytest.approx(22.0)
        assert s["state"] == pytest.approx(22.0)

    def test_get_frame_bytes(self):
        frame = _client()._build_get(self.FUNCTION, self.NUMBER)
        assert frame[2] == CMD_GET
        assert frame[4] == self.FUNCTION
        assert frame[5] == 0x00        # NUM_HI
        assert frame[6] == 0x13        # NUM_LO = 19
        assert frame[-1] == _checksum(frame[:-1])


class TestGaanSlapenGenmood2:
    """GENMOOD 2 — Gaan Slapen (bedtime mood)."""

    FUNCTION = FunctionCode.GENMOOD
    NUMBER = 2

    def test_event_on(self):
        frame = _make_event_frame(self.FUNCTION, self.NUMBER, STATE_ON)
        c = _client()
        event, consumed = c._parse_frame(bytearray(frame))
        assert consumed == len(frame)
        assert event is not None
        assert event.function == self.FUNCTION
        assert event.number == self.NUMBER
        assert event.state == {"state": "ON"}

    def test_event_off(self):
        frame = _make_event_frame(self.FUNCTION, self.NUMBER, STATE_OFF)
        c = _client()
        event, _ = c._parse_frame(bytearray(frame))
        assert event is not None
        assert event.state == {"state": "OFF"}

    def test_picos_push_on(self):
        frame = _make_push_frame(self.FUNCTION, self.NUMBER, STATE_ON)
        c = _client()
        event, consumed = c._parse_frame(bytearray(frame))
        assert consumed == len(frame)
        assert event is not None
        assert event.state == {"state": "ON"}

    def test_set_on_bytes(self):
        frame = _client()._build_set(self.FUNCTION, self.NUMBER, STATE_ON)
        assert frame[2] == CMD_SET
        assert frame[4] == self.FUNCTION
        assert frame[6] == self.NUMBER  # NUM_LO = 2
        assert frame[7] == STATE_ON
        assert frame[-1] == _checksum(frame[:-1])


class TestFlagAstro5:
    """FLAG 5 — Flag Astro."""

    FUNCTION = FunctionCode.FLAG
    NUMBER = 5

    def test_event_on(self):
        frame = _make_event_frame(self.FUNCTION, self.NUMBER, STATE_ON)
        c = _client()
        event, consumed = c._parse_frame(bytearray(frame))
        assert consumed == len(frame)
        assert event is not None
        assert event.function == self.FUNCTION
        assert event.number == self.NUMBER
        assert event.state == {"state": "ON"}

    def test_event_off(self):
        frame = _make_event_frame(self.FUNCTION, self.NUMBER, STATE_OFF)
        c = _client()
        event, _ = c._parse_frame(bytearray(frame))
        assert event is not None
        assert event.state == {"state": "OFF"}

    def test_picos_push_on(self):
        frame = _make_push_frame(self.FUNCTION, self.NUMBER, STATE_ON)
        c = _client()
        event, consumed = c._parse_frame(bytearray(frame))
        assert consumed == len(frame)
        assert event is not None
        assert event.state == {"state": "ON"}

    def test_picos_push_off(self):
        frame = _make_push_frame(self.FUNCTION, self.NUMBER, STATE_OFF)
        c = _client()
        event, _ = c._parse_frame(bytearray(frame))
        assert event is not None
        assert event.state == {"state": "OFF"}

    def test_set_on_bytes(self):
        frame = _client()._build_set(self.FUNCTION, self.NUMBER, STATE_ON)
        assert frame[2] == CMD_SET
        assert frame[4] == self.FUNCTION
        assert frame[6] == self.NUMBER  # NUM_LO = 5
        assert frame[7] == STATE_ON
        assert frame[-1] == _checksum(frame[:-1])

    def test_log_subscribe_frame(self):
        """LOG for FLAG covers all flags — no component number in the frame."""
        frame = _client()._build_log(self.FUNCTION)
        assert frame[2] == CMD_LOG
        assert frame[3] == self.FUNCTION
        assert frame[4] == 0xFF         # subscribe-all marker
        assert frame[-1] == _checksum(frame[:-1])


class TestWatchTvLocmood4:
    """LOCMOOD 4 — Watch Tv (local mood from config.json)."""

    FUNCTION = FunctionCode.LOCMOOD
    NUMBER = 4

    def test_event_on(self):
        frame = _make_event_frame(self.FUNCTION, self.NUMBER, STATE_ON)
        c = _client()
        event, consumed = c._parse_frame(bytearray(frame))
        assert consumed == len(frame)
        assert event is not None
        assert event.function == self.FUNCTION
        assert event.number == self.NUMBER
        assert event.state == {"state": "ON"}

    def test_event_off(self):
        frame = _make_event_frame(self.FUNCTION, self.NUMBER, STATE_OFF)
        c = _client()
        event, _ = c._parse_frame(bytearray(frame))
        assert event is not None
        assert event.state == {"state": "OFF"}

    def test_picos_push_on(self):
        frame = _make_push_frame(self.FUNCTION, self.NUMBER, STATE_ON)
        c = _client()
        event, consumed = c._parse_frame(bytearray(frame))
        assert consumed == len(frame)
        assert event is not None
        assert event.state == {"state": "ON"}

    def test_picos_push_off(self):
        frame = _make_push_frame(self.FUNCTION, self.NUMBER, STATE_OFF)
        c = _client()
        event, _ = c._parse_frame(bytearray(frame))
        assert event is not None
        assert event.state == {"state": "OFF"}

    def test_set_on_bytes(self):
        frame = _client()._build_set(self.FUNCTION, self.NUMBER, STATE_ON)
        assert frame[2] == CMD_SET
        assert frame[4] == self.FUNCTION
        assert frame[6] == self.NUMBER  # NUM_LO = 4
        assert frame[7] == STATE_ON
        assert frame[-1] == _checksum(frame[:-1])

    def test_log_subscribe_frame(self):
        frame = _client()._build_log(self.FUNCTION)
        assert frame[2] == CMD_LOG
        assert frame[3] == self.FUNCTION
        assert frame[4] == 0xFF
        assert frame[-1] == _checksum(frame[:-1])


# ---------------------------------------------------------------------------
# Sensor types (TDS LIBRARY V3.7 §6.8)
# ---------------------------------------------------------------------------

class TestSensorTypes:
    def test_temperature(self):
        assert decode_sensor("TEMPERATURE", bytes([0x0B, 0x86]))["value"] == 22.0

    def test_humidity_is_percent(self):
        assert decode_sensor("HUMIDITY", bytes([0x00, 53]))["value"] == 53

    def test_light_is_logarithmic(self):
        # lux = 10^(value/40) - 1
        assert decode_sensor("LIGHT", bytes([0x00, 80]))["value"] == 99
        assert decode_sensor("LIGHT", bytes([0x00, 0]))["value"] == 0

    def test_sensor_error_is_none(self):
        assert decode_sensor("TEMPERATURE", bytes([0x3F, 0x00]))["value"] is None
        assert decode_sensor("HUMIDITY", bytes([0xFF, 0xFF]))["value"] is None
        assert decode_sensor("PULSECOUNTER", bytes([0x7F, 0xF0]))["value"] is None  # 32752
        assert decode_sensor("PULSECOUNTER", bytes([0x7F, 0xFF]))["value"] is None  # 32767

    def test_large_non_temperature_values_are_valid(self):
        # 20000 W is above the temperature limit (16128) but a valid reading
        assert decode_sensor("PULSECOUNTER", (20000).to_bytes(2, "big"))["value"] == 20000
        assert decode_sensor("PULSECOUNTER", (32500).to_bytes(2, "big"))["value"] == 32500
        assert decode_sensor("GAS", (16500).to_bytes(2, "big"))["value"] == 16500

    def test_gas_4_20ma(self):
        cfg = {"gas_type": "4-20ma", "gas_min": 0, "gas_max": 1000}
        assert decode_sensor("GAS", bytes([0x00, 180]), cfg)["value"] == 0
        assert decode_sensor("GAS", bytes([0x03, 0x84]), cfg)["value"] == 1000  # 900

    def test_gas_without_range_is_raw(self):
        assert decode_sensor("GAS", bytes([0x01, 0x00]))["value"] == 256

    def test_pulse_counter_total(self):
        data = bytes([0x06, 0x3A] + [0] * 14 + [0, 0, 0x27, 0x10])
        state = decode_sensor("PULSECOUNTER", data, {"pulses_per_unit": 1000})
        assert state["value"] == 0x063A
        assert state["total"] == 10.0


class TestClimate:
    # value 22.0, target 24.0, day 25.0, night 20.0, standby 3.0, preset day,
    # mode heat, fan medium, power on, frost 0, output heating, direction 0,
    # night when cooling 27.0
    DATA = bytes([0x0B, 0x86, 0x0B, 0x9A, 0x0B, 0xA4, 0x0B, 0x72, 30, 26, 95, 98, 255, 0, 8, 0, 0x0B, 0xB8])

    def test_decode(self):
        s = decode_climate(self.DATA)
        assert s["current_temperature"] == 22.0
        assert s["target_temperature"] == 24.0
        assert s["day_preset"] == 25.0
        assert s["night_preset"] == 20.0
        assert s["standby_offset"] == 3.0
        assert s["preset"] == "day"
        assert s["mode"] == "heat"
        assert s["fan_speed"] == "medium"
        assert s["power"] == "ON"
        assert s["output"] == 8
        assert s["night_cool_preset"] == 27.0

    def test_temperaturecontrol_sensor_includes_climate(self):
        s = decode_sensor("TEMPERATURECONTROL", self.DATA)
        assert s["value"] == 22.0
        assert s["preset"] == "day"

    def test_short_report_has_no_mode(self):
        s = decode_climate(bytes([0x0B, 0x86, 0x0B, 0x9A]))
        assert s["target_temperature"] == 24.0
        assert "mode" not in s

    def test_manual_target_frame(self):
        # TEMPMANUAL_TARGET (87) + short, high byte first: 21.5 °C → 2945
        frame = _client()._build_set(FunctionCode.SENSOR, 1, 87, 0x0B, 0x81)
        assert list(frame[7:10]) == [87, 0x0B, 0x81]


# ---------------------------------------------------------------------------
# Other function states
# ---------------------------------------------------------------------------

class TestNewFunctionStates:
    def _decode(self, fn, *data):
        return TeletaskClient._decode_state(fn, bytes(data))

    def test_motor_full_report(self):
        s = self._decode(FunctionCode.MOTOR, 2, STATE_ON, 0x12, 99, 40, 0x00, 0x96)
        assert s["sun_protection"] == "on_controlling"
        assert s["wind_protection"] == "on_not_controlling"
        assert s["requested_position"] == 99
        assert s["current_position"] == 40
        assert s["seconds_to_finish"] == 1.5

    def test_onoff_functions(self):
        for fn in (FunctionCode.PROCES, FunctionCode.SERVICE, FunctionCode.DIGITALINPUT):
            assert self._decode(fn, STATE_ON) == {"state": "ON"}
            assert self._decode(fn, STATE_OFF) == {"state": "OFF"}

    def test_dimmer_group(self):
        assert self._decode(FunctionCode.DIMMERGRP, 60)["brightness"] == 60

    def test_audio(self):
        data = [39, 40, 3, 5, *b"Radio", 3, *b"abc", 0]
        s = self._decode(FunctionCode.AUDIO, *data)
        assert s == {"state": "ON", "source": 2, "volume": 40,
                     "source_name": "Radio", "track_line1": "abc", "track_line2": ""}

    def test_audio_off(self):
        assert self._decode(FunctionCode.AUDIO, 37)["state"] == "OFF"

    def test_rgb(self):
        assert self._decode(FunctionCode.RGB, 255, 0, 5) == {"state": "ON", "rgb": [255, 0, 5]}

    def test_tunable_white(self):
        s = self._decode(FunctionCode.TW, 0x0A, 0x8C, 0x19, 0x64, 0x0F, 0xA0, 50)
        assert (s["min_kelvin"], s["max_kelvin"], s["kelvin"], s["brightness"]) == (2700, 6500, 4000, 50)

    def test_alarm_with_text(self):
        s = self._decode(FunctionCode.ALARM, 255, 1, 3, 2, 4, *b"Fire", 3, *b"Out")
        assert s == {"state": "ON", "beeps": 3, "line1": "Fire", "line2": "Out"}

    def test_access_report(self):
        body = bytes([TELETASK_STX, 0, 0x14, 0xFF, 0, 0, 1, 2, 0, 0, 0x65, 0x5F, 0, 0,
                      3, *b"Ann", 5, *b"Front"])
        body = bytes([body[0], len(body)]) + body[2:]
        frame = body + bytes([_checksum(body)])
        evt, consumed = _client()._parse_frame(bytearray(frame))
        assert consumed == len(frame)
        assert evt.function == FunctionCode.ACCESS and evt.number == 1
        assert evt.state["state"] == "ALLOWED"
        assert evt.state["card_id"] == 258
        assert (evt.state["user"], evt.state["reader"]) == ("Ann", "Front")

    def test_event_carries_raw_state_bytes(self):
        frame = _make_event_frame(FunctionCode.SENSOR, 19, 0x00, 53)
        evt, _ = _client()._parse_frame(bytearray(frame))
        assert evt.raw == bytes([0x00, 53])


# ---------------------------------------------------------------------------
# Display messages (TDS LIBRARY V3.7 §6.6)
# ---------------------------------------------------------------------------

class TestDisplayMessage:
    def test_frame_layout_ascii(self):
        frame = _client()._build_display_message(
            [1, 1], [13, 5], "DOORBELL", "PLEASE OPEN!", is_message=True, ascii_mode=True, beeps=2,
        )
        assert frame[2] == 0x04
        assert frame[3] == 1                       # central unit
        assert list(frame[4:8]) == [1, 1, 13, 5]   # buses, then addresses
        assert frame[8] == 1                       # message (not alarm)
        assert frame[9] == 1                       # ascii
        assert frame[10:26] == b"DOORBELL        "
        assert frame[26:42] == b"PLEASE OPEN!    "
        assert frame[42] == 2                      # beeps
        assert frame[1] == len(frame) - 1          # length excludes checksum
        assert frame[-1] == _checksum(frame[:-1])

    def test_unicode_is_utf16_8_characters(self):
        frame = _client()._build_display_message(
            [0], [0], "Café ÉÈ", "", is_message=False, ascii_mode=False, beeps=1,
        )
        line1 = frame[8:24]
        assert line1 == "Café ÉÈ ".encode("utf-16-be")
        assert frame[6] == 0  # alarm

    def test_lines_are_cut_and_beeps_clamped(self):
        frame = _client()._build_display_message(
            [0], [0], "x" * 30, "", is_message=True, ascii_mode=True, beeps=300,
        )
        assert frame[8:24] == b"x" * 16
        assert frame[-2] == 255

    def test_mismatched_targets_rejected(self):
        with pytest.raises(ValueError):
            _client()._build_display_message([1], [1, 2], "a", "b", is_message=True, ascii_mode=True, beeps=1)

    @pytest.mark.parametrize("text,length,expected", [
        ("Someone is at the front door", 16, ("Someone is at", "the front door")),
        ("Garage-door-opener open", 16, ("Garage-door-", "opener open")),
        ("Bad/Keuken", 8, ("Bad/", "Keuken")),
        ("Short", 16, ("Short", "")),
        ("Temperature21.5degrees", 8, ("Temperat", "ure21.5degrees")),
    ])
    def test_wrap(self, text, length, expected):
        assert wrap_display_text(text, length) == expected

    def test_targets(self):
        assert display_targets({}) == ([0], [0])
        assert display_targets({"bus_numbers": "1,1", "address_numbers": "13, 5"}) == ([1, 1], [13, 5])
        assert display_targets({"bus_numbers": [2], "address_numbers": [7]}) == ([2], [7])
        with pytest.raises(ValueError):
            display_targets({"bus_numbers": "1,1", "address_numbers": "13"})


# ---------------------------------------------------------------------------
# 3b. "No such component": the central sends our GET back without a state
# ---------------------------------------------------------------------------

class TestParseNotFound:
    """Seen on a PICOS for DIGITALINPUT 15 and an unknown FLAG 4."""

    def _parse(self, hex_frame: str, *requested: tuple[int, int]) -> TeletaskEvent | None:
        frame = bytes.fromhex(hex_frame)
        client = _client()
        client._requested.update(requested)
        event, consumed = client._parse_frame(bytearray(frame))
        assert consumed == len(frame)
        return event

    def test_unknown_digitalinput_is_not_a_relay(self):
        evt = self._parse("02 07 06 01 1c 00 0f 3b", (FunctionCode.DIGITALINPUT, 15))
        assert evt is not None
        assert evt.not_found
        assert (evt.function, evt.number) == (FunctionCode.DIGITALINPUT, 15)
        assert evt.state == {}

    def test_unknown_flag(self):
        evt = self._parse("02 07 06 01 0f 00 04 23", (FunctionCode.FLAG, 4))
        assert evt.not_found
        assert (evt.function, evt.number) == (FunctionCode.FLAG, 4)

    def test_relay_push_of_same_length_still_parses(self):
        """A no-CID relay push is also 8 bytes; its NUM_HI byte is 0."""
        evt = self._parse(_make_push_frame(FunctionCode.RELAY, 5, STATE_ON).hex())
        assert not evt.not_found
        assert (evt.function, evt.number, evt.state) == (FunctionCode.RELAY, 5, {"state": "ON"})

    def test_push_that_looks_like_a_reply_but_was_not_asked(self):
        """Relay 300 ON has the reply's shape (CID 1, then 0x01); nothing asked for it."""
        evt = self._parse(_make_push_frame(FunctionCode.RELAY, 300, STATE_ON).hex(),
                          (FunctionCode.FLAG, 4))
        assert not evt.not_found
        assert evt.number == 300

    @pytest.mark.asyncio
    async def test_groupget_remembers_the_request(self):
        client = _client()
        client._connected = False  # _send only logs when not connected
        await client.groupget(FunctionCode.DIGITALINPUT, 15)
        assert (FunctionCode.DIGITALINPUT, 15) in client._requested
