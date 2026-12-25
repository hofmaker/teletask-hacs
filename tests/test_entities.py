"""Unit tests for entity event-listener behavior — no live HA or central required.

Tests verify that TeletaskScene and TeletaskMomentaryButton correctly update the
HA state machine (async_write_ha_state) and fire teletask_event bus events when
the TeleTask central pushes state changes.

Run with:
    pytest tests/test_entities.py -v
"""
from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

# ---------------------------------------------------------------------------
# Bootstrap: mock all homeassistant modules before loading entity modules.
# Entity modules use relative imports, so we also need to register the
# custom_components.teletask package in sys.modules.
# ---------------------------------------------------------------------------

TELETASK_PATH = Path(__file__).parent.parent / "custom_components" / "teletask"

# HA's @callback decorator is a passthrough in tests.
def _callback(f):
    return f

# Minimal Entity base so subclassing works without the full HA stack.
class _Entity:
    _attr_should_poll = False
    _attr_state = None
    _attr_unique_id = None
    _attr_name = None
    _attr_device_info = None

    def async_on_remove(self, func):
        pass

    def async_write_ha_state(self):
        pass


class _Scene(_Entity):
    @property
    def state(self):
        return "scening"

    def _async_record_activation(self):
        pass

    async def async_added_to_hass(self):
        pass


# Build module stubs.
_mod_core = types.ModuleType("homeassistant.core")
_mod_core.callback = _callback
_mod_core.HomeAssistant = MagicMock
_mod_core.CALLBACK_TYPE = object

_mod_const = types.ModuleType("homeassistant.const")
_mod_const.STATE_UNKNOWN = "unknown"
_mod_const.STATE_UNAVAILABLE = "unavailable"
_mod_const.EntityCategory = types.SimpleNamespace(DIAGNOSTIC="diagnostic")
_mod_const.LIGHT_LUX = "lx"
_mod_const.PERCENTAGE = "%"
_mod_const.UnitOfTemperature = types.SimpleNamespace(CELSIUS="°C")
_mod_const.UnitOfTime = types.SimpleNamespace(SECONDS="s")
_mod_const.UnitOfPower = types.SimpleNamespace(WATT="W")
_mod_const.UnitOfEnergy = types.SimpleNamespace(KILO_WATT_HOUR="kWh")
_mod_const.UnitOfElectricCurrent = types.SimpleNamespace(AMPERE="A")

from datetime import datetime, timezone as _tz
_mod_util = types.ModuleType("homeassistant.util")
_mod_util.dt = types.ModuleType("homeassistant.util.dt")
_mod_util.dt.parse_datetime = MagicMock(return_value=None)
_mod_util.dt.utcnow = MagicMock(return_value=datetime(2026, 1, 1, tzinfo=_tz.utc))
_mod_util.dt.as_local = lambda value: value

_mod_entity = types.ModuleType("homeassistant.helpers.entity")
_mod_entity.Entity = _Entity
_mod_entity.DeviceInfo = dict  # DeviceInfo is dict-compatible in entity code

_mod_dispatcher = types.ModuleType("homeassistant.helpers.dispatcher")
_mod_dispatcher.async_dispatcher_connect = MagicMock(return_value=lambda: None)
_mod_dispatcher.async_dispatcher_send = MagicMock()

_mod_scene_pkg = types.ModuleType("homeassistant.components.scene")
_mod_scene_pkg.Scene = _Scene

_mod_switch_pkg = types.ModuleType("homeassistant.components.switch")
_mod_switch_pkg.SwitchEntity = _Entity

_mod_binary_sensor_pkg = types.ModuleType("homeassistant.components.binary_sensor")
_mod_binary_sensor_pkg.BinarySensorEntity = type("_BinarySensorEntity", (_Entity,), {})
_mod_binary_sensor_pkg.BinarySensorDeviceClass = MagicMock()

_mod_sensor_pkg = types.ModuleType("homeassistant.components.sensor")
_mod_sensor_pkg.SensorEntity = type("_SensorEntity", (_Entity,), {})
_mod_sensor_pkg.SensorDeviceClass = MagicMock()
_mod_sensor_pkg.SensorStateClass = MagicMock()

_mod_issue_registry = types.ModuleType("homeassistant.helpers.issue_registry")
_mod_issue_registry.async_create_issue = MagicMock()
_mod_issue_registry.async_delete_issue = MagicMock()
_mod_issue_registry.IssueSeverity = types.SimpleNamespace(ERROR="error")

_mod_event = types.ModuleType("homeassistant.helpers.event")
_mod_event.async_call_later = MagicMock()
_mod_event.async_track_time_interval = MagicMock()

_mod_config_entries = types.ModuleType("homeassistant.config_entries")
_mod_config_entries.ConfigEntry = MagicMock

_mod_entity_platform = types.ModuleType("homeassistant.helpers.entity_platform")
_mod_entity_platform.AddEntitiesCallback = MagicMock

_mod_device_registry = types.ModuleType("homeassistant.helpers.device_registry")
_mod_device_registry.CONNECTION_NETWORK_MAC = "mac"
_mod_device_registry.DeviceInfo = type("DeviceInfo", (dict,), {"__annotations__": {"via_device_id": str}})
_mod_device_registry.async_get = MagicMock()

_mod_aiohttp_client = types.ModuleType("homeassistant.helpers.aiohttp_client")
_mod_aiohttp_client.async_get_clientsession = MagicMock()

class _DataUpdateCoordinator:
    def __init__(self, *args, **kwargs):
        self.data = None

_mod_update_coordinator = types.ModuleType("homeassistant.helpers.update_coordinator")
_mod_update_coordinator.DataUpdateCoordinator = _DataUpdateCoordinator
_mod_update_coordinator.UpdateFailed = type("UpdateFailed", (Exception,), {})
class _CoordinatorEntity(_Entity):
    def __init__(self, coordinator, *args, **kwargs):
        self.coordinator = coordinator

_mod_update_coordinator.CoordinatorEntity = _CoordinatorEntity

class _HomeAssistantError(Exception):
    def __init__(self, *args, translation_domain=None, translation_key=None,
                 translation_placeholders=None):
        super().__init__(*args)
        self.translation_domain = translation_domain
        self.translation_key = translation_key
        self.translation_placeholders = translation_placeholders

_mod_exceptions = types.ModuleType("homeassistant.exceptions")
_mod_exceptions.HomeAssistantError = _HomeAssistantError

_mod_aiohttp = types.ModuleType("aiohttp")
_mod_aiohttp.ClientTimeout = MagicMock()
_mod_aiohttp.ClientError = type("ClientError", (Exception,), {})

