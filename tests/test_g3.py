"""Unit tests for the G3 (PALAS/DOMUS, PROSOFT 5) additions - no central required.

The expected values come from the examples in "TDS15132 DoIP API" (2026):
sensor reports are one big-endian IEEE-754 float, temperatures are Kelvin.

Run with:
    pytest tests/test_g3.py -v
"""
from __future__ import annotations

import asyncio
import struct
import sys
from pathlib import Path

import pytest

# Import client.py directly - avoids homeassistant imports from __init__.py.
sys.path.insert(0, str(Path(__file__).parent.parent / "custom_components" / "teletask"))

from client import (  # noqa: E402
    CMD_SUBSCRIBE,
    CMD_SUBSCRIBE_GROUP,
    G3_UNSUPPORTED_FUNCTIONS,
    SUBSCRIBE_GROUP_MAX,
    STATE_ON,
    TELETASK_STX,
    FunctionCode,
    TeletaskClient,
    decode_float,
    decode_sensor,
)


def _client() -> TeletaskClient:
    client = TeletaskClient("localhost", 55957, lambda _: None)
    client._central_id = 1
    return client


# ---------------------------------------------------------------------------
# Floats and sensors (examples from the DoIP API)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw, expected",
    [
        (bytes([0x45, 0x26, 0x40, 0x00]), 2660.0),
        (bytes([0x42, 0x54, 0x00, 0x00]), 53.0),
        (bytes([0x45, 0xA2, 0xA0, 0x00]), 5204.0),
        (bytes([0x40, 0x20, 0x00, 0x00]), 2.5),
        (bytes([0x43, 0x95, 0xC0, 0x00]), 299.5),
    ],
)
def test_decode_float_matches_api_examples(raw, expected):
    assert decode_float(raw) == expected


def test_decode_float_ignores_trailing_bytes():
    # Reports carry more bytes after the value; they "can be ignored".
    assert decode_float(bytes([0x45, 0x26, 0x40, 0x00, 0x00, 0x00, 0x0E])) == 2660.0


def test_decode_float_is_not_an_integer():
    assert decode_float(bytes([0x45, 0x26, 0x40, 0x00])) != 1160134656


@pytest.mark.parametrize("raw", [b"", b"\x45", b"\x45\x26\x40"])
def test_decode_float_needs_four_bytes(raw):
    assert decode_float(raw) is None


@pytest.mark.parametrize(
    "raw",
    [struct.pack(">f", float("nan")), struct.pack(">f", float("inf"))],
)
def test_decode_float_rejects_nan_and_infinity(raw):
    assert decode_float(raw) is None


def test_g3_temperature_subtracts_273():
    result = decode_sensor("TEMPERATURE", bytes([0x43, 0x95, 0xC0, 0x00]), g3=True)
    assert result == {"state": 26.5, "value": 26.5}


def test_g3_light_humidity_power_pass_value_through():
    assert decode_sensor("LIGHT", bytes([0x45, 0x26, 0x40, 0x00]), g3=True)["state"] == 2660.0
    assert decode_sensor("HUMIDITY", bytes([0x42, 0x54, 0x00, 0x00]), g3=True)["state"] == 53.0
    assert decode_sensor("GAS", bytes([0x40, 0xB2, 0x03, 0x21]), g3=True)["state"] == 5.56


def test_g3_small_light_value():
    assert decode_sensor("LIGHT", bytes([0x40, 0xB6, 0x66, 0x66]), g3=True)["state"] == 5.7


def test_g3_bad_value_gives_no_state_instead_of_a_wrong_one():
    nan = struct.pack(">f", float("nan"))
    assert decode_sensor("TEMPERATURE", nan, g3=True) == {"state": None, "value": None}
    assert decode_sensor("TEMPERATURE", b"\x43\x95", g3=True) == {"state": None, "value": None}


def test_g3_climate_zones_are_not_decoded():
    # The API does not say whether the 273 offset applies to climate floats.
    assert decode_sensor("TEMPERATURECONTROL", bytes(20), g3=True) is None


def test_g2_decoding_is_unchanged_by_default():
    # 2-byte layout: humidity 53 -> 0x0035
    assert decode_sensor("HUMIDITY", bytes([0x00, 0x35])) == {"state": 53, "value": 53}


def test_g3_pulse_counter_is_whole_number():
    assert decode_sensor("PULSECOUNTER", struct.pack(">f", 1234.0), g3=True)["state"] == 1234


# ---------------------------------------------------------------------------
# A full report frame, as the central sends it
# ---------------------------------------------------------------------------

def _sensor_report(number: int, value_bytes: bytes) -> bytes:
    # [STX, LEN, 0x10, CID, FN, NUM_HI, NUM_LO, ERROR, STATE..., CS]
    body = bytes([TELETASK_STX, 0, 0x10, 1, int(FunctionCode.SENSOR),
                  (number >> 8) & 0xFF, number & 0xFF, 0]) + value_bytes + bytes(4)
    body = bytes([body[0], len(body)]) + body[2:]
    return body + bytes([sum(body) & 0xFF])


