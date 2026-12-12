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

# RentFlow's ``power_source`` values are exactly SOURCES (GRID / GENERATOR /
# BATTERY): RentFlow splits consumption into tariff zones on its own side.

# Tariff zones the connector counts for its own use in Home Assistant.
ZONE_GRID = "GRID"
ZONE_BATTERY = "BATTERY"
ZONE_GENERATOR = "GENERATOR"
ZONE_DAY = "DAY"
ZONE_NIGHT = "NIGHT"
# Internal key for one-zone meters (no zone sensors, only the total).
ZONE_TOTAL = "TOTAL"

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

# Tariff zones counted per metering type. One-zone meters need no split.
METER_ZONES: Dict[str, Tuple[str, ...]] = {
    METER_PRIVATE_1: (),
    METER_PRIVATE_2: (ZONE_DAY, ZONE_NIGHT),
    METER_COMMERCIAL_1: (),
    METER_COMMERCIAL_2: (ZONE_GRID, ZONE_BATTERY),
    METER_COMMERCIAL_3: (ZONE_GRID, ZONE_BATTERY, ZONE_GENERATOR),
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


# Cyrillic letters that look like Latin ones (after casefold). Names and
# states typed on a Ukrainian keyboard often mix them ("Оff-Grid" with a
# Cyrillic О), so they compare as the same letter.
_LOOKALIKES = str.maketrans(
    {
        "а": "a",
        "в": "b",
        "е": "e",
        "к": "k",
        "м": "m",
        "н": "h",
        "о": "o",
        "р": "p",
        "с": "c",
        "т": "t",
        "у": "y",
        "х": "x",
        "і": "i",
        "ј": "j",
        "ѕ": "s",
    }
)


def normalize_state(state: Any) -> str:
    """Normalise a name or state for comparison.

    Strips surrounding spaces, ignores letter case and treats Cyrillic
    letters that look like Latin ones as the same letter, so "Off-Grid"
    typed with a Cyrillic "О" still matches.
    """
    return str(state).strip().casefold().translate(_LOOKALIKES)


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


def normalize_meter_type(meter_type: Any) -> str:
    """Return a known metering type; unknown or missing -> the default."""
    return meter_type if meter_type in METER_TYPES else DEFAULT_METER_TYPE


def meter_zones(meter_type: Any) -> Tuple[str, ...]:
    """Tariff zones counted for a metering type (empty for one-zone)."""
    return METER_ZONES[normalize_meter_type(meter_type)]


def local_zone(meter_type: Any, source: Optional[str], is_night: bool) -> Optional[str]:
    """Tariff zone the current consumption of a meter belongs to.

    - one-zone meters: TOTAL (nothing to split, only the monthly total);
    - private two-zone: NIGHT during the night hours, otherwise DAY;
    - commercial two-zone: GRID on the grid, BATTERY on batteries (the site
      has no generator; a reported generator also counts as BATTERY);
    - commercial three-zone: GRID / BATTERY / GENERATOR.

    Also None when the zone depends on the source and the source is unknown.
    """
    meter_type = normalize_meter_type(meter_type)
    if meter_type == METER_PRIVATE_2:
        return ZONE_NIGHT if is_night else ZONE_DAY
    if meter_type == METER_COMMERCIAL_3:
        return {
            SOURCE_GRID: ZONE_GRID,
            SOURCE_BATTERY: ZONE_BATTERY,
            SOURCE_GENERATOR: ZONE_GENERATOR,
        }.get(source or "")
    if meter_type == METER_COMMERCIAL_2:
        return {
            SOURCE_GRID: ZONE_GRID,
            SOURCE_BATTERY: ZONE_BATTERY,
            SOURCE_GENERATOR: ZONE_BATTERY,
        }.get(source or "")
    return ZONE_TOTAL


def period_key(local_time: Any) -> str:
    """Billing period of a local datetime: the calendar month, ``YYYY-MM``."""
    return f"{local_time.year:04d}-{local_time.month:02d}"


def roll_period(account: Dict[str, Any], period: str) -> bool:
    """Start a new period when ``period`` differs from the account's.

    The finished period's totals move to ``last_period`` (like a monthly
    utility meter); the reading baseline is kept, so nothing is lost at the
    boundary. Returns True when a new period started.
    """
    current = account.get("period")
    if current == period:
        return False
    if current is not None:
        account["last_period"] = dict(account.get("totals") or {})
        account["totals"] = {}
    account["period"] = period
    return True


def accumulate(
    account: Dict[str, Any], energy: Optional[float], zone: Optional[str]
) -> float:
    """Add the consumption since the last reading to ``zone`` of ``account``.

    ``account`` holds ``{"last": float | None, "totals": {zone: kWh}}`` (plus
    the period keys of :func:`roll_period`) and is changed in place. Returns the kWh added. Rules, so that nothing is
    invented and nothing is lost:

    - no valid reading: nothing changes;
    - first reading: it only becomes the baseline;
    - the reading went down (meter replaced or reset): new baseline, no
      consumption is counted;
    - zone unknown (source unknown): the baseline stays, so the consumption
      is counted in the next known zone.
    """
    if energy is None:
        return 0.0
    totals = account.setdefault("totals", {})
    last = account.get("last")
    if last is None or energy < last:
        account["last"] = energy
        return 0.0
    if zone is None:
        return 0.0
    delta = round(energy - last, 6)
    totals[zone] = round(float(totals.get(zone, 0.0)) + delta, 6)
    account["last"] = energy
    return delta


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
    # (hardware_id, energy_state) or (hardware_id, energy_state, meter_type)
    # per meter, in configuration order. A missing meter type means the
    # default (commercial three-zone).
    meters: Sequence[Tuple[Any, ...]]
    zone_id: str = ""
    # False for a group without an inverter: its meters are sent as GRID.
    has_source: bool = True


@dataclass
class ZoneResult:
    """Outcome of one zone in a cycle."""

    name: str
    zone_id: str
    source_state: Optional[str]
    power_source: Optional[str]
    # False for a group without an inverter: an unknown source is no problem.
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
    zones: Sequence[ZoneInput], now: Optional[datetime] = None
) -> CyclePlan:
    """Decide which messages to publish in one cycle.

    ``now`` is put into every payload as ``timestamp`` when given; pass None to
    leave the timestamp out.

    Every meter is sent with the actual power source of its group, whatever
    its metering type: RentFlow splits the zones itself. A group without an
    inverter sends GRID. While a group's source is unknown its meters are
    skipped. The metering type (third tuple item) is not used here.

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
                needs_source=zone.has_source,
            )
        )
        power_source = source if zone.has_source else SOURCE_GRID
        for meter in zone.meters:
            hardware_id, energy_state = meter[0], meter[1]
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