_HA_MOCKS = {
    "aiohttp":                               _mod_aiohttp,
    "homeassistant.helpers.device_registry": _mod_device_registry,
    "homeassistant.helpers.aiohttp_client":  _mod_aiohttp_client,
    "homeassistant.helpers.update_coordinator": _mod_update_coordinator,
    "homeassistant":                         types.ModuleType("homeassistant"),
    "homeassistant.core":                    _mod_core,
    "homeassistant.const":                   _mod_const,
    "homeassistant.util":                    _mod_util,
    "homeassistant.util.dt":                 _mod_util.dt,
    "homeassistant.helpers":                 types.ModuleType("homeassistant.helpers"),
    "homeassistant.helpers.entity":          _mod_entity,
    "homeassistant.helpers.dispatcher":      _mod_dispatcher,
    "homeassistant.helpers.entity_platform": _mod_entity_platform,
    "homeassistant.components":              types.ModuleType("homeassistant.components"),
    "homeassistant.components.scene":        _mod_scene_pkg,
    "homeassistant.components.switch":       _mod_switch_pkg,
    "homeassistant.components.binary_sensor": _mod_binary_sensor_pkg,
    "homeassistant.components.sensor":       _mod_sensor_pkg,
    "homeassistant.helpers.event":           _mod_event,
    "homeassistant.helpers.issue_registry":  _mod_issue_registry,
    "homeassistant.config_entries":          _mod_config_entries,
    "homeassistant.exceptions":              _mod_exceptions,
}
for _name, _mod in _HA_MOCKS.items():
    sys.modules.setdefault(_name, _mod)

# Register the package so relative imports (from .client import …) work.
_pkg = types.ModuleType("custom_components")
_pkg_tt = types.ModuleType("custom_components.teletask")
sys.modules.setdefault("custom_components", _pkg)
sys.modules.setdefault("custom_components.teletask", _pkg_tt)


def _load_teletask_module(stem: str):
    """Load a module from the custom_components/teletask directory."""
    fqn = f"custom_components.teletask.{stem}"
    if fqn in sys.modules:
        return sys.modules[fqn]
    spec = importlib.util.spec_from_file_location(fqn, TELETASK_PATH / f"{stem}.py")
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = "custom_components.teletask"
    sys.modules[fqn] = mod
    spec.loader.exec_module(mod)
    return mod


_client_mod = _load_teletask_module("client")
_const_mod  = _load_teletask_module("const")
_webinfo_mod = _load_teletask_module("webinfo")
_hub_mod    = _load_teletask_module("hub")
_entity_mod = _load_teletask_module("entity")
_scene_mod  = _load_teletask_module("scene")
_switch_mod = _load_teletask_module("switch")
_binary_sensor_mod = _load_teletask_module("binary_sensor")
_sensor_mod = _load_teletask_module("sensor")

TeletaskScene           = _scene_mod.TeletaskScene
TeletaskMomentaryButton = _switch_mod.TeletaskMomentaryButton
FunctionCode            = _client_mod.FunctionCode
TELETASK_EVENT          = _const_mod.TELETASK_EVENT
SIGNAL_STATE_UPDATED    = _const_mod.SIGNAL_STATE_UPDATED


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _make_hub(central_id: str = "1", cached_state: dict | None = None) -> MagicMock:
    hub = MagicMock()
    hub.central_id = central_id
    hub.get_state = MagicMock(return_value=cached_state if cached_state is not None else {})
    hub.async_request_state = AsyncMock()
    return hub


def _make_scene(
    fn=FunctionCode.GENMOOD,
    number: int = 2,
    description: str = "Bedtime",
    cached: dict | None = None,
) -> tuple[TeletaskScene, MagicMock]:
    hub = _make_hub(cached_state=cached)
    comp = {
        "function": fn,
        "number": number,
        "description": description,
        "ha_type": "scene",
        "function_name": fn.name,
        "config": {},
        "area": "Living Room",
    }
    entity = TeletaskScene(hub, comp)
    entity.hass = MagicMock()
    entity.async_write_ha_state = MagicMock()
    entity.async_on_remove = MagicMock()
    entity._async_record_activation = MagicMock()
    entity.async_get_last_state = AsyncMock(return_value=None)
    return entity, hub


def _make_button(number: int = 16, pulse_ms: int = 500) -> tuple[TeletaskMomentaryButton, MagicMock]:
    hub = _make_hub()
    comp = {
        "function": int(FunctionCode.RELAY),
        "number": number,
        "description": "Garage Door",
        "ha_type": "button",
        "function_name": "RELAY",
        "config": {"pulse_ms": pulse_ms},
        "area": "Garage",
    }
    entity = TeletaskMomentaryButton(hub, comp)
    entity.hass = MagicMock()
    entity.async_write_ha_state = MagicMock()
    entity.async_on_remove = MagicMock()
    return entity, hub


# ---------------------------------------------------------------------------
# TeletaskScene — state tracking
# ---------------------------------------------------------------------------

class TestTeletaskSceneState:
    def test_handle_update_on_calls_record_activation(self):
        entity, _ = _make_scene()
        entity._handle_state_update({"state": "ON"})
        entity._async_record_activation.assert_called_once()

    def test_handle_update_off_does_not_call_record_activation(self):
        entity, _ = _make_scene()
        entity._handle_state_update({"state": "OFF"})
        entity._async_record_activation.assert_not_called()

    def test_handle_update_missing_key_does_not_call_record_activation(self):
        entity, _ = _make_scene()
        entity._handle_state_update({})
        entity._async_record_activation.assert_not_called()

    def test_handle_update_calls_write_ha_state(self):
        entity, _ = _make_scene()
        entity._handle_state_update({"state": "ON"})
        entity.async_write_ha_state.assert_called_once()

    def test_handle_update_write_ha_state_also_on_off(self):
        entity, _ = _make_scene()
        entity._handle_state_update({"state": "OFF"})
        entity.async_write_ha_state.assert_called_once()


# ---------------------------------------------------------------------------
# TeletaskScene — bus event
# ---------------------------------------------------------------------------

class TestTeletaskSceneBusEvent:
    def test_fires_teletask_event_on_on(self):
        entity, _ = _make_scene(fn=FunctionCode.GENMOOD, number=2, description="Bedtime")
        entity._handle_state_update({"state": "ON"})
        entity.hass.bus.async_fire.assert_called_once_with(
            TELETASK_EVENT,
            {"function": "GENMOOD", "number": 2, "description": "Bedtime", "state": "ON"},
        )

    def test_fires_teletask_event_on_off(self):
        entity, _ = _make_scene(fn=FunctionCode.LOCMOOD, number=4, description="Watch Tv")
        entity._handle_state_update({"state": "OFF"})
        entity.hass.bus.async_fire.assert_called_once_with(
            TELETASK_EVENT,
            {"function": "LOCMOOD", "number": 4, "description": "Watch Tv", "state": "OFF"},
        )

    def test_fires_event_for_timedmood(self):
        entity, _ = _make_scene(fn=FunctionCode.TIMEDMOOD, number=1, description="Evening")
        entity._handle_state_update({"state": "ON"})
        args = entity.hass.bus.async_fire.call_args[0]
        assert args[1]["function"] == "TIMEDMOOD"

    def test_fires_event_for_timedfnc(self):
        entity, _ = _make_scene(fn=FunctionCode.TIMEDFNC, number=3, description="Night Mode")
        entity._handle_state_update({"state": "ON"})
        args = entity.hass.bus.async_fire.call_args[0]
        assert args[1]["function"] == "TIMEDFNC"

    def test_event_always_fires_even_for_unknown_state(self):
        entity, _ = _make_scene()
        entity._handle_state_update({})
        entity.hass.bus.async_fire.assert_called_once()
        args = entity.hass.bus.async_fire.call_args[0]
        assert args[1]["state"] == "unknown"


