"""Unit tests for custom_components/rentflow/core.py (stdlib unittest only)."""

from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

_CORE_PATH = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "rentflow"
    / "core.py"
)
# Load core.py on its own: importing the package would pull in Home Assistant.
_spec = importlib.util.spec_from_file_location("rentflow_core", _CORE_PATH)
core = importlib.util.module_from_spec(_spec)
sys.modules["rentflow_core"] = core
_spec.loader.exec_module(core)

DEYE_MAPPING = {
    "GRID": ["Grid-Tied (Utility Grid)"],
    "GENERATOR": ["Grid-Tied (Generator)"],
    "BATTERY": ["Off-Grid"],
}


class MapSourceTest(unittest.TestCase):
    def test_each_mapping(self):
        self.assertEqual(core.map_source("Grid-Tied (Utility Grid)", DEYE_MAPPING), "GRID")
        self.assertEqual(core.map_source("Grid-Tied (Generator)", DEYE_MAPPING), "GENERATOR")
        self.assertEqual(core.map_source("Off-Grid", DEYE_MAPPING), "BATTERY")

    def test_casefold_and_whitespace(self):
        self.assertEqual(core.map_source("  grid-tied (utility grid) ", DEYE_MAPPING), "GRID")
        self.assertEqual(core.map_source("OFF-GRID\n", DEYE_MAPPING), "BATTERY")
        mapping = {"GRID": ["  On  "], "GENERATOR": [], "BATTERY": ["off"]}
        self.assertEqual(core.map_source("on", mapping), "GRID")
        self.assertEqual(core.map_source("OFF", mapping), "BATTERY")
        # casefold, not just lower(): German sharp s.
        self.assertEqual(core.map_source("STRASSE", {"GRID": ["straße"]}), "GRID")

    def test_cyrillic_and_latin_lookalikes(self):
        # "Off-Grid" typed with a Cyrillic О, "Grid-Tied" with Cyrillic і and е.
        self.assertEqual(core.map_source("Оff-Grid", DEYE_MAPPING), "BATTERY")
        self.assertEqual(
            core.map_source("Grіd-Tiеd (Utility Grid)", DEYE_MAPPING), "GRID"
        )
        # Cyrillic states work as typed, in any case.
        mapping = {"GRID": ["Мережа"], "BATTERY": ["Батарея"]}
        self.assertEqual(core.map_source("мережа", mapping), "GRID")
        self.assertEqual(core.map_source(" БАТАРЕЯ ", mapping), "BATTERY")
        self.assertIsNone(core.map_source("Генератор", mapping))
        self.assertEqual(core.normalize_state("Офіс 1"), core.normalize_state("Oфic 1"))
        self.assertNotEqual(core.normalize_state("Офіс 1"), core.normalize_state("Офіс 2"))

    def test_multiple_states_per_source(self):
        mapping = {"GRID": ["on", "grid"], "BATTERY": ["off"]}
        self.assertEqual(core.map_source("grid", mapping), "GRID")
        self.assertEqual(core.map_source("on", mapping), "GRID")

    def test_unmatched_and_none(self):
        self.assertIsNone(core.map_source("Something else", DEYE_MAPPING))
        self.assertIsNone(core.map_source(None, DEYE_MAPPING))
        self.assertIsNone(core.map_source("", DEYE_MAPPING))
        self.assertIsNone(core.map_source("   ", DEYE_MAPPING))
        self.assertIsNone(core.map_source("unavailable", DEYE_MAPPING))
        self.assertIsNone(core.map_source("unknown", DEYE_MAPPING))
        self.assertIsNone(core.map_source("Off-Grid", {}))

    def test_unavailable_never_matches_even_if_mapped(self):
        mapping = {"GRID": ["unavailable"], "BATTERY": ["Unknown"]}
        self.assertIsNone(core.map_source("unavailable", mapping))
        self.assertIsNone(core.map_source("unknown", mapping))

    def test_empty_mapped_state_does_not_match_empty_state(self):
        mapping = {"GRID": ["", "  "]}
        self.assertIsNone(core.map_source("", mapping))
        self.assertIsNone(core.map_source(" ", mapping))


