"""A G3 central (PALAS, no checksum on frames we send) in a real Home Assistant."""
from __future__ import annotations

import asyncio
import json
import struct
from datetime import timedelta
from unittest.mock import patch

import aiohttp
import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.helpers import device_registry as dr  # noqa: E402

from .test_setup import (  # noqa: E402, F401  (fixtures are used by name)
    CID, DOMAIN, FakeCentral, _custom_integrations, _entity_id, _entry, _frame, _no_web_page, _setup,
)

import custom_components.teletask.hub as hub_mod  # noqa: E402

REAL_FETCH = hub_mod.TeletaskHub._async_fetch_web  # before the fixture replaces it

CONFIG = {"generation": "G3", "componentsTypes": {
    "RELAY": [{"number": 1, "description": "Hall"}],
    "FLAG": [
        {"number": 22, "description": "Fire", "hatype": "switch", "device": "Living devices"},
        {"number": 1, "description": "All off", "hatype": "binary_sensor"},
    ],
    "SENSOR": [{"number": 77, "description": "Use now", "type": "POWER", "device": "P1 meter"}],
    "CLIMATE": [{"number": 17, "description": "Living"}],
}}
_f = lambda v: struct.pack(">f", v)  # noqa: E731
STATES = {
    (1, 1): (1, b"\xff"), (15, 22): (0, b"\xff"), (15, 1): (0, b"\x00"), (20, 77): (1, _f(1540.0)),
    (17, 17): (1, _f(20.5) + _f(21.0) + _f(21.0) + _f(18.0) + bytes([5, 26, 95, 89, 255, 0, 8, 0]) + _f(26.0)),
}


class FakeG3(FakeCentral):
    """Acknowledges frames; only knows a device under its right central number."""

    async def _handle(self, reader, writer) -> None:
        self.writers.append(writer)
        buf = b""
        while data := await reader.read(1024):
            buf += data
            while len(buf) >= 2 and len(buf) >= buf[1]:
                frame, buf = buf[:buf[1]], buf[buf[1]:]
                self.received.append(frame)
                writer.write(b"\x0a")
                if frame[2] in (0x06, 0x09):
                    key = (frame[4], (frame[5] << 8) | frame[6])
                    if STATES.get(key, (None,))[0] == frame[3]:
                        writer.write(report(*key, STATES[key][1]))
            await writer.drain()


def report(fn: int, num: int, state: bytes) -> bytes:
    return _frame(bytes([0x10, 1, fn, num >> 8, num & 0xFF, 0]) + state)


@pytest.fixture
async def g3(socket_enabled):
    fake = FakeG3()
    fake.port = await fake.start()
    yield fake
    await fake.stop()


def _g3_entry(port: int):
    entry = _entry(port)
    return type(entry)(domain=DOMAIN, title=CID, version=1, minor_version=2,
                       data={**entry.data, "config_json": json.dumps(CONFIG)})


async def test_g3_states_flags_and_refresh(hass: HomeAssistant, g3, caplog) -> None:
    entry = _g3_entry(g3.port)
    await _setup(hass, entry)
    fire = _entity_id(hass, "switch", f"teletask_{CID}_15_22")
    assert hass.states.get(fire).state == "on"
    assert hass.states.get(_entity_id(hass, "binary_sensor", f"teletask_{CID}_15_1")).state == "off"
    assert float(hass.states.get(_entity_id(hass, "sensor", f"teletask_{CID}_20_77")).state) == 1540.0
    climate = hass.states.get(_entity_id(hass, "climate", f"teletask_{CID}_17_17"))
    assert climate.attributes["current_temperature"] == 20.5
    assert climate.attributes["temperature"] == 21.0
    assert "deprecated _attr_temperature_unit" not in caplog.text

    g3.push(report(15, 22, b"\x00"))
    await asyncio.sleep(0.1)
    assert hass.states.get(fire).state == "off"

    assert g3.frames(0x03) == []  # never the deprecated LOG


def _subscribes(g3) -> int:
    return len(g3.frames(0x22)) + len(g3.frames(0x23))


async def _silent_hub(hass, g3, monkeypatch):
    monkeypatch.setattr(hub_mod, "PROBE_REPLY_SECONDS", 1)
    monkeypatch.setattr(hub_mod, "RECONNECT_INTERVAL", 0.1)
    entry = _g3_entry(g3.port)
    await _setup(hass, entry)
    hub = hass.data[DOMAIN][entry.entry_id]
    hub._silent_since -= timedelta(minutes=4)
    return hub