# ---------------------------------------------------------------------------
# TeletaskScene — async_added_to_hass
# ---------------------------------------------------------------------------

class TestTeletaskSceneAddedToHass:
    def _run(self, coro):
        return asyncio.get_event_loop().run_until_complete(coro)

    def _fake_state(self, state_str, last_changed=None):
        from datetime import datetime, timezone
        s = MagicMock()
        s.state = state_str
        s.last_changed = last_changed or datetime(2026, 1, 1, tzinfo=timezone.utc)
        return s

    def test_calls_write_ha_state_on_added(self):
        entity, _ = _make_scene()
        self._run(entity.async_added_to_hass())
        entity.async_write_ha_state.assert_called()

    def test_registers_dispatcher_subscription(self):
        entity, hub = _make_scene()
        self._run(entity.async_added_to_hass())
        assert entity.async_on_remove.call_count == 2  # state + connection

    def test_signal_format(self):
        """The dispatcher signal must encode central_id, function, and number."""
        entity, hub = _make_scene(fn=FunctionCode.GENMOOD, number=2)
        self._run(entity.async_added_to_hass())
        expected_signal = SIGNAL_STATE_UPDATED.format(
            central_id=hub.central_id,
            function=int(FunctionCode.GENMOOD),
            number=2,
        )
        connect_call = _mod_dispatcher.async_dispatcher_connect.call_args
        assert connect_call[0][1] == expected_signal

    # Since 1.5.5, HA's BaseScene restores the last activation itself. The
    # integration only records a fresh activation when the restored state is
    # not a valid timestamp (e.g. 'OFF' or 'unknown'), so the frontend never
    # gets a non-date value.

    def _with_state(self, monkeypatch, state, parsed):
        monkeypatch.setattr(TeletaskScene, "state", property(lambda self: state), raising=False)
        monkeypatch.setattr(_mod_util.dt, "parse_datetime", MagicMock(return_value=parsed))

    def test_valid_restored_timestamp_is_kept(self, monkeypatch):
        from datetime import datetime, timezone
        ts = "2026-05-01T12:00:00+00:00"
        self._with_state(monkeypatch, ts, datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc))
        entity, _ = _make_scene()
        self._run(entity.async_added_to_hass())
        entity._async_record_activation.assert_not_called()
        entity.async_write_ha_state.assert_called()

    @pytest.mark.parametrize("restored", ["OFF", "unknown", ""])
    def test_invalid_restored_state_is_replaced(self, monkeypatch, restored):
        self._with_state(monkeypatch, restored, None)
        entity, _ = _make_scene()
        self._run(entity.async_added_to_hass())
        entity._async_record_activation.assert_called_once()
        entity.async_write_ha_state.assert_called()


# ---------------------------------------------------------------------------
# TeletaskMomentaryButton — state tracking
# ---------------------------------------------------------------------------

class TestTeletaskButtonState:
    def test_initial_state_dict_is_empty(self):
        entity, _ = _make_button()
        assert entity._state_dict == {}

    def test_initial_is_on_false(self):
        entity, _ = _make_button()
        assert entity.is_on is False

    def test_relay_on_sets_is_on_true(self):
        entity, _ = _make_button()
        entity._handle_state_update({"state": "ON"})
        assert entity.is_on is True

    def test_relay_off_sets_is_on_false(self):
        entity, _ = _make_button()
        entity._handle_state_update({"state": "ON"})
        entity._handle_state_update({"state": "OFF"})
        assert entity.is_on is False

    def test_relay_on_calls_write_ha_state(self):
        entity, _ = _make_button()
        entity._handle_state_update({"state": "ON"})
        entity.async_write_ha_state.assert_called_once()

    def test_relay_off_also_calls_write_ha_state(self):
        """OFF transitions are written to HA state — same as any other RELAY."""
        entity, _ = _make_button()
        entity._handle_state_update({"state": "OFF"})
        entity.async_write_ha_state.assert_called_once()


# ---------------------------------------------------------------------------
# TeletaskMomentaryButton — bus event
# ---------------------------------------------------------------------------

class TestTeletaskButtonBusEvent:
    def test_relay_on_fires_teletask_event(self):
        entity, _ = _make_button(number=16)
        entity._handle_state_update({"state": "ON"})
        entity.hass.bus.async_fire.assert_called_once_with(
            TELETASK_EVENT,
            {"function": "RELAY", "number": 16, "description": "Garage Door", "state": "ON"},
        )

    def test_relay_off_does_not_fire_bus_event(self):
        entity, _ = _make_button()
        entity._handle_state_update({"state": "OFF"})
        entity.hass.bus.async_fire.assert_not_called()

    def test_multiple_on_events_fire_each_time(self):
        entity, _ = _make_button()
        entity._handle_state_update({"state": "ON"})
        entity._handle_state_update({"state": "ON"})
        assert entity.hass.bus.async_fire.call_count == 2

    def test_on_off_on_fires_twice_not_three_times(self):
        entity, _ = _make_button()
        entity._handle_state_update({"state": "ON"})
        entity._handle_state_update({"state": "OFF"})
        entity._handle_state_update({"state": "ON"})
        assert entity.hass.bus.async_fire.call_count == 2


# ---------------------------------------------------------------------------
# TeletaskMomentaryButton — construction
# ---------------------------------------------------------------------------

class TestTeletaskButtonInit:
    def test_default_pulse_ms(self):
        hub = _make_hub()
        comp = {
            "function": int(FunctionCode.RELAY),
            "number": 16,
            "description": "Test",
            "ha_type": "button",
            "function_name": "RELAY",
            "config": {},
            "area": None,
        }
        entity = TeletaskMomentaryButton(hub, comp)
        assert entity._pulse_ms == 500

    def test_custom_pulse_ms(self):
        hub = _make_hub()
        comp = {
            "function": int(FunctionCode.RELAY),
            "number": 16,
            "description": "Test",
            "ha_type": "button",
            "function_name": "RELAY",
            "config": {"pulse_ms": 1000},
            "area": None,
        }
        entity = TeletaskMomentaryButton(hub, comp)
        assert entity._pulse_ms == 1000

    def test_unique_id_format(self):
        entity, hub = _make_button(number=16)
        assert entity._attr_unique_id == f"teletask_{hub.central_id}_{int(FunctionCode.RELAY)}_16"


