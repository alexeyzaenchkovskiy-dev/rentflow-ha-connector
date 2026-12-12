"""Pure logic for the RentFlow connector.

This module must not import Home Assistant or paho-mqtt: it is unit-tested on
plain Python 3.9 and only deals with strings, numbers and dictionaries.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

SOURCE_GRID = "GRID"
SOURCE_GENERATOR = "GENERATOR"
SOURCE_BATTERY = "BATTERY"
SOURCES = (SOURCE_GRID, SOURCE_GENERATOR, SOURCE_BATTERY)

# Values sent as ``power_source``. They depend on the meter's metering type.
PAYLOAD_GRID = "GRID"
PAYLOAD_DAY = "DAY"
PAYLOAD_NIGHT = "NIGHT"
PAYLOAD_BATTERY = "BATTERY"
PAYLOAD_GENERATOR = "GENERATOR"
# GRID / GENERATOR / BATTERY are RentFlow's own names. DAY / NIGHT (private
# two-zone) are not in RentFlow's list yet and still need their confirmation.
PAYLOAD_SOURCES = (
    PAYLOAD_GRID,
    PAYLOAD_DAY,
    PAYLOAD_NIGHT,
    PAYLOAD_BATTERY,
    PAYLOAD_GENERATOR,
)

# Metering type of a meter: commercial or private, and the number of tariff
# zones. Stored as one string per meter.
METER_PRIVATE_1 = "private_1"
METER_PRIVATE_2 = "private_2"
METER_COMMERCIAL_1 = "commercial_1"
METER_COMMERCIAL_2 = "commercial_2"
METER_COMMERCIAL_3 = "commercial_3"
METER_TYPES = (
    METER_PRIVATE_1,
    METER_PRIVATE_2,
    METER_COMMERCIAL_1,
    METER_COMMERCIAL_2,
    METER_COMMERCIAL_3,
)
# Used for a meter that has no metering type saved yet.
DEFAULT_METER_TYPE = METER_COMMERCIAL_3

# Detected power source -> value sent, for meters that depend on the source.
_SOURCE_PAYLOADS = {
    METER_COMMERCIAL_2: {
        SOURCE_GRID: PAYLOAD_GRID,
        SOURCE_BATTERY: PAYLOAD_BATTERY,
        # Commercial two-zone is used on sites without a generator. Should the
        # source still report a generator, count it as not-grid power.
        SOURCE_GENERATOR: PAYLOAD_BATTERY,
    },
    METER_COMMERCIAL_3: {
        SOURCE_GRID: PAYLOAD_GRID,
        SOURCE_BATTERY: PAYLOAD_BATTERY,
        SOURCE_GENERATOR: PAYLOAD_GENERATOR,
    },
}

# Where a group's power source comes from.
SOURCE_KIND_SOLARMAN = "solarman"  # local Solarman integration (main case)
SOURCE_KIND_DEYECLOUD = "deyecloud"  # Deye Cloud integration (exception)
SOURCE_KIND_MANUAL = "manual"  # any entity, states typed by the user
SOURCE_KIND_NONE = "none"  # no inverter: only source-independent types
SOURCE_KINDS = (
    SOURCE_KIND_SOLARMAN,
    SOURCE_KIND_DEYECLOUD,
    SOURCE_KIND_MANUAL,
    SOURCE_KIND_NONE,
)

# States of the auto-detected status entities, per integration.
KNOWN_SOURCE_STATES: Dict[str, Dict[str, List[str]]] = {
    # Solarman "Device Relay" (Deye hybrid inverters). The relay state names
    # what is connected: the inverter alone means off-grid (batteries).
    SOURCE_KIND_SOLARMAN: {
        SOURCE_GRID: ["Grid", "Inverter-Grid"],
        SOURCE_GENERATOR: ["Generator", "Inverter-Gen"],
        SOURCE_BATTERY: ["Inverter"],
    },
    # Deye Cloud "STSGridConnectionStatus".
    SOURCE_KIND_DEYECLOUD: {
        SOURCE_GRID: ["Grid-Tied (Utility Grid)"],
        SOURCE_GENERATOR: ["Grid-Tied (Generator)"],
        SOURCE_BATTERY: ["Off-Grid"],
    },
}


def allowed_meter_types(has_source: bool, has_generator: bool) -> List[str]:
    """Metering types that make sense for a group's equipment.

    Without an inverter only source-independent types are offered. A site
    without a generator gets commercial two-zone (GRID / BATTERY); a site with a
    generator gets commercial three-zone (GRID / BATTERY / GENERATOR) instead.
    """
    types = [METER_PRIVATE_1, METER_PRIVATE_2, METER_COMMERCIAL_1]
    if has_source:
        types.append(METER_COMMERCIAL_3 if has_generator else METER_COMMERCIAL_2)
    return types


DEFAULT_NIGHT_START = "23:00:00"
DEFAULT_NIGHT_END = "07:00:00"

# Home Assistant states that never carry information about the power source.
# They never match a mapping, even if a user typed them in.
UNMATCHABLE_STATES = ("unavailable", "unknown")

MAX_HARDWARE_ID_LENGTH = 128
_FORBIDDEN_HARDWARE_ID_CHARS = ("/", "+", "#", "\x00")

SKIP_INVALID_HARDWARE_ID = "invalid_hardware_id"
SKIP_DUPLICATE = "duplicate"
SKIP_NO_SOURCE = "no_source"
SKIP_INVALID_ENERGY = "invalid_energy"


def normalize_state(state: Any) -> str:
    """Normalise a state string for comparison (strip + casefold)."""
    return str(state).strip().casefold()


def map_source(
    state: Optional[str], mapping: Mapping[str, Sequence[str]]
) -> Optional[str]:
    """Return the power source whose mapped states contain ``state``.

    Comparison ignores surrounding whitespace and letter case. Returns None
    when the state is None, empty, unavailable/unknown or matches nothing.
    """
    if state is None:
        return None
    key = normalize_state(state)
    if not key or key in UNMATCHABLE_STATES:
        return None
    for source in SOURCES:
        for candidate in mapping.get(source) or ():
            if candidate is None:
                continue
            if normalize_state(candidate) == key:
                return source
    return None


def find_overlaps(mapping: Mapping[str, Sequence[str]]) -> List[str]:
    """Return state strings that are mapped to more than one source.

    Comparison is the same as in :func:`map_source`. Each overlapping state is
    reported once, in the (stripped) spelling it was first seen with.
    """
    seen: Dict[str, Tuple[str, str]] = {}
    overlaps: List[str] = []
    reported = set()
    for source in SOURCES:
        for candidate in mapping.get(source) or ():
            if candidate is None:
                continue
            key = normalize_state(candidate)
            if not key:
                continue
            if key not in seen:
                seen[key] = (source, str(candidate).strip())
                continue
            first_source, spelling = seen[key]
            if first_source != source and key not in reported:
                reported.add(key)
                overlaps.append(spelling)
    return overlaps


def meter_needs_source(meter_type: Any) -> bool:
    """True when the value sent for this metering type depends on the source."""
    return normalize_meter_type(meter_type) in _SOURCE_PAYLOADS


def normalize_meter_type(meter_type: Any) -> str:
    """Return a known metering type; unknown or missing -> the default."""
    return meter_type if meter_type in METER_TYPES else DEFAULT_METER_TYPE


def resolve_power_source(
    meter_type: Any, source: Optional[str], is_night: bool
) -> Optional[str]:
    """Return the ``power_source`` value to send for one meter.

    - any one-zone meter: always GRID;
    - private two-zone: NIGHT during the night hours, otherwise DAY;
    - commercial two-zone: GRID on the grid, BATTERY on batteries or generator;
    - commercial three-zone: GRID / BATTERY / GENERATOR.

    Returns None when the value depends on the detected source and the source
    is not known: the meter must then be skipped.
    """
    meter_type = normalize_meter_type(meter_type)
    if meter_type in (METER_PRIVATE_1, METER_COMMERCIAL_1):
        return PAYLOAD_GRID
    if meter_type == METER_PRIVATE_2:
        return PAYLOAD_NIGHT if is_night else PAYLOAD_DAY
    if source is None:
        return None
    return _SOURCE_PAYLOADS[meter_type].get(source)


def parse_time_of_day(value: Any) -> Optional[int]:
    """Parse ``HH:MM`` or ``HH:MM:SS`` into seconds since midnight."""
    if not isinstance(value, str):
        return None
    parts = value.strip().split(":")
    if len(parts) not in (2, 3):
        return None
    try:
        numbers = [int(part) for part in parts]
    except ValueError:
        return None
    if len(numbers) == 2:
        numbers.append(0)
    hours, minutes, seconds = numbers
    if not (0 <= hours < 24 and 0 <= minutes < 60 and 0 <= seconds < 60):
        return None
    return hours * 3600 + minutes * 60 + seconds


def is_night_time(local_time: Any, night_start: Any, night_end: Any) -> bool:
    """True when ``local_time`` (a datetime or time) falls in the night hours.

    The night starts at ``night_start`` (inclusive) and ends at ``night_end``
    (exclusive) and may cross midnight. Invalid settings fall back to the
    defaults 23:00-07:00; equal start and end mean there is no night.
    """
    start = parse_time_of_day(night_start)
    end = parse_time_of_day(night_end)
    if start is None or end is None:
        start = parse_time_of_day(DEFAULT_NIGHT_START)
        end = parse_time_of_day(DEFAULT_NIGHT_END)
    now = local_time.hour * 3600 + local_time.minute * 60 + local_time.second
    if start == end:
        return False
    if start < end:
        return start <= now < end
    return now >= start or now < end


def parse_energy(state: Any) -> Optional[float]:
    """Parse a cumulative energy reading.

    Returns a float only when the state is a finite number >= 0, otherwise
    None. Callers must skip the meter on None and never substitute a value.
    """
    if state is None or isinstance(state, bool):
        return None
    if isinstance(state, (int, float)):
        value = float(state)
    else:
        text = str(state).strip()
        if not text:
            return None
        try:
            value = float(text)
        except (TypeError, ValueError):
            return None
    if not math.isfinite(value) or value < 0:
        return None
    # Normalise -0.0 to 0.0.
    return value + 0.0


# Multipliers to kWh for the energy units a meter may report.
_KWH_FACTORS = {"wh": 0.001, "kwh": 1.0, "mwh": 1000.0}


def energy_to_kwh(state: Any, unit: Any) -> Optional[float]:
    """Parse an energy state and convert it to kWh.

    Returns None when the state is not a valid reading or the unit is not one
    of Wh, kWh or MWh (case-insensitive): an unknown unit is never guessed,
    because the receiver bills on this cumulative value.
    """
    if not isinstance(unit, str):
        return None
    factor = _KWH_FACTORS.get(unit.strip().casefold())
    if factor is None:
        return None
    value = parse_energy(state)
    if value is None:
        return None
    return round(value * factor, 6)


def validate_hardware_id(hid: Any) -> bool:
    """Return True when ``hid`` can be used as a hardware id and topic level."""
    if not isinstance(hid, str):
        return False
    if not hid.strip():
        return False
    if len(hid) > MAX_HARDWARE_ID_LENGTH:
        return False
    return not any(char in hid for char in _FORBIDDEN_HARDWARE_ID_CHARS)


def build_topic(prefix: str, hardware_id: str) -> str:
    """Build ``<prefix>/<hardware_id>``; the prefix may be empty."""
    clean = (prefix or "").strip().strip("/")
    if not clean:
        return hardware_id
    return f"{clean}/{hardware_id}"


def format_timestamp(timestamp: datetime) -> str:
    """Render a datetime as UTC ``YYYY-MM-DDTHH:MM:SS.mmmZ``.

    Naive datetimes are assumed to already be in UTC.
    """
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    else:
        timestamp = timestamp.astimezone(timezone.utc)
    return "{}.{:03d}Z".format(
        timestamp.strftime("%Y-%m-%dT%H:%M:%S"), timestamp.microsecond // 1000
    )


def build_payload(
    hardware_id: str,
    power_source: str,
    energy: float,
    timestamp: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build the message payload (key order is part of the contract)."""
    if power_source not in PAYLOAD_SOURCES:
        raise ValueError(f"Unknown power source: {power_source!r}")
    payload: Dict[str, Any] = {
        "hardware_id": hardware_id,
        "power_source": power_source,
        "metrics": {"energy": float(energy)},
    }
    if timestamp is not None:
        payload["timestamp"] = format_timestamp(timestamp)
    return payload