def test_sensor_report_frame_decodes_as_g3_temperature():
    client = _client()
    frame = _sensor_report(1, bytes([0x43, 0x95, 0xC0, 0x00]))
    event, used = client._parse_frame(bytearray(frame))
    assert used == len(frame)
    assert event is not None
    assert event.function == FunctionCode.SENSOR and event.number == 1
    assert decode_sensor("TEMPERATURE", event.raw, g3=True)["state"] == 26.5


# ---------------------------------------------------------------------------
# Subscriptions (0x22 / 0x23)
# ---------------------------------------------------------------------------

def _capture(client: TeletaskClient) -> list[bytes]:
    sent: list[bytes] = []

    async def fake_send(data: bytes) -> None:
        sent.append(data)

    client._send = fake_send  # type: ignore[method-assign]
    return sent


def _check_frame(frame: bytes) -> None:
    assert frame[0] == TELETASK_STX
    assert frame[1] == len(frame) - 1          # LENGTH counts STX + LENGTH + payload, not the checksum
    assert frame[-1] == sum(frame[:-1]) & 0xFF


def test_single_device_uses_command_0x22():
    client = _client()
    sent = _capture(client)
    asyncio.run(client.subscribe_devices(int(FunctionCode.RELAY), [7]))
    assert len(sent) == 1
    frame = sent[0]
    _check_frame(frame)
    assert frame[2] == CMD_SUBSCRIBE
    assert frame[3:8] == bytes([1, int(FunctionCode.RELAY), 0, 7, STATE_ON])


def test_several_devices_use_command_0x23():
    client = _client()
    sent = _capture(client)
    asyncio.run(client.subscribe_devices(int(FunctionCode.RELAY), [1, 7, 300]))
    assert len(sent) == 1
    frame = sent[0]
    _check_frame(frame)
    assert frame[2] == CMD_SUBSCRIBE_GROUP
    assert frame[3:-1] == bytes([1, int(FunctionCode.RELAY), 0, 1, 0, 7, 1, 44, STATE_ON])


def test_large_groups_are_split_to_fit_the_length_byte():
    client = _client()
    sent = _capture(client)
    numbers = list(range(1, 2 * SUBSCRIBE_GROUP_MAX + 2))      # 201 devices
    asyncio.run(client.subscribe_devices(int(FunctionCode.RELAY), numbers))
    assert len(sent) == 3
    for frame in sent:
        _check_frame(frame)
        assert len(frame) <= 255
    # The last chunk holds a single device, sent as 0x22.
    assert sent[-1][2] == CMD_SUBSCRIBE


def test_unsupported_functions_on_g3():
    assert G3_UNSUPPORTED_FUNCTIONS == {FunctionCode.INPUT, FunctionCode.DISPLAYMESSAGE}


# ---------------------------------------------------------------------------
# Frames without checksum (G3 centrals)
# ---------------------------------------------------------------------------

def _client_no_checksum() -> TeletaskClient:
    client = TeletaskClient("localhost", 55957, lambda _: None, send_checksum=False)
    client._central_id = 1
    return client


def test_g3_keep_alive_is_exactly_the_documented_three_bytes():
    assert _client_no_checksum()._build_keep_alive() == bytes([0x02, 0x03, 0x0B])


def test_g3_state_request_has_no_trailing_checksum():
    frame = _client_no_checksum()._frame(bytes([0x06, 0x01, 0x02, 0x00, 0x52]))
    assert frame == bytes([0x02, 0x07, 0x06, 0x01, 0x02, 0x00, 0x52])
    assert frame[1] == len(frame)


def test_default_client_still_appends_checksum():
    frame = _client()._build_keep_alive()
    assert frame == bytes([0x02, 0x03, 0x0B, 0x10])


def test_unknown_reply_from_palas_is_consumed_without_event():
    # Observed on a real Palas (serial 721002404): reply 0x0E to any request.
    client = _client()
    buf = bytearray([0x02, 0x04, 0x0E, 0x00, 0x14])
    event, used = client._parse_frame(buf)
    assert event is None
    assert used == 5