# ---------------------------------------------------------------------------
# TeletaskMomentaryButton — async_added_to_hass
# ---------------------------------------------------------------------------

class TestTeletaskButtonAddedToHass:
    def _run(self, coro):
        return asyncio.get_event_loop().run_until_complete(coro)

    def test_registers_dispatcher_subscription(self):
        entity, _ = _make_button()
        self._run(entity.async_added_to_hass())
        assert entity.async_on_remove.call_count == 2  # state + connection

    def test_signal_format(self):
        entity, hub = _make_button(number=16)
        self._run(entity.async_added_to_hass())
        expected_signal = SIGNAL_STATE_UPDATED.format(
            central_id=hub.central_id,
            function=int(FunctionCode.RELAY),
            number=16,
        )
        connect_call = _mod_dispatcher.async_dispatcher_connect.call_args
        assert connect_call[0][1] == expected_signal

    def test_seeds_state_from_hub_cache(self):
        hub = _make_hub(cached_state={"state": "OFF"})
        comp = {
            "function": int(FunctionCode.RELAY),
            "number": 16,
            "description": "Garage Door",
            "ha_type": "button",
            "function_name": "RELAY",
            "config": {},
            "area": "Garage",
        }
        entity = TeletaskMomentaryButton(hub, comp)
        entity.hass = MagicMock()
        entity.async_write_ha_state = MagicMock()
        entity.async_on_remove = MagicMock()
        self._run(entity.async_added_to_hass())
        assert entity._state_dict == {"state": "OFF"}

    def test_calls_write_ha_state_on_init(self):
        entity, _ = _make_button()
        self._run(entity.async_added_to_hass())
        entity.async_write_ha_state.assert_called()


# ---------------------------------------------------------------------------
# Central status: hub connection tracking, Connection and Last event entities
# ---------------------------------------------------------------------------

TeletaskHub = _hub_mod.TeletaskHub
TeletaskCentralConnectionSensor = _binary_sensor_mod.TeletaskCentralConnectionSensor
TeletaskCentralLastEventSensor = _sensor_mod.TeletaskCentralLastEventSensor


def _make_real_hub() -> TeletaskHub:
    return TeletaskHub(MagicMock(), "192.168.11.73", 55957, "home", {"componentsTypes": {}})


class TestHubStatus:
    def setup_method(self):
        _mod_dispatcher.async_dispatcher_send.reset_mock()

    def test_starts_disconnected_without_events(self):
        hub = _make_real_hub()
        assert hub.connected is False
        assert hub.last_event is None
        assert hub.status_signal == "teletask_home_hub_status"

    def test_connection_change_signals_once(self):
        hub = _make_real_hub()
        hub._set_connected(True)
        hub._set_connected(True)          # no change → no second signal
        assert hub.connected is True
        signals = [c.args[1] for c in _mod_dispatcher.async_dispatcher_send.call_args_list]
        assert signals == [hub.status_signal, hub.connection_signal]
        hub._set_connected(False)
        assert hub.connected is False
        assert _mod_dispatcher.async_dispatcher_send.call_count == 4

    def test_disconnect_callback_marks_disconnected(self):
        hub = _make_real_hub()
        hub._set_connected(True)
        hub._schedule_reconnect = MagicMock()
        hub._on_disconnect()
        assert hub.connected is False
        hub._schedule_reconnect.assert_called_once()

    def test_event_does_not_signal_connection(self):
        hub = _make_real_hub()
        hub._on_event(_client_mod.TeletaskEvent(function=1, number=22, state={"state": "ON"}))
        signals = [c.args[1] for c in _mod_dispatcher.async_dispatcher_send.call_args_list]
        assert hub.connection_signal not in signals

    def test_event_records_time_and_signals_status(self):
        hub = _make_real_hub()
        event = _client_mod.TeletaskEvent(function=1, number=22, state={"state": "ON"})
        hub._on_event(event)
        assert hub.last_event == _mod_util.dt.utcnow.return_value
        signals = [c.args[1] for c in _mod_dispatcher.async_dispatcher_send.call_args_list]
        assert "teletask_home_hub_status" in signals
        assert "teletask_home_1_22_state" in signals


def _status_entity(cls, hub):
    entity = cls(hub)
    entity.hass = MagicMock()
    entity.hass.loop.time = MagicMock(return_value=1000.0)
    entity.async_write_ha_state = MagicMock()
    entity.async_on_remove = MagicMock()
    return entity


class TestConnectionSensor:
    def test_identity_and_state(self):
        hub = _make_real_hub()
        sensor = _status_entity(TeletaskCentralConnectionSensor, hub)
        assert sensor._attr_unique_id == "teletask_home_central_connection"
        assert sensor._attr_device_info == {"identifiers": {("teletask", "home")}}
        assert sensor._attr_entity_category == "diagnostic"
        assert sensor.is_on is False
        hub.connected = True
        assert sensor.is_on is True
        assert sensor.extra_state_attributes == {"host": "192.168.11.73", "port": 55957}

    async def test_writes_only_on_change(self):
        hub = _make_real_hub()
        sensor = _status_entity(TeletaskCentralConnectionSensor, hub)
        await sensor.async_added_to_hass()
        sensor._handle_status()                       # event, still disconnected
        sensor.async_write_ha_state.assert_not_called()
        hub.connected = True
        sensor._handle_status()
        sensor._handle_status()                       # more events while connected
        assert sensor.async_write_ha_state.call_count == 1


class TestLastEventSensor:
    def setup_method(self):
        _mod_event.async_call_later.reset_mock()
        self.cancel = MagicMock()
        _mod_event.async_call_later.return_value = self.cancel

    async def _added(self):
        hub = _make_real_hub()
        sensor = _status_entity(TeletaskCentralLastEventSensor, hub)
        await sensor.async_added_to_hass()
        return hub, sensor

    async def test_value_is_hub_last_event(self):
        hub, sensor = await self._added()
        assert sensor.native_value is None
        assert sensor._attr_unique_id == "teletask_home_central_last_event"
        hub.last_event = datetime(2026, 11, 7, 12, 0, tzinfo=_tz.utc)
        assert sensor.native_value == hub.last_event

    async def test_burst_is_throttled_with_trailing_write(self):
        hub, sensor = await self._added()               # initial write at t=1000
        sensor.hass.loop.time.return_value = 1010.0
        for _ in range(300):                            # resubscribe burst
            sensor._handle_status()
        sensor.async_write_ha_state.assert_not_called()
        _mod_event.async_call_later.assert_called_once()
        delay = _mod_event.async_call_later.call_args.args[1]
        assert delay == 50.0                            # 60 s since last write

        callback = _mod_event.async_call_later.call_args.args[2]
        sensor.hass.loop.time.return_value = 1060.0
        callback(None)
        sensor.async_write_ha_state.assert_called_once()

    async def test_first_event_after_start_is_written_immediately(self):
        hub, sensor = await self._added()               # added with no event yet
        sensor.hass.loop.time.return_value = 1001.0
        hub.last_event = datetime(2026, 11, 7, 12, 0, tzinfo=_tz.utc)
        sensor._handle_status()                         # first event of the burst
        sensor.async_write_ha_state.assert_called_once()
        _mod_event.async_call_later.assert_not_called()
        hub.last_event = datetime(2026, 11, 7, 12, 0, 1, tzinfo=_tz.utc)
        sensor.hass.loop.time.return_value = 1002.0
        sensor._handle_status()                         # rest of the burst: throttled
        sensor.async_write_ha_state.assert_called_once()
        _mod_event.async_call_later.assert_called_once()

    async def test_writes_immediately_after_quiet_period(self):
        hub, sensor = await self._added()
        sensor.hass.loop.time.return_value = 1100.0     # >60 s since last write
        sensor._handle_status()
        sensor.async_write_ha_state.assert_called_once()
        _mod_event.async_call_later.assert_not_called()

    async def test_pending_write_cancelled_on_remove(self):
        hub, sensor = await self._added()
        remove_cb = sensor.async_on_remove.call_args_list[-1].args[0]
        sensor.hass.loop.time.return_value = 1001.0
        sensor._handle_status()
        remove_cb()
        self.cancel.assert_called_once()


