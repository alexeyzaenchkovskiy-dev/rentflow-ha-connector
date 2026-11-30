"""RentFlow connector: publish electricity meter readings to RentFlow over MQTT."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from .coordinator import RentFlowPublisher

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up RentFlow from a config entry."""
    publisher = RentFlowPublisher(hass, entry)
    try:
        await publisher.async_start()
    except Exception as err:  # noqa: BLE001 - e.g. TLS context or paho setup failure
        await publisher.async_stop()
        raise ConfigEntryNotReady(f"Cannot start MQTT client: {err}") from err
    entry.runtime_data = publisher

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        publisher: RentFlowPublisher = entry.runtime_data
        await publisher.async_stop()
    return unload_ok


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when options (or reconfigured data) change."""
    await hass.config_entries.async_reload(entry.entry_id)
