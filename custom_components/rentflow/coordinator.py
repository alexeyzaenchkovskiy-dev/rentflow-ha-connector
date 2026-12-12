"""Periodic publish cycle, zone state tracking and repair issues."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .client import RentFlowMqttClient
from .const import (
    CONF_CLIENT_ID,
    CONF_HOST,
    CONF_INCLUDE_TIMESTAMP,
    CONF_INTERVAL,
    CONF_NIGHT_END,
    CONF_NIGHT_START,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_TOPIC_PREFIX,
    CONF_USE_TLS,
    CONF_USERNAME,
    CONF_ZONES,
    DEFAULT_INCLUDE_TIMESTAMP,
    DEFAULT_INTERVAL,
    DEFAULT_PORT,
    DEFAULT_USE_TLS,
    DOMAIN,
    ISSUE_SOURCE_UNKNOWN,
    UNMATCHED_ISSUE_AFTER,
    ZONE_ID,
    ZONE_METER_TYPES,
    ZONE_METERS,
    ZONE_NAME,
    ZONE_SOURCE_ENTITY,
    ZONE_STATES,
    signal_update,
)
from .core import (
    DEFAULT_NIGHT_END,
    DEFAULT_NIGHT_START,
    CyclePlan,
    ZoneInput,
    build_topic,
    energy_to_kwh,
    is_night_time,
    parse_energy,
    plan_cycle,
    validate_hardware_id,
)

_LOGGER = logging.getLogger(__name__)

_MISSING_STATE_TEXT = "—"


def issue_id_for_zone(entry_id: str, zone_id: str) -> str:
    """Repair issue id for a zone whose power source is unknown."""
    return f"{ISSUE_SOURCE_UNKNOWN}_{entry_id}_{zone_id}"


class RentFlowPublisher:
    """Owns the MQTT client and publishes one message per meter per cycle."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        data = entry.data
        options = entry.options
        self.hass = hass
        self.entry = entry
        self.host: str = data[CONF_HOST]
        self.port: int = int(data.get(CONF_PORT, DEFAULT_PORT))
        self.topic_prefix: str = data.get(CONF_TOPIC_PREFIX) or ""
        self.interval: int = int(options.get(CONF_INTERVAL, DEFAULT_INTERVAL))
        self.include_timestamp: bool = bool(
            options.get(CONF_INCLUDE_TIMESTAMP, DEFAULT_INCLUDE_TIMESTAMP)
        )
        self.zones: List[Dict[str, Any]] = list(options.get(CONF_ZONES, []))
        self.night_start: str = options.get(CONF_NIGHT_START) or DEFAULT_NIGHT_START
        self.night_end: str = options.get(CONF_NIGHT_END) or DEFAULT_NIGHT_END

        self.client = RentFlowMqttClient(
            host=self.host,
            port=self.port,
            use_tls=bool(data.get(CONF_USE_TLS, DEFAULT_USE_TLS)),
            username=data[CONF_USERNAME],
            password=data.get(CONF_PASSWORD, ""),
            client_id=data[CONF_CLIENT_ID],
            loop=hass.loop,
            on_connection_change=self._async_connection_changed,
        )

        # Status read by the sensor platform.
        self.connected = False
        self.last_publish: Optional[datetime] = None
        self.messages_last_cycle: Optional[int] = None
        self.zone_sources: Dict[str, Optional[str]] = {}
        self.zone_source_states: Dict[str, Optional[str]] = {}

        self._unmatched_since: Dict[str, datetime] = {}
        self._open_issues: Dict[str, str] = {}
        self._warned_hardware_ids: Set[Tuple[str, str]] = set()
        self._warned_units: Set[str] = set()
        self._last_disconnect_reason: Optional[str] = None
        self._unsub_interval: Optional[CALLBACK_TYPE] = None
        self._unsub_stop: Optional[CALLBACK_TYPE] = None
        self._stopped = False

    @property
    def signal(self) -> str:
        return signal_update(self.entry.entry_id)

    async def async_start(self) -> None:
        """Start the MQTT client and the publish timer."""
        await self.hass.async_add_executor_job(self.client.start)
        self._unsub_interval = async_track_time_interval(
            self.hass,
            self._async_cycle,
            timedelta(seconds=self.interval),
            name=f"RentFlow publish ({self.host})",
            cancel_on_shutdown=True,
        )
        self._unsub_stop = self.hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, self._async_handle_ha_stop
        )

    async def async_stop(self) -> None:
        """Stop publishing, disconnect and remove this entry's repair issues."""
        self._stopped = True
        if self._unsub_interval is not None:
            self._unsub_interval()
            self._unsub_interval = None
        if self._unsub_stop is not None:
            self._unsub_stop()
            self._unsub_stop = None
        await self.hass.async_add_executor_job(self.client.stop)
        self._delete_all_issues()

    async def _async_handle_ha_stop(self, _event: Event) -> None:
        self._unsub_stop = None
        self._stopped = True
        if self._unsub_interval is not None:
            self._unsub_interval()
            self._unsub_interval = None
        await self.hass.async_add_executor_job(self.client.stop)

    @callback
    def _async_connection_changed(self, connected: bool, reason: Optional[str]) -> None:
        """Handle a connection change reported by the paho thread."""
        if self._stopped:
            return
        if connected:
            if not self.connected:
                _LOGGER.info("Connected to RentFlow broker %s:%s", self.host, self.port)
            self._last_disconnect_reason = None
        elif self.connected:
            _LOGGER.warning(
                "Disconnected from RentFlow broker %s:%s (%s); reconnecting",
                self.host,
                self.port,
                reason,
            )
            self._last_disconnect_reason = reason
        elif reason != self._last_disconnect_reason:
            _LOGGER.warning(
                "Cannot connect to RentFlow broker %s:%s (%s); retrying",
                self.host,
                self.port,
                reason,
            )
            self._last_disconnect_reason = reason
        if connected != self.connected:
            self.connected = connected
            async_dispatcher_send(self.hass, self.signal)

    def _resolve_hardware_id(
        self,
        entity_id: str,
        ent_reg: er.EntityRegistry,
        dev_reg: dr.DeviceRegistry,
    ) -> Optional[str]:
        """Device name -> entity original_name -> object_id; None if invalid."""
        hardware_id: Optional[str] = None
        reg_entry = ent_reg.async_get(entity_id)
        if reg_entry is not None:
            device = (
                dev_reg.async_get(reg_entry.device_id) if reg_entry.device_id else None
            )
            if device is not None and device.name:
                hardware_id = device.name
            elif reg_entry.original_name:
                hardware_id = reg_entry.original_name
        if not hardware_id:
            hardware_id = entity_id.split(".", 1)[-1]
        if validate_hardware_id(hardware_id):
            return hardware_id
        key = (entity_id, hardware_id)
        if key not in self._warned_hardware_ids:
            self._warned_hardware_ids.add(key)
            _LOGGER.warning(
                "Meter %s is skipped: its hardware id %r is empty, longer than 128 "
                "characters or contains '/', '+', '#' or NUL. Rename the device",
                entity_id,
                hardware_id,
            )
        return None

    @callback
    def _async_cycle(self, _now: Optional[datetime] = None) -> None:
        """Run one publish cycle."""
        if self._stopped:
            return
        ent_reg = er.async_get(self.hass)
        dev_reg = dr.async_get(self.hass)
        inputs: List[ZoneInput] = []
        for zone in self.zones:
            source_entity = zone.get(ZONE_SOURCE_ENTITY)
            source = self.hass.states.get(source_entity) if source_entity else None
            meter_types: Dict[str, str] = zone.get(ZONE_METER_TYPES) or {}
            meters: List[Tuple[str, Optional[float], Optional[str]]] = []
            for entity_id in zone.get(ZONE_METERS, []):
                hardware_id = self._resolve_hardware_id(entity_id, ent_reg, dev_reg)
                if hardware_id is None:
                    continue
                state = self.hass.states.get(entity_id)
                energy: Optional[float] = None
                if state is not None:
                    unit = state.attributes.get("unit_of_measurement")
                    energy = energy_to_kwh(state.state, unit)
                    if (
                        energy is None
                        and parse_energy(state.state) is not None
                        and entity_id not in self._warned_units
                    ):
                        self._warned_units.add(entity_id)
                        _LOGGER.warning(
                            "Meter %s is skipped: unit %r is not Wh, kWh or MWh",
                            entity_id,
                            unit,
                        )
                meters.append((hardware_id, energy, meter_types.get(entity_id)))
            inputs.append(
                ZoneInput(
                    name=zone[ZONE_NAME],
                    source_state=source.state if source is not None else None,
                    mapping=zone.get(ZONE_STATES, {}),
                    meters=meters,
                    zone_id=zone[ZONE_ID],
                )
            )

        now = dt_util.utcnow()
        is_night = is_night_time(dt_util.now(), self.night_start, self.night_end)
        plan = plan_cycle(
            inputs, now if self.include_timestamp else None, is_night=is_night
        )
        self._async_track_zones(plan, now)

        sent = 0
        if self.client.connected:
            for payload in plan.payloads:
                topic = build_topic(self.topic_prefix, payload["hardware_id"])
                if self.client.publish(topic, json.dumps(payload)):
                    sent += 1
                else:
                    _LOGGER.debug("Publish to %s was not queued", topic)
            if sent:
                self.last_publish = now
        elif plan.payloads:
            _LOGGER.debug(
                "Not connected to the broker; skipping cycle (%d messages)",
                len(plan.payloads),
            )
        self.messages_last_cycle = sent

        for skipped in plan.skipped:
            _LOGGER.debug(
                "Zone %s: meter %s skipped (%s, energy state %r)",
                skipped.zone,
                skipped.hardware_id,
                skipped.reason,
                skipped.energy_state,
            )
        async_dispatcher_send(self.hass, self.signal)

    @callback
    def _async_track_zones(self, plan: CyclePlan, now: datetime) -> None:
        """Remember each zone's source and raise/clear repair issues."""
        zones_by_id = {zone[ZONE_ID]: zone for zone in self.zones}
        for result in plan.zones:
            zone_id = result.zone_id
            self.zone_sources[zone_id] = result.power_source
            self.zone_source_states[zone_id] = result.source_state
            # A zone whose meters do not depend on the source (one-zone and
            # private two-zone) is never a problem.
            if result.power_source is not None or not result.needs_source:
                self._unmatched_since.pop(zone_id, None)
                if self._open_issues.pop(zone_id, None) is not None:
                    ir.async_delete_issue(
                        self.hass, DOMAIN, issue_id_for_zone(self.entry.entry_id, zone_id)
                    )
                    _LOGGER.info(
                        "Zone %s: power source is %s again",
                        result.name,
                        result.power_source or "not needed",
                    )
                continue

            since = self._unmatched_since.setdefault(zone_id, now)
            if now - since < UNMATCHED_ISSUE_AFTER:
                continue
            state_text = (
                result.source_state
                if result.source_state is not None
                else _MISSING_STATE_TEXT
            )
            if self._open_issues.get(zone_id) == state_text:
                continue
            if zone_id not in self._open_issues:
                _LOGGER.warning(
                    "Zone %s: state %r of %s matches no power source for %s; "
                    "commercial two- and three-zone meters of this zone are not sent",
                    result.name,
                    result.source_state,
                    zones_by_id.get(zone_id, {}).get(ZONE_SOURCE_ENTITY),
                    now - since,
                )
            self._open_issues[zone_id] = state_text
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id_for_zone(self.entry.entry_id, zone_id),
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_SOURCE_UNKNOWN,
                translation_placeholders={
                    "zone": result.name,
                    "entity": str(zones_by_id.get(zone_id, {}).get(ZONE_SOURCE_ENTITY, "")),
                    "state": state_text,
                },
            )

    @callback
    def _delete_all_issues(self) -> None:
        zone_ids = {zone[ZONE_ID] for zone in self.zones} | set(self._open_issues)
        for zone_id in zone_ids:
            ir.async_delete_issue(
                self.hass, DOMAIN, issue_id_for_zone(self.entry.entry_id, zone_id)
            )
        self._open_issues.clear()
        self._unmatched_since.clear()
