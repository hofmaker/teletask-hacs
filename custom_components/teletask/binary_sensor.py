"""Teletask binary sensor platform — digital inputs and conditions."""
from __future__ import annotations

import logging

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later

from .client import FunctionCode
from .const import DOMAIN
from .entity import TeletaskCentralStatusEntity, TeletaskEntity
from .hub import TeletaskHub

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    hub: TeletaskHub = hass.data[DOMAIN][entry.entry_id]
    entities: list[BinarySensorEntity] = [TeletaskCentralConnectionSensor(hub)]

    for comp in hub.get_components_by_function(FunctionCode.INPUT):
        entities.append(TeletaskInputBinarySensor(hub, comp))

    for comp in hub.get_components_by_function(FunctionCode.COND):
        entities.append(TeletaskConditionBinarySensor(hub, comp))

    # DoIP digital inputs (HIGH = on), e.g. door and window contacts. Like a
    # read-only flag they accept "device_class" and "invert".
    for comp in hub.get_components_by_function(FunctionCode.DIGITALINPUT):
        entities.append(TeletaskFlagBinarySensor(hub, comp))

    # FLAG with hatype "binary_sensor": read-only, e.g. a door or window
    # contact the central keeps in a flag. Can't be switched from HA.
    for comp in hub.get_components_by_function(FunctionCode.FLAG):
        if comp.get("ha_type") == "binary_sensor":
            entities.append(TeletaskFlagBinarySensor(hub, comp))

    async_add_entities(entities)


class TeletaskInputBinarySensor(TeletaskEntity, BinarySensorEntity):
    """A push button on a Teletask interface (FNC_TPKEY).

    On while the button is held (long press). A short press has no release
    report, so it shows as on for SHORT_PRESS_SECONDS. Each press is also an
    event on the matching event entity.
    """

    SHORT_PRESS_SECONDS = 1.0

    _cancel_release = None

    @property
    def is_on(self) -> bool:
        return self._state_dict.get("state") in ("CLOSED", "SHORT_PRESS")

    @property
    def extra_state_attributes(self) -> dict:
        return {"raw_state": self._state_dict.get("state")}

    @callback
    def _handle_state_update(self, state: dict) -> None:
        if self._cancel_release is not None:
            self._cancel_release()
            self._cancel_release = None
        super()._handle_state_update(state)
        if state.get("state") == "SHORT_PRESS":
            self._cancel_release = async_call_later(
                self.hass, self.SHORT_PRESS_SECONDS, self._release
            )

    async def async_will_remove_from_hass(self) -> None:
        if self._cancel_release is not None:
            self._cancel_release()
            self._cancel_release = None

    @callback
    def _release(self, _now) -> None:
        self._cancel_release = None
        self._state_dict = {**self._state_dict, "state": "OPEN"}
        self.async_write_ha_state()


class TeletaskConditionBinarySensor(TeletaskEntity, BinarySensorEntity):
    """A Teletask condition, or a DoIP digital input (HIGH = on)."""

    @property
    def is_on(self) -> bool:
        return self._state_dict.get("state") == "ON"


class TeletaskFlagBinarySensor(TeletaskEntity, BinarySensorEntity):
    """A read-only on/off contact: a flag with hatype binary_sensor, or a
    DoIP digital input (e.g. a door or window contact).

    config.json: optional "device_class" (door,
    window, opening, garage_door, lock, safety, ...) and "invert": true when
    the input is ON for closed instead of open.
    """

    def __init__(self, hub, component: dict) -> None:
        super().__init__(hub, component)
        config = component.get("config", {})
        self._invert = config.get("invert") is True or str(config.get("invert")).lower() == "true"
        device_class = config.get("device_class")
        if device_class:
            try:
                self._attr_device_class = BinarySensorDeviceClass(str(device_class).lower())
            except ValueError:
                _LOGGER.warning(
                    "Flag %s: unknown device_class %r ignored",
                    component.get("number"), device_class,
                )

    @property
    def is_on(self) -> bool | None:
        state = self._state_dict.get("state")
        if state not in ("ON", "OFF"):
            return None
        return (state == "ON") != self._invert


class TeletaskCentralConnectionSensor(TeletaskCentralStatusEntity, BinarySensorEntity):
    """Whether the TCP control connection to the central is up.

    This is the connection that switches outputs and receives state changes,
    separate from the support web page behind the Clock/Project sensors.
    """

    _key = "connection"
    _attr_name = "Connection"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    _written: bool | None = None

    @property
    def is_on(self) -> bool:
        return self._hub.connected

    @property
    def extra_state_attributes(self) -> dict:
        return {"host": self._hub.host, "port": self._hub.port}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # The platform writes the initial state right after this returns.
        self._written = self._hub.connected

    @callback
    def _handle_status(self) -> None:
        # The status signal also fires on every event; only write on a change.
        if self._hub.connected != self._written:
            self._written = self._hub.connected
            self.async_write_ha_state()