def test_g3_frames_are_sent_one_by_one_with_a_gap():
    chunks: list[tuple[float, bytes]] = []

    async def scenario():
        loop = asyncio.get_running_loop()

        async def handle(reader, writer):
            while True:
                data = await reader.read(100)
                if not data:
                    break
                chunks.append((loop.time(), data))
                writer.write(b"\x0a")
                await writer.drain()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        client = TeletaskClient("127.0.0.1", port, lambda _: None, send_checksum=False, send_gap=0.05)
        await client.connect()
        await client.subscribe_devices(2, [82])
        await client.groupget(2, 82)
        await asyncio.sleep(0.2)
        await client.disconnect()
        server.close()

    asyncio.run(scenario())
    assert [c[1] for c in chunks] == [
        bytes([0x02, 0x03, 0x0B]),
        bytes([0x02, 0x08, 0x22, 0x01, 0x02, 0x00, 0x52, 0xFF]),
        bytes([0x02, 0x07, 0x09, 0x01, 0x02, 0x00, 0x52]),
    ]
    assert all(b[0] - a[0] >= 0.04 for a, b in zip(chunks, chunks[1:]))


# ---------------------------------------------------------------------------
# Climate Control zone (DoIP API §5.4)
# ---------------------------------------------------------------------------

from client import decode_climate_g3  # noqa: E402


def _climate_report(value, target, day, night, *, kelvin=False, preset=26, mode=95, power=255,
                    window=0, output=8, night_cool=26.0):
    off = 273.0 if kelvin else 0.0
    f = lambda v: struct.pack(">f", v + off)  # noqa: E731
    return (f(value) + f(target) + f(day) + f(night) + bytes([5, preset, mode, 89, power, window, output, 0])
            + f(night_cool))


@pytest.mark.parametrize("kelvin", [False, True])
def test_climate_g3_decodes_celsius_and_kelvin(kelvin):
    s = decode_climate_g3(_climate_report(19.7, 21.0, 21.0, 18.0, kelvin=kelvin))
    assert s["current_temperature"] == 19.7
    assert s["target_temperature"] == 21.0
    assert s["day_preset"] == 21.0 and s["night_preset"] == 18.0
    assert s["standby_offset"] == 0.5
    assert s["preset"] == "day" and s["mode"] == "heat" and s["power"] == "ON"
    assert s["window_open"] is False and s["output"] == 8
    assert s["night_cool_preset"] == 26.0


def test_climate_g3_night_and_window():
    s = decode_climate_g3(_climate_report(20.7, 20.5, 21.0, 20.5, preset=25, window=255, power=0))
    assert s["preset"] == "night" and s["window_open"] is True and s["power"] == "OFF"


def test_climate_g3_is_routed_by_function():
    from client import TeletaskClient
    s = TeletaskClient._decode_state(FunctionCode.CLIMATE, _climate_report(18.2, 19.5, 19.5, 17.0))
    assert s["target_temperature"] == 19.5


def test_climate_g3_too_short():
    assert decode_climate_g3(b"\x00" * 8) is None


# ---------------------------------------------------------------------------
# Flags are addressed with central unit 0 (DoIP API 4.2)
# ---------------------------------------------------------------------------

def _sent_frames(client: TeletaskClient, function: int) -> list[bytes]:
    """SET, GET, GROUPGET, 0x22 and 0x23 for a function, as sent."""
    sent = [client._build_set(function, 22, STATE_ON), client._build_get(function, 22),
            client._build_groupget(function, [22])]

    async def record(frame, **_):
        sent.append(frame)

    client._send = record

    async def scenario():
        await client.subscribe_devices(function, [22])
        await client.subscribe_devices(function, [1, 22])

    asyncio.run(scenario())
    return sent


def _expected_frames(central: int, function: int) -> list[bytes]:
    return [
        bytes([0x02, 0x08, 0x07, central, function, 0, 22, 0xFF]),
        bytes([0x02, 0x07, 0x06, central, function, 0, 22]),
        bytes([0x02, 0x07, 0x09, central, function, 0, 22]),
        bytes([0x02, 0x08, 0x22, central, function, 0, 22, 0xFF]),
        bytes([0x02, 0x0A, 0x23, central, function, 0, 1, 0, 22, 0xFF]),
    ]


@pytest.mark.parametrize("function, central", [
    (FunctionCode.FLAG, 0), (FunctionCode.RELAY, 1), (FunctionCode.LOCMOOD, 1),
])
def test_g3_only_flags_use_central_zero(function, central):
    client = TeletaskClient("localhost", 55957, lambda _: None, send_checksum=False, flag_central_id=0)
    assert _sent_frames(client, function) == _expected_frames(central, function)


def test_g2_flags_keep_their_central_number():
    assert _sent_frames(_client_no_checksum(), FunctionCode.FLAG) == _expected_frames(1, FunctionCode.FLAG)


@pytest.mark.parametrize("central", [0, 1])
def test_flag_report_is_read_whatever_central_it_names(central):
    client = _client_no_checksum()
    report = [0x02, 0x09, 0x10, central, 0x0F, 0, 22, 0, 0xFF]
    event, _ = client._parse_frame(bytearray([*report, sum(report) & 0xFF]))
    assert (event.function, event.number, event.state["state"]) == (FunctionCode.FLAG, 22, "ON")