async def test_missed_change_reconnects_and_subscribes_again(hass: HomeAssistant, g3, monkeypatch, caplog) -> None:
    hub = await _silent_hub(hass, g3, monkeypatch)
    subscribes, connections = _subscribes(g3), len(g3.writers)
    monkeypatch.setitem(STATES, (15, 22), (0, b"\x00"))  # changed, but not reported
    await hub._check_silence()
    assert "FLAG 22 was not reported" in caplog.text
    await asyncio.sleep(3)
    assert hub.connected
    assert len(g3.writers) == connections + 1
    assert _subscribes(g3) == 2 * subscribes
    assert hass.states.get(_entity_id(hass, "switch", f"teletask_{CID}_15_22")).state == "off"


async def test_no_answer_reconnects(hass: HomeAssistant, g3, monkeypatch, caplog) -> None:
    hub = await _silent_hub(hass, g3, monkeypatch)
    for key in list(STATES):
        monkeypatch.delitem(STATES, key)  # keep-alives are still acknowledged
    await hub._check_silence()
    assert "no answer to a state request" in caplog.text
    await asyncio.sleep(0.5)
    assert len(g3.writers) == 2


async def test_quiet_house_keeps_its_connection_and_is_checked_less(hass: HomeAssistant, g3, monkeypatch) -> None:
    hub = await _silent_hub(hass, g3, monkeypatch)
    subscribes, requests = _subscribes(g3), len(g3.frames(0x09))
    await hub._check_silence()
    assert hub.connected and len(g3.writers) == 1
    assert _subscribes(g3) == subscribes
    assert len(g3.frames(0x09)) > requests
    assert hub._silence_limit == 2 * hub_mod.SILENCE_LIMIT
    hub._silent_since -= timedelta(minutes=4)
    requests = len(g3.frames(0x09))
    await hub._check_silence()
    assert len(g3.frames(0x09)) == requests  # not yet

    g3.push(report(1, 1, b"\x00"))  # a report by itself: back to normal
    await asyncio.sleep(0.1)
    assert hub._silence_limit == hub_mod.SILENCE_LIMIT
    await hub._check_silence()
    assert len(g3.frames(0x09)) == requests


async def test_no_check_while_reports_arrive_or_offline(hass: HomeAssistant, g3, monkeypatch) -> None:
    hub = await _silent_hub(hass, g3, monkeypatch)
    requests = len(g3.frames(0x09))
    g3.push(report(1, 1, b"\xff"))
    await asyncio.sleep(0.1)
    await hub._check_silence()
    assert len(g3.frames(0x09)) == requests
    monkeypatch.setattr(hub_mod, "RECONNECT_INTERVAL", 60)
    for writer in g3.writers:
        writer.close()
    await asyncio.sleep(0.2)
    hub._silent_since -= timedelta(hours=1)
    await hub._check_silence()
    assert not hub.connected and len(g3.frames(0x09)) == requests
    await hub.async_stop()


async def test_missing_web_page_is_no_error(hass: HomeAssistant, g3, caplog) -> None:
    asked = []

    async def not_found(self, path):
        asked.append(path)
        raise aiohttp.ClientResponseError(None, (), status=404, message="Not Found")

    with patch("custom_components.teletask.hub.TeletaskHub._async_fetch_web", REAL_FETCH), \
         patch("custom_components.teletask.hub.TeletaskHub._async_get_page", not_found):
        entry = _g3_entry(g3.port)
        await _setup(hass, entry)
    hub = hass.data[DOMAIN][entry.entry_id]
    assert len(asked) == 1 and hub.web_coordinator.update_interval is None
    assert not [r for r in caplog.records if r.levelname == "ERROR" and "teletask" in r.name]
    clock = _entity_id(hass, "sensor", f"teletask_{CID}_central_clock")
    assert hass.states.get(clock).state == "unavailable"


async def test_g3_grouped_devices_survive_a_restart(hass: HomeAssistant, g3) -> None:
    entry = _g3_entry(g3.port)
    await _setup(hass, entry)
    reg = dr.async_get(hass)
    before = {d.id for d in dr.async_entries_for_config_entry(reg, entry.entry_id)}
    names = {d.name for d in dr.async_entries_for_config_entry(reg, entry.entry_id)}
    assert {"P1 meter", "Living devices"} <= names
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert {d.id for d in dr.async_entries_for_config_entry(reg, entry.entry_id)} == before
