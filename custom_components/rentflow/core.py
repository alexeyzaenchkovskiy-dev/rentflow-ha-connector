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
    if power_source not in SOURCES:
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
    # (hardware_id, energy_state) per meter, in configuration order.
    meters: Sequence[Tuple[str, Optional[str]]]
    zone_id: str = ""


@dataclass
class ZoneResult:
    """Outcome of one zone in a cycle."""

    name: str
    zone_id: str
    source_state: Optional[str]
    power_source: Optional[str]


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
    zones: Sequence[ZoneInput], now: Optional[datetime] = None
) -> CyclePlan:
    """Decide which messages to publish in one cycle.

    ``now`` is put into every payload as ``timestamp`` when given; pass None to
    leave the timestamp out.

    A hardware id that appears more than once (in the same or another zone) is
    owned by its first occurrence in configuration order; every later
    occurrence is skipped as ``duplicate`` even when the first one could not be
    published this cycle, so a counter never switches between two meters.
    """
    plan = CyclePlan()
    claimed = set()
    for zone in zones:
        source = map_source(zone.source_state, zone.mapping)
        plan.zones.append(
            ZoneResult(
                name=zone.name,
                zone_id=zone.zone_id,
                source_state=zone.source_state,
                power_source=source,
            )
        )
        for hardware_id, energy_state in zone.meters:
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
            if source is None:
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
            plan.payloads.append(build_payload(hardware_id, source, energy, now))
    return plan