# ---------------------------------------------------------------------------
# Outages: Repairs entry and log noise
# ---------------------------------------------------------------------------

from datetime import timedelta as _td
import logging as _logging

T0 = datetime(2026, 11, 7, 14, 2, tzinfo=_tz.utc)


class TestOutageRepairs:
    def setup_method(self):
        _mod_event.async_call_later.reset_mock()
        _mod_issue_registry.async_create_issue.reset_mock()
        _mod_issue_registry.async_delete_issue.reset_mock()
        self.cancel = MagicMock()
        _mod_event.async_call_later.return_value = self.cancel
        _mod_util.dt.utcnow.return_value = T0
        self.hub = _make_real_hub()
        self.hub._client = MagicMock()
        self.hub._client.last_error = "[Errno 113] No route to host"
        self.hub._client.refusal_code = None
        self.hub._client.license_refused = False

    def teardown_method(self):
        _mod_util.dt.utcnow.return_value = datetime(2026, 1, 1, tzinfo=_tz.utc)

    def _fire_issue_timer(self):
        _mod_event.async_call_later.call_args.args[2](None)

    def test_disconnect_schedules_issue_after_delay(self):
        self.hub._set_connected(False)
        assert self.hub.outage_since == T0
        args = _mod_event.async_call_later.call_args.args
        assert args[1] == _td(minutes=5)
        _mod_issue_registry.async_create_issue.assert_not_called()

    def test_issue_created_when_still_down(self):
        self.hub._set_connected(False)
        self._fire_issue_timer()
        call = _mod_issue_registry.async_create_issue.call_args
        assert call.args[1:] == ("teletask", "central_unreachable_home")
        assert call.kwargs["translation_key"] == "central_unreachable"
        assert call.kwargs["is_fixable"] is False
        assert call.kwargs["translation_placeholders"] == {
            "central_id": "home",
            "host": "192.168.11.73",
            "port": "55957",
            "since": "2026-11-07 14:02",
            "error": "[Errno 113] No route to host",
        }

    def test_quick_blip_never_creates_issue(self):
        self.hub._set_connected(True)
        self.hub._set_connected(False)
        _mod_util.dt.utcnow.return_value = T0 + _td(seconds=40)
        self.hub._set_connected(True)
        self.cancel.assert_called_once()                       # timer cancelled
        _mod_issue_registry.async_create_issue.assert_not_called()
        assert self.hub.outage_since is None

    def test_reconnect_clears_issue_and_logs_duration(self, caplog):
        self.hub._set_connected(False)
        self.hub._reconnect_attempts = 24
        self._fire_issue_timer()
        _mod_util.dt.utcnow.return_value = T0 + _td(minutes=12, seconds=5)
        with caplog.at_level(_logging.WARNING):
            self.hub._set_connected(True)
        _mod_issue_registry.async_delete_issue.assert_any_call(
            self.hub.hass, "teletask", "central_unreachable_home"
        )
        assert "after 12m 5s (24 reconnect attempts)" in caplog.text

    def test_repeated_disconnects_keep_original_start(self):
        self.hub._set_connected(False)
        _mod_util.dt.utcnow.return_value = T0 + _td(minutes=3)
        self.hub._set_connected(False)
        assert self.hub.outage_since == T0
        assert _mod_event.async_call_later.call_count == 1

    def test_timer_after_recovery_does_nothing(self):
        self.hub._set_connected(False)
        callback = _mod_event.async_call_later.call_args.args[2]
        self.hub._set_connected(True)
        callback(None)                                         # late timer fire
        _mod_issue_registry.async_create_issue.assert_not_called()

    async def test_stop_removes_issue_and_timer(self):
        self.hub._client.disconnect = AsyncMock()
        self.hub._set_connected(False)
        await self.hub.async_stop()
        self.cancel.assert_called_once()
        _mod_issue_registry.async_delete_issue.assert_any_call(
            self.hub.hass, "teletask", "central_unreachable_home"
        )

    async def test_failed_initial_connect_starts_outage(self, caplog):
        self.hub._client.connect = AsyncMock(return_value=False)
        self.hub.web_coordinator.async_refresh = AsyncMock()
        self.hub.web_coordinator.async_add_listener = MagicMock()
        self.hub._schedule_reconnect = MagicMock()
        with caplog.at_level(_logging.WARNING):
            await self.hub.async_setup()
        assert self.hub.outage_since == T0
        assert "No route to host" in caplog.text
        self.hub._schedule_reconnect.assert_called_once()

    async def test_retries_log_at_debug_only(self, caplog, monkeypatch):
        monkeypatch.setattr(_hub_mod, "RECONNECT_INTERVAL", 0)
        self.hub._set_connected(False)
        self.hub._client.connected = False
        results = [False, False, True]

        async def connect():
            self.hub._client.connected = results.pop(0)
            return self.hub._client.connected

        self.hub._client.connect = connect
        self.hub._subscribe_all = AsyncMock()
        with caplog.at_level(_logging.DEBUG, logger=_hub_mod._LOGGER.name):
            await self.hub._reconnect_loop()
        warnings = [r for r in caplog.records if r.levelno >= _logging.WARNING]
        debugs = [r.getMessage() for r in caplog.records if r.levelno == _logging.DEBUG]
        assert len(warnings) == 1 and "Reconnected" in warnings[0].getMessage()
        assert "3 reconnect attempts" in warnings[0].getMessage()
        assert sum("Reconnect attempt" in m for m in debugs) == 2
        assert self.hub.connected is True
        self.hub._subscribe_all.assert_awaited_once()

    async def test_drop_during_resubscribe_keeps_retrying(self, monkeypatch):
        """A connection lost while the reconnect subscribes must be retried.

        The drop calls _on_disconnect from inside the reconnect task, so
        _schedule_reconnect sees that task still running and does nothing:
        the loop itself has to carry on, or the hub stays down for good.
        """
        monkeypatch.setattr(_hub_mod, "RECONNECT_INTERVAL", 0)
        client = self.hub._client
        client.connected = False
        client.connect = AsyncMock(side_effect=lambda: setattr(client, "connected", True) or True)
        subscribes = 0

        async def subscribe_all():
            nonlocal subscribes
            subscribes += 1
            if subscribes == 1:  # no acknowledge for a LOG: the client drops
                client.connected = False
                self.hub._on_disconnect()

        self.hub._subscribe_all = subscribe_all
        self.hub.hass.loop.create_task = MagicMock()
        self.hub._set_connected(False)
        self.hub._reconnect_task = asyncio.ensure_future(self.hub._reconnect_loop())
        await asyncio.wait_for(self.hub._reconnect_task, 1)
        self.hub.hass.loop.create_task.assert_not_called()  # the guard held
        assert client.connect.await_count == 2
        assert subscribes == 2
        assert self.hub.connected is True
        assert self.hub.outage_since is None


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(0, "0s"), (45, "45s"), (725, "12m 5s"), (3 * 3600 + 20 * 60 + 9, "3h 20m"), (-5, "0s")],
)
def test_format_duration(seconds, text):
    assert _hub_mod._format_duration(_td(seconds=seconds)) == text


