"""Status sensors for the RentFlow connector."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, Platform, UnitOfEnergy
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import (
    CONNECTION_CONNECTED,
    CONNECTION_DISCONNECTED,
    DOMAIN,
    ZONE_ID,
    ZONE_NAME,
    ZONE_SOURCE_ENTITY,
    ZONE_SOURCE_UNKNOWN,
)
from .coordinator import RentFlowPublisher
from .core import SOURCES


def _zone_unique_id(entry_id: str, zone_id: str) -> str:
    return f"{entry_id}_zone_{zone_id}"


def _meter_zone_unique_id(entry_id: str, entity_id: str, tariff_zone: str) -> str:
    return f"{entry_id}_meter_{entity_id}_{tariff_zone.lower()}"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the status sensors."""
    publisher: RentFlowPublisher = entry.runtime_data

    # Drop registry entries of zones that were removed in the options flow.
    ent_reg = er.async_get(hass)
    # Groups without an inverter have no power source to show.
    source_zones = [zone for zone in publisher.zones if zone.get(ZONE_SOURCE_ENTITY)]
    wanted = {_zone_unique_id(entry.entry_id, zone[ZONE_ID]) for zone in source_zones}
    wanted |= {
        _meter_zone_unique_id(entry.entry_id, entity_id, tariff_zone)
        for entity_id, tariff_zones in publisher.counted.items()
        for tariff_zone in (*tariff_zones, "total")
    }
    prefixes = (
        _zone_unique_id(entry.entry_id, ""),
        _meter_zone_unique_id(entry.entry_id, "", "")[:-1],
    )
    for reg_entry in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        if (
            reg_entry.domain == Platform.SENSOR
            and reg_entry.unique_id.startswith(prefixes)
            and reg_entry.unique_id not in wanted
        ):
            ent_reg.async_remove(reg_entry.entity_id)

    entities: List[SensorEntity] = [
        RentFlowConnectionSensor(publisher),
        RentFlowLastPublishSensor(publisher),
        RentFlowMessagesSensor(publisher),
    ]
    entities.extend(RentFlowZoneSourceSensor(publisher, zone) for zone in source_zones)
    for entity_id, tariff_zones in publisher.counted.items():
        state = hass.states.get(entity_id)
        label = (state.attributes.get("friendly_name") if state else None) or entity_id
        entities.extend(
            RentFlowMeterZoneSensor(publisher, entity_id, label, tariff_zone)
            for tariff_zone in tariff_zones
        )
        entities.append(RentFlowMeterZoneSensor(publisher, entity_id, label, None))
    async_add_entities(entities)


class RentFlowSensor(SensorEntity):
    """Base class: one service device per config entry, pushed updates."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, publisher: RentFlowPublisher, key: str) -> None:
        self._publisher = publisher
        entry_id = publisher.entry.entry_id
        self._attr_unique_id = f"{entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry_id)},
            name=f"RentFlow Connector ({publisher.host})",
            manufacturer="RentFlow",
            model="Home Assistant connector",
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(self.hass, self._publisher.signal, self._handle_update)
        )

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()


class RentFlowConnectionSensor(RentFlowSensor):
    """Broker connection state."""

    _attr_translation_key = "connection"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [CONNECTION_CONNECTED, CONNECTION_DISCONNECTED]
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, publisher: RentFlowPublisher) -> None:
        super().__init__(publisher, "connection")

    @property
    def native_value(self) -> str:
        return CONNECTION_CONNECTED if self._publisher.connected else CONNECTION_DISCONNECTED


class RentFlowLastPublishSensor(RentFlowSensor):
    """Time of the last cycle that published at least one message."""

    _attr_translation_key = "last_publish"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, publisher: RentFlowPublisher) -> None:
        super().__init__(publisher, "last_publish")

    @property
    def native_value(self) -> Optional[datetime]:
        return self._publisher.last_publish


class RentFlowMessagesSensor(RentFlowSensor):
    """Number of messages published in the last cycle."""

    _attr_translation_key = "messages_last_cycle"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, publisher: RentFlowPublisher) -> None:
        super().__init__(publisher, "messages_last_cycle")

    @property
    def native_value(self) -> Optional[int]:
        return self._publisher.messages_last_cycle


class RentFlowZoneSourceSensor(RentFlowSensor):
    """Power source of one zone as resolved in the last cycle."""

    _attr_translation_key = "zone_source"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [*SOURCES, ZONE_SOURCE_UNKNOWN]

    def __init__(self, publisher: RentFlowPublisher, zone: Dict[str, Any]) -> None:
        super().__init__(publisher, f"zone_{zone[ZONE_ID]}")
        self._zone_id: str = zone[ZONE_ID]
        self._source_entity: str = zone[ZONE_SOURCE_ENTITY]
        self._attr_translation_placeholders = {"zone_name": zone[ZONE_NAME]}

    @property
    def native_value(self) -> Optional[str]:
        if self._zone_id not in self._publisher.zone_sources:
            return None  # no cycle has run yet
        return self._publisher.zone_sources[self._zone_id] or ZONE_SOURCE_UNKNOWN

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        return {
            "source_entity": self._source_entity,
            "source_state": self._publisher.zone_source_states.get(self._zone_id),
        }


def _next_month_start(now: datetime) -> datetime:
    first = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return (first + timedelta(days=32)).replace(day=1)


class RentFlowMeterZoneSensor(RentFlowSensor):
    """Energy a meter used this month, in one tariff zone or in total.

    Counted by the connector for use in Home Assistant only (like a monthly
    utility meter with tariffs); RentFlow gets the raw cumulative reading and
    splits the zones itself. ``tariff_zone=None`` is the meter's total.
    """

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 2

    def __init__(
        self,
        publisher: RentFlowPublisher,
        entity_id: str,
        label: str,
        tariff_zone: Optional[str],
    ) -> None:
        key = tariff_zone.lower() if tariff_zone else "total"
        super().__init__(publisher, f"meter_{entity_id}_{key}")
        self._meter = entity_id
        self._tariff_zone = tariff_zone
        self._attr_translation_key = "meter_zone" if tariff_zone else "meter_total"
        self._attr_translation_placeholders = {"meter": label, "zone": tariff_zone or ""}

    def _pick(self, values: Optional[Dict[str, float]]) -> float:
        values = values or {}
        if self._tariff_zone is None:
            return round(sum(float(v) for v in values.values()), 6)
        return float(values.get(self._tariff_zone, 0.0))

    @property
    def native_value(self) -> Optional[float]:
        account = self._publisher.accounts.get(self._meter) or {}
        if account.get("last") is None:
            return None  # no valid reading seen yet
        return self._pick(account.get("totals"))

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        account = self._publisher.accounts.get(self._meter) or {}
        now = dt_util.now()
        attrs: Dict[str, Any] = {
            "meter_entity": self._meter,
            "last_period": self._pick(account.get("last_period")),
            "next_reset": _next_month_start(now).isoformat(),
        }
        if self._tariff_zone is not None:
            attrs["tariff"] = self._tariff_zone
            current = self._publisher.current_zones.get(self._meter)
            attrs["status"] = "collecting" if current == self._tariff_zone else "paused"
        return attrs