class FindOverlapsTest(unittest.TestCase):
    def test_no_overlaps(self):
        self.assertEqual(core.find_overlaps(DEYE_MAPPING), [])
        self.assertEqual(core.find_overlaps({}), [])

    def test_overlap_across_sources(self):
        mapping = {"GRID": ["On", "x"], "GENERATOR": [" on "], "BATTERY": ["off"]}
        self.assertEqual(core.find_overlaps(mapping), ["On"])

    def test_overlap_reported_once(self):
        mapping = {"GRID": ["a"], "GENERATOR": ["A"], "BATTERY": ["a "]}
        self.assertEqual(core.find_overlaps(mapping), ["a"])

    def test_duplicate_within_one_source_is_not_overlap(self):
        mapping = {"GRID": ["on", "ON"], "BATTERY": ["off"]}
        self.assertEqual(core.find_overlaps(mapping), [])

    def test_multiple_overlaps(self):
        mapping = {"GRID": ["a", "b"], "GENERATOR": ["B"], "BATTERY": ["A"]}
        self.assertEqual(sorted(core.find_overlaps(mapping)), ["a", "b"])


class ParseEnergyTest(unittest.TestCase):
    def test_valid_numbers(self):
        self.assertEqual(core.parse_energy("912"), 912.0)
        self.assertIsInstance(core.parse_energy("912"), float)
        self.assertEqual(core.parse_energy("912.57"), 912.57)
        self.assertEqual(core.parse_energy(" 1.5 "), 1.5)
        self.assertEqual(core.parse_energy("0"), 0.0)
        self.assertEqual(core.parse_energy(0), 0.0)
        self.assertEqual(core.parse_energy(42), 42.0)
        self.assertIsInstance(core.parse_energy(42), float)
        self.assertEqual(core.parse_energy(3.25), 3.25)
        self.assertEqual(core.parse_energy("1e3"), 1000.0)

    def test_negative_zero_is_zero(self):
        value = core.parse_energy("-0")
        self.assertEqual(value, 0.0)
        self.assertEqual(str(value), "0.0")

    def test_invalid(self):
        for state in (
            "unavailable",
            "unknown",
            "",
            "   ",
            "nan",
            "NaN",
            "inf",
            "-inf",
            "Infinity",
            "-1",
            "-0.001",
            "12 kWh",
            "abc",
            None,
            -1,
            float("nan"),
            float("inf"),
            True,
        ):
            with self.subTest(state=state):
                self.assertIsNone(core.parse_energy(state))


class EnergyToKwhTest(unittest.TestCase):
    def test_kwh_unchanged(self) -> None:
        self.assertEqual(core.energy_to_kwh("912", "kWh"), 912.0)

    def test_wh_and_mwh_converted(self) -> None:
        self.assertEqual(core.energy_to_kwh("912000", "Wh"), 912.0)
        self.assertEqual(core.energy_to_kwh("1.5", "MWh"), 1500.0)
        self.assertEqual(core.energy_to_kwh(" 2 ", " kwh "), 2.0)

    def test_unknown_or_missing_unit_rejected(self) -> None:
        self.assertIsNone(core.energy_to_kwh("912", None))
        self.assertIsNone(core.energy_to_kwh("912", "J"))
        self.assertIsNone(core.energy_to_kwh("912", ""))

    def test_invalid_state_rejected(self) -> None:
        self.assertIsNone(core.energy_to_kwh("unavailable", "kWh"))
        self.assertIsNone(core.energy_to_kwh("-1", "kWh"))

    def test_converted_value_flows_through_plan_cycle(self) -> None:
        zone = core.ZoneInput(
            name="Z",
            source_state="on",
            mapping={"GRID": ["on"]},
            meters=[("m1", core.energy_to_kwh("1500", "Wh"))],
        )
        plan = core.plan_cycle([zone])
        self.assertEqual(plan.payloads[0]["metrics"]["energy"], 1.5)