@dataclass
class ZoneInput:
    """Resolved Home Assistant data for one zone, as seen in one cycle."""

    name: str
    source_state: Optional[str]
    mapping: Mapping[str, Sequence[str]]
    # (hardware_id, energy_state) or (hardware_id, energy_state, meter_type)
    # per meter, in configuration order. A missing meter type means the
    # default (commercial three-zone).
    meters: Sequence[Tuple[Any, ...]]
    zone_id: str = ""


@dataclass
class ZoneResult:
    """Outcome of one zone in a cycle."""

    name: str
    zone_id: str
    source_state: Optional[str]
    power_source: Optional[str]
    # True when at least one meter of the zone needs the detected source
    # (commercial two- or three-zone). Only then is an unknown source a problem.
    needs_source: bool = True


@dataclass
class SkippedMeter:
    """A meter that produced no message in a cycle."""

    zone: str
    hardware_id: str
    reason: str
    energy_state: Optional[str] = None


@dataclass
class CyclePlan:
    """Everything a publisher needs to send for one cycle."""

    payloads: List[Dict[str, Any]] = field(default_factory=list)
    zones: List[ZoneResult] = field(default_factory=list)
    skipped: List[SkippedMeter] = field(default_factory=list)


def plan_cycle(
    zones: Sequence[ZoneInput],
    now: Optional[datetime] = None,
    is_night: bool = False,
) -> CyclePlan:
    """Decide which messages to publish in one cycle.

    ``now`` is put into every payload as ``timestamp`` when given; pass None to
    leave the timestamp out. ``is_night`` selects NIGHT instead of DAY for
    private two-zone meters.

    One-zone and private two-zone meters do not depend on the power source,
    so they are sent even when the zone's source is unknown.

    A hardware id that appears more than once (in the same or another zone) is
    owned by its first occurrence in configuration order; every later
    occurrence is skipped as ``duplicate`` even when the first one could not be
    published this cycle, so a counter never switches between two meters.
    """
    plan = CyclePlan()
    claimed = set()
    for zone in zones:
        source = map_source(zone.source_state, zone.mapping)
        meters = [
            (meter[0], meter[1], meter[2] if len(meter) > 2 else None)
            for meter in zone.meters
        ]
        plan.zones.append(
            ZoneResult(
                name=zone.name,
                zone_id=zone.zone_id,
                source_state=zone.source_state,
                power_source=source,
                needs_source=any(meter_needs_source(m[2]) for m in meters),
            )
        )
        for hardware_id, energy_state, meter_type in meters:
            if not validate_hardware_id(hardware_id):
                plan.skipped.append(
                    SkippedMeter(
                        zone.name, hardware_id, SKIP_INVALID_HARDWARE_ID, energy_state
                    )
                )
                continue
            if hardware_id in claimed:
                plan.skipped.append(
                    SkippedMeter(zone.name, hardware_id, SKIP_DUPLICATE, energy_state)
                )
                continue
            claimed.add(hardware_id)
            power_source = resolve_power_source(meter_type, source, is_night)
            if power_source is None:
                plan.skipped.append(
                    SkippedMeter(zone.name, hardware_id, SKIP_NO_SOURCE, energy_state)
                )
                continue
            energy = parse_energy(energy_state)
            if energy is None:
                plan.skipped.append(
                    SkippedMeter(
                        zone.name, hardware_id, SKIP_INVALID_ENERGY, energy_state
                    )
                )
                continue
            plan.payloads.append(build_payload(hardware_id, power_source, energy, now))
    return plan
