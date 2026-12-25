"""Devices of components removed from the configuration can be deleted by hand."""
from __future__ import annotations

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.helpers import device_registry as dr  # noqa: E402
from homeassistant.helpers import entity_registry as er  # noqa: E402

from .test_setup import (  # noqa: E402, F401  (fixtures are used by name)
    CID,
    DOMAIN,
    _custom_integrations,
    _entry,
    _no_web_page,
    _setup,
    central,
)


def _device(hass: HomeAssistant, entry, ident: str) -> dr.DeviceEntry | None:
    for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id):
        if (DOMAIN, ident) in device.identifiers:
            return device
    return None


async def test_removed_component_device_is_kept_until_deleted(hass: HomeAssistant, central) -> None:
    """Setup never deletes devices by itself; the user can."""
    entry = _entry(central.port)
    entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    # Left over from an earlier configuration: a device with an entity.
    old = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{CID}_28_15")}, name="Old input"
    )
    old_entity = ent_reg.async_get_or_create(
        "binary_sensor", DOMAIN, f"teletask_{CID}_28_15", device_id=old.id, config_entry=entry
    )

    await _setup(hass, entry)

    assert dev_reg.async_get(old.id) is not None
    assert ent_reg.async_get(old_entity.entity_id) is not None
    # Configured components and the central itself stay.
    assert _device(hass, entry, f"{CID}_52_4") is not None
    assert _device(hass, entry, CID) is not None


async def test_only_unconfigured_devices_can_be_deleted(hass: HomeAssistant, central) -> None:
    from custom_components.teletask import async_remove_config_entry_device

    entry = _entry(central.port)
    await _setup(hass, entry)
    dev_reg = dr.async_get(hass)
    configured = _device(hass, entry, f"{CID}_52_4")
    central_dev = _device(hass, entry, CID)
    stale = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{CID}_52_15")}, name="Gone"
    )

    assert await async_remove_config_entry_device(hass, entry, stale) is True
    assert await async_remove_config_entry_device(hass, entry, configured) is False
    assert await async_remove_config_entry_device(hass, entry, central_dev) is False