class HardwareIdTest(unittest.TestCase):
    def test_cyrillic_hardware_id_is_valid(self):
        self.assertTrue(core.validate_hardware_id("Офіс 1 · QF-1-1"))
        self.assertEqual(core.build_topic("user/rentflow", "Офіс 1"), "user/rentflow/Офіс 1")

    def test_valid(self):
        for hid in ("breaker_1", "Квартира 5", "a", "x" * 128, "meter-01.A"):
            with self.subTest(hid=hid):
                self.assertTrue(core.validate_hardware_id(hid))

    def test_invalid(self):
        for hid in ("", "   ", "a/b", "a+b", "a#b", "a\x00b", "x" * 129, None, 5):
            with self.subTest(hid=hid):
                self.assertFalse(core.validate_hardware_id(hid))


class BuildTopicTest(unittest.TestCase):
    def test_plain_prefix(self):
        self.assertEqual(core.build_topic("user/rentflow", "breaker_1"), "user/rentflow/breaker_1")

    def test_prefix_with_slashes(self):
        self.assertEqual(core.build_topic("/user/rentflow/", "m1"), "user/rentflow/m1")
        self.assertEqual(core.build_topic("user/rentflow//", "m1"), "user/rentflow/m1")
        self.assertEqual(core.build_topic("//a/b", "m1"), "a/b/m1")

    def test_empty_prefix(self):
        self.assertEqual(core.build_topic("", "m1"), "m1")
        self.assertEqual(core.build_topic("/", "m1"), "m1")
        self.assertEqual(core.build_topic(None, "m1"), "m1")


