"""Constants for the RentFlow connector."""

from __future__ import annotations

from datetime import timedelta

DOMAIN = "rentflow"

# Config entry data
CONF_HOST = "host"
CONF_PORT = "port"
CONF_USE_TLS = "use_tls"
CONF_USERNAME = "username"
CONF_PASSWORD = "password"
CONF_CLIENT_ID = "client_id"
CONF_TOPIC_PREFIX = "topic_prefix"

DEFAULT_PORT = 8883
DEFAULT_USE_TLS = True

# Config entry options
CONF_INTERVAL = "interval"
CONF_INCLUDE_TIMESTAMP = "include_timestamp"
CONF_ZONES = "zones"
CONF_NIGHT_START = "night_start"
CONF_NIGHT_END = "night_end"

DEFAULT_INTERVAL = 60
MIN_INTERVAL = 15
MAX_INTERVAL = 3600
DEFAULT_INCLUDE_TIMESTAMP = False

# Zone keys (inside options[CONF_ZONES])
ZONE_ID = "id"
ZONE_NAME = "name"
ZONE_SOURCE_ENTITY = "source_entity"
ZONE_STATES = "states"
ZONE_METERS = "meters"
# {meter entity_id: metering type}, see core.METER_TYPES
ZONE_METER_TYPES = "meter_types"
# core.SOURCE_KINDS; a zone without it is "manual" (0.1.0 configs)
ZONE_SOURCE_KIND = "source_kind"
ZONE_HAS_GENERATOR = "has_generator"

# Zone form fields
FIELD_GRID_STATES = "grid_states"
FIELD_GENERATOR_STATES = "generator_states"
FIELD_BATTERY_STATES = "battery_states"
FIELD_ZONE = "zone"
FIELD_INVERTER = "inverter"
FIELD_ALL_METERS = "all_meters"

# MQTT
MQTT_QOS = 1
MQTT_RETAIN = False
MQTT_KEEPALIVE = 60
CONNECT_TIMEOUT = 10
RECONNECT_MIN_DELAY = 1
RECONNECT_MAX_DELAY = 120

# Repairs
ISSUE_SOURCE_UNKNOWN = "source_unknown"
UNMATCHED_ISSUE_AFTER = timedelta(minutes=10)

# Status entities
CONNECTION_CONNECTED = "connected"
CONNECTION_DISCONNECTED = "disconnected"
ZONE_SOURCE_UNKNOWN = "unknown"


def signal_update(entry_id: str) -> str:
    """Dispatcher signal fired after every cycle or connection change."""
    return f"{DOMAIN}_{entry_id}_update"
