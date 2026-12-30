"""Teletask sensor platform — temperature, humidity, light, gas, pulse counter."""
from __future__ import annotations

import logging

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from datetime import datetime

from homeassistant.const import (
    LIGHT_LUX,
    PERCENTAGE,
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .client import FunctionCode
from .const import DOMAIN
from .entity import TeletaskCentralStatusEntity, TeletaskEntity
from .hub import CONNECTION_STATUSES, TeletaskHub

_LOGGER = logging.getLogger(__name__)

_SENSOR_TYPE_MAP = {
    "TEMPERATURE": {
        "device_class": SensorDeviceClass.TEMPERATURE,
        "state_class": SensorStateClass.MEASUREMENT,
        "unit": UnitOfTemperature.CELSIUS,
    },
    "HUMIDITY": {
        "device_class": SensorDeviceClass.HUMIDITY,
        "state_class": SensorStateClass.MEASUREMENT,
        "unit": PERCENTAGE,
    },
    "LIGHT": {
        "device_class": SensorDeviceClass.ILLUMINANCE,
        "state_class": SensorStateClass.MEASUREMENT,
        "unit": LIGHT_LUX,
    },
    "GAS": {
        "device_class": None,
        "state_class": SensorStateClass.MEASUREMENT,
        "unit": None,
    },
    "PULSECOUNTER": {
        # Real-time value (e.g. W); the running total is a separate sensor.
        "device_class": None,
        "state_class": SensorStateClass.MEASUREMENT,
        "unit": None,
    },
    # Meter values, e.g. from the P1 interface (TDS12340BE) of a digital meter.
    # A G3 central reports them directly as floats in these units.
    "POWER": {
        "device_class": SensorDeviceClass.POWER,
        "state_class": SensorStateClass.MEASUREMENT,
        "unit": UnitOfPower.WATT,
    },
    "ENERGY": {
        # TOTAL_INCREASING: usable in the Energy dashboard; a reset to a lower
        # value is treated as a new meter cycle, not as negative use.
        "device_class": SensorDeviceClass.ENERGY,
        "state_class": SensorStateClass.TOTAL_INCREASING,
        "unit": UnitOfEnergy.KILO_WATT_HOUR,
    },
    "CURRENT": {
        "device_class": SensorDeviceClass.CURRENT,
        "state_class": SensorStateClass.MEASUREMENT,
        "unit": UnitOfElectricCurrent.AMPERE,
    },
    "TEMPERATURECONTROL": {
        "device_class": SensorDeviceClass.TEMPERATURE,
        "state_class": SensorStateClass.MEASUREMENT,
        "unit": UnitOfTemperature.CELSIUS,
    },
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    hub: TeletaskHub = hass.data[DOMAIN][entry.entry_id]
    sensors = hub.get_components_by_function(FunctionCode.SENSOR)
    entities: list[SensorEntity] = [TeletaskSensor(hub, comp) for comp in sensors]
    entities += [
        TeletaskPulseTotalSensor(hub, comp)
        for comp in sensors
        if comp.get("config", {}).get("type") == "PULSECOUNTER"
    ]
    entities += [
        TeletaskCentralClockSensor(hub),
        TeletaskCentralClockOffsetSensor(hub),
        TeletaskCentralProjectSensor(hub),
        TeletaskCentralLastEventSensor(hub),
        TeletaskCentralConnectionStatusSensor(hub),
    ]
    async_add_entities(entities)


class TeletaskCentralConnectionStatusSensor(TeletaskCentralStatusEntity, SensorEntity):
    """Why the control connection is up or down.

    connected, license_refused (no DoIP licence, test period expired, or another
    client already uses the only allowed connection), refused (another refusal
    code, e.g. the central is starting up) or unreachable. The Connection binary
    sensor only says up or down; this one says what to do about it, and can
    drive a notification automation.

    Not a diagnostic entity, unlike the central's other status entities:
    auto-generated dashboards hide diagnostic entities, and this one is meant
    to be seen there as a health check.
    """

    _key = "connection_status"
    _attr_name = "Connection status"
    _attr_entity_category = None
    _attr_translation_key = "connection_status"
    _attr_icon = "mdi:lan-check"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = CONNECTION_STATUSES

    _written: str | None = None

    @property
    def native_value(self) -> str:
        return self._hub.connection_status

    @property
    def extra_state_attributes(self) -> dict:
        return {"last_error": self._hub.last_error}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._written = self._hub.connection_status

    @callback
    def _handle_status(self) -> None:
        # The status signal also fires on every event; only write on a change.
        if self._hub.connection_status != self._written:
            self._written = self._hub.connection_status
            self.async_write_ha_state()


class TeletaskSensor(TeletaskEntity, SensorEntity):
    """A Teletask sensor zone's measured value."""

    def __init__(self, hub: TeletaskHub, component: dict) -> None:
        super().__init__(hub, component)
        config = component.get("config", {})
        self._sensor_type = config.get("type", "TEMPERATURE")
        meta = _SENSOR_TYPE_MAP.get(self._sensor_type, _SENSOR_TYPE_MAP["TEMPERATURE"])
        self._attr_device_class = meta["device_class"]
        self._attr_state_class = meta["state_class"]
        # Allow config.json to override unit
        self._attr_native_unit_of_measurement = (
            config.get("ha_unit_of_measurement")
            or meta["unit"]
        )
        decimals = _int_or_none(config.get("decimals"))
        if decimals is not None:
            self._attr_suggested_display_precision = decimals

    @property
    def native_value(self) -> float | None:
        raw = self._state_dict.get("value")
        if raw is None:
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    @property
    def extra_state_attributes(self) -> dict:
        if self._sensor_type == "TEMPERATURECONTROL":
            return {}  # the climate entity carries the zone's settings
        attrs = dict(self._state_dict)
        attrs.pop("value", None)
        attrs.pop("state", None)
        return attrs


class TeletaskPulseTotalSensor(TeletaskEntity, SensorEntity):
    """Total of a pulse counter (since midnight or the last 24 h, per PROSOFT)."""

    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, hub: TeletaskHub, component: dict) -> None:
        super().__init__(hub, component)
        config = component.get("config", {})
        self._attr_unique_id = f"{self._attr_unique_id}_total"
        self._attr_name = f"{self._description} total"
        self._attr_native_unit_of_measurement = config.get("total_unit_of_measurement")
        if self._attr_native_unit_of_measurement == "kWh":
            self._attr_device_class = SensorDeviceClass.ENERGY

    @property
    def native_value(self) -> float | None:
        return self._state_dict.get("total")


def _int_or_none(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# ----------------------------------------------------------------------
# Central unit diagnostics (from the built-in support web page)
# ----------------------------------------------------------------------


class _TeletaskCentralSensor(CoordinatorEntity, SensorEntity):
    """Diagnostic sensor attached to the central unit device."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _key: str

    def __init__(self, hub: TeletaskHub) -> None:
        super().__init__(hub.web_coordinator)
        self._hub = hub
        self._attr_unique_id = f"teletask_{hub.central_id}_central_{self._key}"
        self._attr_device_info = {"identifiers": {(DOMAIN, hub.central_id)}}

    @property
    def available(self) -> bool:
        return super().available and not self._hub.web_page_missing


class TeletaskCentralClockSensor(_TeletaskCentralSensor):
    """The central's own clock (drives its timed functions)."""

    _key = "clock"
    _attr_name = "Clock"
    _attr_icon = "mdi:clock-outline"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    @property
    def native_value(self) -> datetime | None:
        data = self.coordinator.data
        return data.clock if data else None


class TeletaskCentralClockOffsetSensor(_TeletaskCentralSensor):
    """Seconds the central's clock is ahead (+) or behind (−) Home Assistant."""

    _key = "clock_offset"
    _attr_name = "Clock offset"
    _attr_icon = "mdi:clock-alert-outline"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS

    @property
    def native_value(self) -> float | None:
        data = self.coordinator.data
        return data.clock_offset if data else None


class TeletaskCentralProjectSensor(_TeletaskCentralSensor):
    """PROSOFT project file currently loaded in the central."""

    _key = "project_file"
    _attr_name = "Project file"
    _attr_icon = "mdi:file-cog-outline"

    @property
    def native_value(self) -> str | None:
        data = self.coordinator.data
        return data.info.project_file if data else None

    @property
    def extra_state_attributes(self) -> dict:
        data = self.coordinator.data
        if not data:
            return {}
        info = data.info
        return {
            "owner": info.project_owner,
            "type_code": info.type_code,
            "os_date": info.os_date,
        }


class TeletaskCentralLastEventSensor(TeletaskCentralStatusEntity, SensorEntity):
    """When the central last reported a state (any output, input, mood, ...).

    The first event after the entity is added is written immediately, so the
    value isn't "unknown" for a minute after every start or reload. After that,
    writes are throttled: at most one per WRITE_INTERVAL, with a trailing write
    so the value is never more than WRITE_INTERVAL out of date. A resubscribe
    delivers hundreds of events in a second, which would otherwise flood the
    recorder.
    """

    WRITE_INTERVAL = 60  # seconds

    _key = "last_event"
    _attr_name = "Last event"
    _attr_icon = "mdi:message-arrow-left-outline"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    _last_write: float | None = None
    _written_value: datetime | None = None
    _cancel_pending: CALLBACK_TYPE | None = None

    @property
    def native_value(self) -> datetime | None:
        return self._hub.last_event

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._cancel_scheduled_write)
        # The platform writes the initial state right after this returns.
        self._last_write = self.hass.loop.time()
        self._written_value = self._hub.last_event

    @callback
    def _handle_status(self) -> None:
        if self._written_value is None and self._hub.last_event is not None:
            self._write_now()  # first value: don't make it wait
            return
        if self._cancel_pending is not None:
            return  # a trailing write is already scheduled
        elapsed = self.hass.loop.time() - (self._last_write or 0.0)
        if elapsed >= self.WRITE_INTERVAL:
            self._write_now()
        else:
            self._cancel_pending = async_call_later(
                self.hass, self.WRITE_INTERVAL - elapsed, self._scheduled_write
            )

    @callback
    def _scheduled_write(self, _now: datetime) -> None:
        self._cancel_pending = None
        self._write_now()

    @callback
    def _write_now(self) -> None:
        self._last_write = self.hass.loop.time()
        self._written_value = self._hub.last_event
        self.async_write_ha_state()

    @callback
    def _cancel_scheduled_write(self) -> None:
        if self._cancel_pending is not None:
            self._cancel_pending()
            self._cancel_pending = None