class BuildPayloadTest(unittest.TestCase):
    def test_key_order_without_timestamp(self):
        payload = core.build_payload("m1", "GRID", 912)
        self.assertEqual(list(payload), ["hardware_id", "power_source", "metrics"])
        self.assertEqual(payload["metrics"], {"energy": 912.0})
        self.assertIsInstance(payload["metrics"]["energy"], float)
        self.assertEqual(
            json.dumps(payload),
            '{"hardware_id": "m1", "power_source": "GRID", "metrics": {"energy": 912.0}}',
        )

    def test_key_order_with_timestamp(self):
        ts = datetime(2026, 1, 2, 3, 4, 5, 678901, tzinfo=timezone.utc)
        payload = core.build_payload("m1", "BATTERY", 1.5, ts)
        self.assertEqual(
            list(payload), ["hardware_id", "power_source", "metrics", "timestamp"]
        )
        self.assertEqual(payload["timestamp"], "2026-01-02T03:04:05.678Z")

    def test_timestamp_converted_to_utc(self):
        kyiv = timezone(timedelta(hours=2))
        ts = datetime(2026, 1, 2, 1, 0, 0, 5000, tzinfo=kyiv)
        payload = core.build_payload("m1", "GENERATOR", 1.0, ts)
        self.assertEqual(payload["timestamp"], "2026-01-01T23:00:00.005Z")

    def test_naive_timestamp_treated_as_utc(self):
        payload = core.build_payload("m1", "GRID", 1.0, datetime(2026, 5, 6, 7, 8, 9))
        self.assertEqual(payload["timestamp"], "2026-05-06T07:08:09.000Z")

    def test_unknown_source_rejected(self):
        for value in ("SOLAR", "BATT", "GEN"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                core.build_payload("m1", value, 1.0)

    def test_rentflow_sources_only(self):
        for value in ("GRID", "BATTERY", "GENERATOR"):
            self.assertEqual(core.build_payload("m1", value, 1.0)["power_source"], value)
        for value in ("DAY", "NIGHT"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                core.build_payload("m1", value, 1.0)


class PlanCycleTest(unittest.TestCase):
    def _zone(self, name, state, meters, mapping=None, zone_id=""):
        return core.ZoneInput(
            name=name,
            source_state=state,
            mapping=DEYE_MAPPING if mapping is None else mapping,
            meters=meters,
            zone_id=zone_id,
        )

    def test_matched_zone_publishes_all_meters(self):
        plan = core.plan_cycle(
            [self._zone("A", "Off-Grid", [("m1", "10"), ("m2", "20.5")], zone_id="z1")]
        )
        self.assertEqual(
            plan.payloads,
            [
                {"hardware_id": "m1", "power_source": "BATTERY", "metrics": {"energy": 10.0}},
                {"hardware_id": "m2", "power_source": "BATTERY", "metrics": {"energy": 20.5}},
            ],
        )
        self.assertEqual(len(plan.zones), 1)
        self.assertEqual(plan.zones[0].power_source, "BATTERY")
        self.assertEqual(plan.zones[0].zone_id, "z1")
        self.assertEqual(plan.zones[0].source_state, "Off-Grid")
        self.assertEqual(plan.skipped, [])

    def test_unmatched_zone_sends_nothing(self):
        for state in ("Something", None, "unavailable", "unknown", ""):
            with self.subTest(state=state):
                plan = core.plan_cycle([self._zone("A", state, [("m1", "10"), ("m2", "5")])])
                self.assertEqual(plan.payloads, [])
                self.assertIsNone(plan.zones[0].power_source)
                self.assertEqual(
                    [(s.hardware_id, s.reason) for s in plan.skipped],
                    [("m1", core.SKIP_NO_SOURCE), ("m2", core.SKIP_NO_SOURCE)],
                )

    def test_non_numeric_energy_skipped(self):
        plan = core.plan_cycle(
            [
                self._zone(
                    "A",
                    "Grid-Tied (Utility Grid)",
                    [("m1", "unavailable"), ("m2", "7"), ("m3", "-1"), ("m4", None), ("m5", "nan")],
                )
            ]
        )
        self.assertEqual([p["hardware_id"] for p in plan.payloads], ["m2"])
        self.assertEqual(plan.payloads[0]["metrics"]["energy"], 7.0)
        self.assertEqual(
            [(s.hardware_id, s.reason) for s in plan.skipped],
            [
                ("m1", core.SKIP_INVALID_ENERGY),
                ("m3", core.SKIP_INVALID_ENERGY),
                ("m4", core.SKIP_INVALID_ENERGY),
                ("m5", core.SKIP_INVALID_ENERGY),
            ],
        )
        self.assertEqual(plan.skipped[0].energy_state, "unavailable")

    def test_duplicate_hardware_id_across_zones(self):
        plan = core.plan_cycle(
            [
                self._zone("A", "Off-Grid", [("m1", "1"), ("m2", "2")]),
                self._zone("B", "Grid-Tied (Generator)", [("m1", "100"), ("m3", "3")]),
            ]
        )
        self.assertEqual(
            [(p["hardware_id"], p["power_source"], p["metrics"]["energy"]) for p in plan.payloads],
            [("m1", "BATTERY", 1.0), ("m2", "BATTERY", 2.0), ("m3", "GENERATOR", 3.0)],
        )
        self.assertEqual(
            [(s.zone, s.hardware_id, s.reason) for s in plan.skipped],
            [("B", "m1", core.SKIP_DUPLICATE)],
        )

    def test_duplicate_within_zone(self):
        plan = core.plan_cycle([self._zone("A", "Off-Grid", [("m1", "1"), ("m1", "2")])])
        self.assertEqual([p["metrics"]["energy"] for p in plan.payloads], [1.0])
        self.assertEqual([s.reason for s in plan.skipped], [core.SKIP_DUPLICATE])

    def test_duplicate_owned_by_first_occurrence_even_if_unpublishable(self):
        plan = core.plan_cycle(
            [
                self._zone("A", "Something", [("m1", "1")]),
                self._zone("B", "Off-Grid", [("m1", "2")]),
            ]
        )
        self.assertEqual(plan.payloads, [])
        self.assertEqual(
            [(s.zone, s.reason) for s in plan.skipped],
            [("A", core.SKIP_NO_SOURCE), ("B", core.SKIP_DUPLICATE)],
        )

    def test_invalid_hardware_id_skipped(self):
        plan = core.plan_cycle([self._zone("A", "Off-Grid", [("a/b", "1"), ("ok", "2")])])
        self.assertEqual([p["hardware_id"] for p in plan.payloads], ["ok"])
        self.assertEqual(
            [(s.hardware_id, s.reason) for s in plan.skipped],
            [("a/b", core.SKIP_INVALID_HARDWARE_ID)],
        )

    def test_mixed_zones(self):
        ts = datetime(2026, 3, 1, 12, 0, 0, 123456, tzinfo=timezone.utc)
        custom = {"GRID": ["on"], "GENERATOR": [], "BATTERY": ["off"]}
        plan = core.plan_cycle(
            [
                self._zone("Flat 1", " grid-tied (utility grid)", [("f1", "100.5"), ("f1b", "bad")], zone_id="z1"),
                self._zone("Flat 2", "unavailable", [("f2", "50")], zone_id="z2"),
                self._zone("Shop", "OFF", [("s1", "7")], mapping=custom, zone_id="z3"),
            ],
            ts,
        )
        self.assertEqual(
            plan.payloads,
            [
                {
                    "hardware_id": "f1",
                    "power_source": "GRID",
                    "metrics": {"energy": 100.5},
                    "timestamp": "2026-03-01T12:00:00.123Z",
                },
                {
                    "hardware_id": "s1",
                    "power_source": "BATTERY",
                    "metrics": {"energy": 7.0},
                    "timestamp": "2026-03-01T12:00:00.123Z",
                },
            ],
        )
        self.assertEqual(
            [(z.zone_id, z.power_source) for z in plan.zones],
            [("z1", "GRID"), ("z2", None), ("z3", "BATTERY")],
        )
        self.assertEqual(
            [(s.zone, s.hardware_id, s.reason) for s in plan.skipped],
            [
                ("Flat 1", "f1b", core.SKIP_INVALID_ENERGY),
                ("Flat 2", "f2", core.SKIP_NO_SOURCE),
            ],
        )

    def test_no_timestamp_by_default(self):
        plan = core.plan_cycle([self._zone("A", "Off-Grid", [("m1", "1")])])
        self.assertNotIn("timestamp", plan.payloads[0])

    def test_empty(self):
        plan = core.plan_cycle([])
        self.assertEqual((plan.payloads, plan.zones, plan.skipped), ([], [], []))


class LocalZoneTest(unittest.TestCase):
    def test_one_zone_has_no_split(self):
        for meter_type in ("private_1", "commercial_1"):
            self.assertEqual(core.meter_zones(meter_type), ())
            for source in ("GRID", "GENERATOR", "BATTERY", None):
                self.assertEqual(core.local_zone(meter_type, source, True), "TOTAL")

    def test_private_two_zone_by_time(self):
        self.assertEqual(core.meter_zones("private_2"), ("DAY", "NIGHT"))
        for source in ("GRID", "GENERATOR", "BATTERY", None):
            self.assertEqual(core.local_zone("private_2", source, False), "DAY")
            self.assertEqual(core.local_zone("private_2", source, True), "NIGHT")

    def test_commercial_two_zone(self):
        self.assertEqual(core.meter_zones("commercial_2"), ("GRID", "BATTERY"))
        self.assertEqual(core.local_zone("commercial_2", "GRID", False), "GRID")
        self.assertEqual(core.local_zone("commercial_2", "BATTERY", False), "BATTERY")
        self.assertEqual(core.local_zone("commercial_2", "GENERATOR", True), "BATTERY")
        self.assertIsNone(core.local_zone("commercial_2", None, False))

    def test_commercial_three_zone(self):
        self.assertEqual(
            core.meter_zones("commercial_3"), ("GRID", "BATTERY", "GENERATOR")
        )
        self.assertEqual(core.local_zone("commercial_3", "GRID", True), "GRID")
        self.assertEqual(core.local_zone("commercial_3", "BATTERY", False), "BATTERY")
        self.assertEqual(core.local_zone("commercial_3", "GENERATOR", False), "GENERATOR")
        self.assertIsNone(core.local_zone("commercial_3", None, False))

    def test_unknown_type_is_commercial_three_zone(self):
        for meter_type in (None, "", "bogus"):
            self.assertEqual(core.normalize_meter_type(meter_type), "commercial_3")
            self.assertEqual(core.local_zone(meter_type, "GENERATOR", False), "GENERATOR")


class AccumulateTest(unittest.TestCase):
    def test_first_reading_is_baseline(self):
        account = {}
        self.assertEqual(core.accumulate(account, 100.0, "DAY"), 0.0)
        self.assertEqual(account, {"last": 100.0, "totals": {}})

    def test_consumption_goes_to_zone(self):
        account = {"last": 100.0, "totals": {}}
        self.assertAlmostEqual(core.accumulate(account, 101.5, "DAY"), 1.5)
        self.assertAlmostEqual(core.accumulate(account, 102.0, "NIGHT"), 0.5)
        self.assertAlmostEqual(core.accumulate(account, 103.0, "DAY"), 1.0)
        self.assertEqual(account["totals"], {"DAY": 2.5, "NIGHT": 0.5})
        self.assertEqual(account["last"], 103.0)

    def test_invalid_reading_changes_nothing(self):
        account = {"last": 100.0, "totals": {"GRID": 1.0}}
        self.assertEqual(core.accumulate(account, None, "GRID"), 0.0)
        self.assertEqual(account, {"last": 100.0, "totals": {"GRID": 1.0}})

    def test_unknown_zone_carries_over(self):
        account = {"last": 100.0, "totals": {}}
        self.assertEqual(core.accumulate(account, 102.0, None), 0.0)
        self.assertEqual(account["last"], 100.0)
        self.assertAlmostEqual(core.accumulate(account, 103.0, "BATTERY"), 3.0)
        self.assertEqual(account["totals"], {"BATTERY": 3.0})

    def test_monthly_period(self):
        self.assertEqual(core.period_key(datetime(2026, 1, 31, 23, 59)), "2026-01")
        account = {"last": 100.0, "totals": {}}
        self.assertTrue(core.roll_period(account, "2026-12"))  # first period
        core.accumulate(account, 101.0, "GRID")
        self.assertFalse(core.roll_period(account, "2026-12"))
        self.assertTrue(core.roll_period(account, "2027-01"))
        self.assertEqual(account["last_period"], {"GRID": 1.0})
        self.assertEqual(account["totals"], {})
        # The baseline stays: consumption across the boundary is not lost.
        self.assertAlmostEqual(core.accumulate(account, 101.5, "GRID"), 0.5)

    def test_reset_meter_starts_new_baseline(self):
        account = {"last": 100.0, "totals": {"GRID": 5.0}}
        self.assertEqual(core.accumulate(account, 2.0, "GRID"), 0.0)
        self.assertEqual(account, {"last": 2.0, "totals": {"GRID": 5.0}})
        self.assertAlmostEqual(core.accumulate(account, 3.0, "GRID"), 1.0)


class EquipmentTest(unittest.TestCase):
    def test_allowed_meter_types(self):
        self.assertEqual(
            core.allowed_meter_types(False, False),
            ["private_1", "private_2", "commercial_1"],
        )
        # Generator answer is ignored without an inverter.
        self.assertEqual(
            core.allowed_meter_types(False, True),
            ["private_1", "private_2", "commercial_1"],
        )
        self.assertEqual(
            core.allowed_meter_types(True, False),
            ["private_1", "private_2", "commercial_1", "commercial_2"],
        )
        self.assertEqual(
            core.allowed_meter_types(True, True),
            ["private_1", "private_2", "commercial_1", "commercial_3"],
        )

    def test_solarman_device_relay_states(self):
        mapping = core.KNOWN_SOURCE_STATES["solarman"]
        expected = {
            "Grid": "GRID",
            "Inverter-Grid": "GRID",
            "Generator": "GENERATOR",
            "Inverter-Gen": "GENERATOR",
            "Inverter": "BATTERY",
            "Off": None,
            "Power Supply": None,
            "Grid-Generator": None,
            "Inv-Grid-Gen": None,
            "unavailable": None,
        }
        for state, source in expected.items():
            with self.subTest(state=state):
                self.assertEqual(core.map_source(state, mapping), source)
        self.assertEqual(core.find_overlaps(mapping), [])

    def test_deyecloud_states(self):
        self.assertEqual(core.KNOWN_SOURCE_STATES["deyecloud"], DEYE_MAPPING)


class NightTimeTest(unittest.TestCase):
    def _at(self, hour, minute=0, second=0):
        return datetime(2026, 12, 12, hour, minute, second)

    def test_parse_time_of_day(self):
        self.assertEqual(core.parse_time_of_day("23:00"), 23 * 3600)
        self.assertEqual(core.parse_time_of_day("07:30:15"), 7 * 3600 + 30 * 60 + 15)
        self.assertEqual(core.parse_time_of_day(" 00:00:00 "), 0)
        for bad in ("24:00", "7", "aa:bb", "12:60", "", None, 7, "1:2:3:4"):
            self.assertIsNone(core.parse_time_of_day(bad))

    def test_default_night_crosses_midnight(self):
        start, end = "23:00:00", "07:00:00"
        self.assertFalse(core.is_night_time(self._at(22, 59, 59), start, end))
        self.assertTrue(core.is_night_time(self._at(23), start, end))
        self.assertTrue(core.is_night_time(self._at(0), start, end))
        self.assertTrue(core.is_night_time(self._at(6, 59, 59), start, end))
        self.assertFalse(core.is_night_time(self._at(7), start, end))
        self.assertFalse(core.is_night_time(self._at(12), start, end))

    def test_night_within_one_day(self):
        self.assertTrue(core.is_night_time(self._at(2), "01:00", "05:00"))
        self.assertFalse(core.is_night_time(self._at(5), "01:00", "05:00"))
        self.assertFalse(core.is_night_time(self._at(0, 30), "01:00", "05:00"))

    def test_invalid_settings_fall_back_to_default(self):
        self.assertTrue(core.is_night_time(self._at(23, 30), "bad", None))
        self.assertFalse(core.is_night_time(self._at(12), "bad", None))

    def test_equal_start_and_end_means_no_night(self):
        self.assertFalse(core.is_night_time(self._at(3), "03:00", "03:00"))


class PlanCycleRentFlowSourceTest(unittest.TestCase):
    METERS = [
        ("p1", "1", "private_1"),
        ("p2", "2", "private_2"),
        ("c1", "3", "commercial_1"),
        ("c2", "4", "commercial_2"),
        ("c3", "5", "commercial_3"),
    ]

    def _zone(self, state, has_source=True):
        return core.ZoneInput(
            name="A",
            source_state=state,
            mapping=DEYE_MAPPING,
            meters=self.METERS,
            zone_id="z1",
            has_source=has_source,
        )

    def test_every_type_sends_actual_source(self):
        for state, source in (
            ("Grid-Tied (Utility Grid)", "GRID"),
            ("Grid-Tied (Generator)", "GENERATOR"),
            ("Off-Grid", "BATTERY"),
        ):
            with self.subTest(state=state):
                plan = core.plan_cycle([self._zone(state)])
                self.assertEqual(
                    [p["power_source"] for p in plan.payloads], [source] * 5
                )

    def test_unknown_source_skips_all_meters(self):
        plan = core.plan_cycle([self._zone("unavailable")])
        self.assertEqual(plan.payloads, [])
        self.assertEqual({s.reason for s in plan.skipped}, {core.SKIP_NO_SOURCE})
        self.assertTrue(plan.zones[0].needs_source)

    def test_group_without_inverter_sends_grid(self):
        plan = core.plan_cycle([self._zone(None, has_source=False)])
        self.assertEqual([p["power_source"] for p in plan.payloads], ["GRID"] * 5)
        self.assertFalse(plan.zones[0].needs_source)
        self.assertEqual(plan.skipped, [])


class TranslationsTest(unittest.TestCase):
    """Every translation must use the same placeholders as strings.json."""

    def _strings(self, data, prefix=""):
        for key, value in data.items():
            path = f"{prefix}.{key}" if prefix else key
            if isinstance(value, dict):
                yield from self._strings(value, path)
            else:
                yield path, value

    def test_placeholders_match(self):
        import re

        base = _CORE_PATH.parent
        reference = dict(self._strings(json.loads((base / "strings.json").read_text("utf-8"))))
        for path in sorted((base / "translations").glob("*.json")):
            other = dict(self._strings(json.loads(path.read_text("utf-8"))))
            self.assertEqual(set(other), set(reference), path.name)
            for key, text in reference.items():
                with self.subTest(file=path.name, key=key):
                    self.assertEqual(
                        set(re.findall(r"{(\w+)}", other[key])),
                        set(re.findall(r"{(\w+)}", text)),
                    )


if __name__ == "__main__":
    unittest.main()