class TestCentralLink:
    """Every component device, scenes included, is "Connected via" the central."""

    def test_scene_device_links_to_central(self):
        hub = _make_hub(central_id="home")
        hub.central_device_id = "central-device-id"
        comp = {"function": FunctionCode.LOCMOOD, "number": 5, "description": "Leaving house",
                "function_name": "LOCMOOD", "config": {}}
        scene = TeletaskScene(hub, comp)
        assert scene._attr_device_info["via_device_id"] == "central-device-id"
        assert "via_device" not in scene._attr_device_info

    def test_falls_back_to_via_device_without_device_id(self):
        hub = _make_hub(central_id="home")
        hub.central_device_id = None
        assert _entity_mod.central_link(hub) == {"via_device": ("teletask", "home")}

    def test_regular_entity_and_scene_use_same_link(self):
        hub = _make_hub(central_id="home")
        hub.central_device_id = "central-device-id"
        relay = {"function": 1, "number": 1, "description": "Garage", "function_name": "RELAY", "config": {}}
        entity = _entity_mod.TeletaskEntity(hub, relay)
        assert entity._attr_device_info["via_device_id"] == "central-device-id"


# ---------------------------------------------------------------------------
# Licence refusal (0x0E 0x00) and the reconnect loop
# ---------------------------------------------------------------------------

TeletaskCentralConnectionStatusSensor = _sensor_mod.TeletaskCentralConnectionStatusSensor


class _FakeClient:
    """Just enough of TeletaskClient for the hub's reconnect logic."""

    def __init__(self, results):
        self._results = list(results)  # connect() outcomes: True, False or "license"
        self.connected = False
        self.refusal_code = None
        self.last_error = None
        self.connects = 0

    @property
    def license_refused(self):
        return self.refusal_code == 0

    def clear_subscriptions(self):
        pass

    async def connect(self):
        self.connects += 1
        result = self._results.pop(0)
        self.refusal_code = 0 if result == "license" else None
        self.last_error = "refused: DoIP licence" if result == "license" else (
            None if result is True else "[Errno 111] Connection refused")
        self.connected = result is True
        return self.connected

    async def disconnect(self):
        self.connected = False


class TestLicenceRefusal:
    def setup_method(self):
        _mod_issue_registry.async_create_issue.reset_mock()
        _mod_issue_registry.async_delete_issue.reset_mock()
        _mod_event.async_call_later.reset_mock()
        _mod_util.dt.utcnow.return_value = T0
        self.hub = _make_real_hub()

    def test_status_values(self):
        self.hub._client = _FakeClient([])
        assert self.hub.connection_status == "unreachable"
        self.hub._client.refusal_code = 3
        assert self.hub.connection_status == "refused"
        self.hub._client.refusal_code = 0
        assert self.hub.connection_status == "license_refused"
        self.hub.connected = True
        assert self.hub.connection_status == "connected"
        assert self.hub.last_error is None

    def test_licence_issue_right_away_and_logged_once(self, caplog):
        self.hub._client = _FakeClient([])
        self.hub._client.refusal_code = 0
        with caplog.at_level(_logging.WARNING):
            self.hub._note_failure()
            self.hub._note_failure()   # same reason again: no second warning/issue
        assert _mod_issue_registry.async_create_issue.call_count == 1
        call = _mod_issue_registry.async_create_issue.call_args
        assert call.args[1:] == ("teletask", "license_refused_home")
        assert call.kwargs["translation_key"] == "license_refused"
        assert caplog.text.count("no free DoIP connection") == 1

    def test_no_generic_outage_issue_when_licence_is_the_reason(self):
        self.hub._client = _FakeClient([])
        self.hub._client.refusal_code = 0
        self.hub._set_connected(False)
        _mod_event.async_call_later.call_args.args[2](None)   # 5-minute timer fires
        _mod_issue_registry.async_create_issue.assert_not_called()

    async def test_reconnect_clears_licence_issue(self, monkeypatch):
        monkeypatch.setattr(_hub_mod, "RECONNECT_INTERVAL", 0)
        self.hub._client = _FakeClient(["license", True])
        self.hub._subscribe_all = AsyncMock()
        self.hub._set_connected(False)
        await self.hub._reconnect_loop()
        assert self.hub.connected is True
        assert self.hub.connection_status == "connected"
        _mod_issue_registry.async_create_issue.assert_called_once()
        _mod_issue_registry.async_delete_issue.assert_any_call(
            self.hub.hass, "teletask", "license_refused_home"
        )

    async def test_drop_during_resubscribe_keeps_retrying(self, monkeypatch):
        """The bug of 01/12/2026: the loop ended and nobody retried any more."""
        monkeypatch.setattr(_hub_mod, "RECONNECT_INTERVAL", 0)
        client = _FakeClient([True, False, True])
        self.hub._client = client

        drops = [True]

        async def subscribe():
            if drops:
                drops.pop()
                client.connected = False   # reset by the central while subscribing

        self.hub._subscribe_all = subscribe
        await asyncio.wait_for(self.hub._reconnect_loop(), timeout=2)
        assert client.connects == 3
        assert client.connected is True


class TestConnectionStatusSensor:
    async def test_state_and_writes_only_on_change(self):
        hub = _make_real_hub()
        hub._client = _FakeClient([])
        sensor = _status_entity(TeletaskCentralConnectionStatusSensor, hub)
        assert sensor._attr_unique_id == "teletask_home_central_connection_status"
        assert sensor._attr_entity_category is None  # shown on auto dashboards
        assert sensor.native_value == "unreachable"
        await sensor.async_added_to_hass()
        sensor._handle_status()
        sensor.async_write_ha_state.assert_not_called()
        hub._client.refusal_code = 0
        hub._client.last_error = "refused: DoIP licence"
        sensor._handle_status()
        assert sensor.native_value == "license_refused"
        assert sensor.extra_state_attributes == {"last_error": "refused: DoIP licence"}
        sensor._handle_status()
        assert sensor.async_write_ha_state.call_count == 1


# ---------------------------------------------------------------------------
# Disconnected central: commands raise, entities go unavailable
# ---------------------------------------------------------------------------

class TestDisconnected:
    async def test_strict_command_raises_when_not_connected(self):
        client = _client_mod.TeletaskClient("127.0.0.1", 1, lambda e: None)
        with pytest.raises(_client_mod.TeletaskNotConnectedError):
            await client.set_state(FunctionCode.RELAY, 1, 0xFF)

    async def test_background_request_does_not_raise(self):
        client = _client_mod.TeletaskClient("127.0.0.1", 1, lambda e: None)
        await client.get_state(FunctionCode.RELAY, 1)

    async def test_write_failure_raises_and_marks_disconnected(self):
        lost = MagicMock()
        client = _client_mod.TeletaskClient("127.0.0.1", 1, lambda e: None, lost)
        client._connected = True
        client._writer = MagicMock()
        client._writer.drain = AsyncMock(side_effect=ConnectionResetError("reset by peer"))
        with pytest.raises(_client_mod.TeletaskNotConnectedError, match="reset by peer"):
            await client.set_state(FunctionCode.RELAY, 1, 0xFF)
        assert client.connected is False
        lost.assert_called_once()

    async def test_hub_raises_translated_error_and_skips_optimistic_update(self):
        hub = _make_real_hub()
        _mod_dispatcher.async_dispatcher_send.reset_mock()
        with pytest.raises(_HomeAssistantError) as err:
            await hub.async_set_relay(1, True)
        assert err.value.translation_key == "not_connected"
        assert err.value.translation_placeholders["host"] == "192.168.11.73"
        assert hub.get_state(FunctionCode.RELAY, 1) == {}
        _mod_dispatcher.async_dispatcher_send.assert_not_called()

    def test_entity_availability_follows_hub(self):
        hub = _make_real_hub()
        entity, _ = _make_button()
        entity._hub = hub
        assert entity.available is False
        hub._set_connected(True)
        assert entity.available is True

    def test_scene_availability_follows_hub(self):
        hub = _make_real_hub()
        scene, _ = _make_scene()
        scene._hub = hub
        assert scene.available is False
        hub._set_connected(True)
        assert scene.available is True


class TestReconnectCleanup:
    def test_disconnect_closes_socket(self):
        client = _client_mod.TeletaskClient("127.0.0.1", 1, lambda e: None, MagicMock())
        writer = MagicMock()
        client._connected, client._writer = True, writer
        client._handle_disconnect()
        writer.close.assert_called_once()
        assert client._writer is None

    async def test_connect_stops_old_keep_alive(self):
        client = _client_mod.TeletaskClient("127.0.0.1", 1, lambda e: None)
        old = asyncio.ensure_future(asyncio.sleep(60))
        client._keep_alive_task = old
        await client.connect()  # port 1: refused
        await asyncio.sleep(0)
        assert old.cancelled()
        assert client.last_error


# ---------------------------------------------------------------------------
# Meter sensor types (P1 interface): POWER, ENERGY, CURRENT
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("sensor_type", "unit"), [("POWER", "W"), ("ENERGY", "kWh"), ("CURRENT", "A")])
def test_meter_sensor_units(sensor_type, unit):
    hub = _make_real_hub()
    comp = {"function": 20, "number": 77, "description": "Verbruik", "function_name": "SENSOR",
            "config": {"type": sensor_type}}
    sensor = _sensor_mod.TeletaskSensor(hub, comp)
    assert sensor._attr_native_unit_of_measurement == unit
    assert sensor._sensor_type == sensor_type


def test_meter_values_are_decoded_directly_on_g3():
    import struct
    for sensor_type, value in (("POWER", 2443.0), ("ENERGY", 2.5), ("CURRENT", 9.0)):
        result = _client_mod.decode_sensor(sensor_type, struct.pack(">f", value), g3=True)
        assert result["value"] == value


# ---------------------------------------------------------------------------
# Flags as read-only contacts (hatype binary_sensor)
# ---------------------------------------------------------------------------

def _flag(config):
    return {"function": 15, "number": 8, "description": "Voordeur privé", "function_name": "FLAG",
            "ha_type": config.get("hatype"), "config": config}


@pytest.mark.parametrize(("invert", "state", "expected"), [
    (False, "ON", True), (False, "OFF", False), (True, "ON", False), (True, "OFF", True),
    (False, None, None),
])
def test_flag_contact_state(invert, state, expected):
    hub = _make_real_hub()
    sensor = _binary_sensor_mod.TeletaskFlagBinarySensor(
        hub, _flag({"hatype": "binary_sensor", "invert": invert, "device_class": "door"}))
    sensor._state_dict = {"state": state} if state else {}
    assert sensor.is_on is expected


def test_flag_contact_is_not_a_switch_and_has_no_turn_on():
    sensor_cls = _binary_sensor_mod.TeletaskFlagBinarySensor
    assert not hasattr(sensor_cls, "async_turn_on")
    assert "binary_sensor" in _load_teletask_module("configfile").HATYPE_OPTIONS["FLAG"]


def test_digital_input_contact_with_invert():
    hub = _make_real_hub()
    comp = {"function": 28, "number": 9, "description": "Deur bijkeuken", "function_name": "DIGITALINPUT",
            "config": {"device_class": "door", "invert": True}}
    sensor = _binary_sensor_mod.TeletaskFlagBinarySensor(hub, comp)
    sensor._state_dict = {"state": "ON"}     # contact closed
    assert sensor.is_on is False             # door closed
    sensor._state_dict = {"state": "OFF"}
    assert sensor.is_on is True


# ---------------------------------------------------------------------------
# "device" in config.json: several components under one device
# ---------------------------------------------------------------------------

def test_components_with_device_share_one_device():
    hub = _make_real_hub()
    comps = [{"function": 20, "number": n, "description": d, "function_name": "SENSOR",
              "config": {"type": "POWER", "device": "P1-meter"}} for n, d in ((77, "Verbruik nu"), (79, "Kwartierpiek"))]
    infos = [_sensor_mod.TeletaskSensor(hub, c)._attr_device_info for c in comps]
    assert infos[0]["identifiers"] == infos[1]["identifiers"] == {("teletask", "home_device_p1_meter")}
    assert infos[0]["name"] == "P1-meter"


def test_device_identifiers_in_use():
    hub = _make_real_hub()
    hub._components = {
        (20, 77): {"config": {"device": "P1-meter"}},
        (2, 5): {"config": {}},
    }
    assert hub.device_identifiers_in_use() == {"home", "home_device_p1_meter", "home_2_5"}


# ---------------------------------------------------------------------------
# G3 climate zones (function 17), read-only option
# ---------------------------------------------------------------------------

def _climate_module():
    """Load climate.py against a minimal homeassistant.components.climate stub."""
    import enum
    stub = types.ModuleType("homeassistant.components.climate")
    stub.ATTR_TEMPERATURE = "temperature"

    class ClimateEntityFeature(enum.IntFlag):
        TARGET_TEMPERATURE = 1
        FAN_MODE = 8
        PRESET_MODE = 16
        TURN_OFF = 128
        TURN_ON = 256

    class HVACMode(str, enum.Enum):
        OFF = "off"; HEAT = "heat"; COOL = "cool"; AUTO = "auto"; DRY = "dry"; FAN_ONLY = "fan_only"  # noqa: E702

    class HVACAction(str, enum.Enum):
        OFF = "off"; HEATING = "heating"; COOLING = "cooling"  # noqa: E702

    stub.ClimateEntityFeature, stub.HVACMode, stub.HVACAction = ClimateEntityFeature, HVACMode, HVACAction
    stub.ClimateEntity = _Entity
    sys.modules["homeassistant.components.climate"] = stub
    sys.modules.pop("custom_components.teletask.climate", None)
    return _load_teletask_module("climate")


def _climate(config):
    hub = _make_real_hub()
    hub._set = AsyncMock()
    hub.optimistic_merge = MagicMock()
    comp = {"function": 17, "number": 17, "description": "Woonkamer", "function_name": "CLIMATE", "config": config}
    return hub, _climate_module().TeletaskClimate(hub, comp)


async def test_climate_g3_readonly_refuses_changes():
    hub, ent = _climate({"readonly": True})
    ent._state_dict = {"power": "ON", "target_temperature": 21.0}
    with pytest.raises(Exception):
        await ent.async_set_temperature(temperature=22.0)
    hub._set.assert_not_awaited()


async def test_climate_g3_target_is_sent_as_float_to_function_17():
    import struct
    hub, ent = _climate({})
    ent._state_dict = {"power": "ON"}
    await ent.async_set_temperature(temperature=21.5)
    args = hub._set.await_args.args
    assert args[0] == 17 and args[1] == 17 and args[2] == 87
    assert bytes(args[3:]) == struct.pack(">f", 21.5 + 273.0)  # Kelvin, as a Palas expects


def _subscribing_hub(components: dict) -> TeletaskHub:
    hub = TeletaskHub(MagicMock(), "192.168.11.73", 55957, "home", {"componentsTypes": components})
    hub._parse_config()
    hub._client = MagicMock()
    hub._client.connected = True
    hub._client.log_subscribe = AsyncMock()
    hub._client.subscribe_device = AsyncMock()
    hub._client.groupget = AsyncMock()
    return hub


class TestLogSubscriptions:
    COMPONENTS = {
        "RELAY": [{"number": 1}, {"number": 2}],
        "DIMMER": [{"number": 3}],
    }

    @pytest.fixture(autouse=True)
    def _fast(self, monkeypatch):
        monkeypatch.setattr(_hub_mod, "RESYNC_SETTLE_SECONDS", 0)

    async def test_one_log_per_function_type(self):
        hub = _subscribing_hub(self.COMPONENTS)
        assert await hub._send_logs() is True
        sent = [c.args[0] for c in hub._client.log_subscribe.call_args_list]
        assert sent == [FunctionCode.RELAY, FunctionCode.DIMMER]

    async def test_missing_acknowledge_stops_the_subscribe(self):
        hub = _subscribing_hub(self.COMPONENTS)
        hub._client.log_subscribe.side_effect = _client_mod.TeletaskNoAckError("no acknowledge for LOG RELAY")
        await hub._subscribe_all()
        # The client dropped the connection; the reconnect subscribes again.
        hub._client.log_subscribe.assert_awaited_once()
        hub._client.groupget.assert_not_awaited()
        assert hub.resyncing is False

    async def test_refresh_resends_logs_while_resyncing(self):
        hub = _subscribing_hub(self.COMPONENTS)
        seen: list[bool] = []
        hub._client.log_subscribe.side_effect = lambda fn: seen.append(hub.resyncing)
        await hub._refresh_logs()
        assert seen == [True, True]  # replayed states aren't taken for presses
        assert hub.resyncing is False
        hub._client.groupget.assert_not_awaited()

    async def test_refresh_skipped_while_disconnected_or_subscribing(self):
        hub = _subscribing_hub(self.COMPONENTS)
        hub._client.connected = False
        await hub._refresh_logs()
        hub._client.connected = True
        hub.resyncing = True
        await hub._refresh_logs()
        hub._client.log_subscribe.assert_not_awaited()

    async def test_refresh_is_scheduled_and_cancelled(self):
        hub = _subscribing_hub(self.COMPONENTS)
        hub.web_coordinator = MagicMock(async_refresh=AsyncMock())
        hub._client.connect = AsyncMock(return_value=False)
        hub._schedule_reconnect = MagicMock()
        unsub = MagicMock()
        _mod_event.async_track_time_interval.reset_mock()
        _mod_event.async_track_time_interval.return_value = unsub
        await hub.async_setup()
        args = _mod_event.async_track_time_interval.call_args.args
        assert args[1] == hub._refresh_logs
        assert args[2] == _hub_mod.LOG_REFRESH_INTERVAL
        hub._client.disconnect = AsyncMock()
        await hub.async_stop()
        unsub.assert_called_once()


class TestComponentNotFound:
    """The central answers a state request without a state: no such component."""

    def _hub(self) -> TeletaskHub:
        return _subscribing_hub({
            "DIGITALINPUT": [{"number": 15, "description": "Detector"}],
            "FLAG": [{"number": 4, "description": "Spotlight"}],
        })

    def _not_found(self, fn: int, number: int):
        return _client_mod.TeletaskEvent(function=fn, number=number, state={}, not_found=True)

    def test_warns_once_with_doip_hint(self, caplog):
        hub = self._hub()
        with caplog.at_level("WARNING"):
            hub._on_event(self._not_found(FunctionCode.DIGITALINPUT, 15))
            hub._on_event(self._not_found(FunctionCode.DIGITALINPUT, 15))
        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        assert 'no DIGITALINPUT 15 ("Detector")' in warnings[0]
        assert "use INPUT" in warnings[0]
        # Not stored as a state: the entity stays unknown.
        assert hub._component_states[(FunctionCode.DIGITALINPUT, 15)] == {}

    def test_classic_type_points_to_prosoft(self, caplog):
        hub = self._hub()
        with caplog.at_level("WARNING"):
            hub._on_event(self._not_found(FunctionCode.FLAG, 4))
        assert "Check the number in PROSOFT" in caplog.text
        assert "DoIP" not in caplog.text
