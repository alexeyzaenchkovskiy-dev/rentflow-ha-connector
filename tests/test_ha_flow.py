"""Home Assistant tests for the options flow and the publish cycle.

They need pytest-homeassistant-custom-component and are skipped without it:

    pip install pytest-homeassistant-custom-component paho-mqtt
    pytest tests
"""

from __future__ import annotations

import json
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.data_entry_flow import FlowResultType, InvalidData  # noqa: E402
from homeassistant.helpers import device_registry as dr  # noqa: E402
from homeassistant.helpers import entity_registry as er  # noqa: E402
from homeassistant.util import dt as dt_util  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from custom_components.rentflow.const import DOMAIN  # noqa: E402

SOURCE = "sensor.deye_stsgridconnectionstatus"
METERS = ["sensor.flat_1_energy", "sensor.flat_2_energy", "sensor.shop_energy"]


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


def _entry(options=None) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="RentFlow test",
        data={
            "host": "broker.example",
            "port": 8883,
            "use_tls": True,
            "username": "user",
            "password": "secret",
            "client_id": "user-ha-abc",
            "topic_prefix": "user/rentflow",
        },
        options=options
        or {"interval": 60, "include_timestamp": False, "zones": []},
    )


def _set_states(hass: HomeAssistant, source_state: str) -> None:
    hass.states.async_set(SOURCE, source_state)
    for index, meter in enumerate(METERS):
        hass.states.async_set(
            meter,
            str(100 + index),
            {"unit_of_measurement": "kWh", "friendly_name": f"Meter {index}"},
        )


RELAY = "sensor.inverter_device_relay"
CLOUD = "sensor.deye_pcs_1_stsgridconnectionstatus_1"


def _add_inverters(hass: HomeAssistant, generator_energy: str = "0") -> None:
    """Register a Solarman and a Deye Cloud inverter like on a real hub."""
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    for domain, name in (("solarman", "Inverter"), ("deyecloud", "Deye PCS офіс")):
        source_entry = MockConfigEntry(domain=domain, title=name)
        source_entry.add_to_hass(hass)
        device = dev_reg.async_get_or_create(
            config_entry_id=source_entry.entry_id,
            identifiers={(domain, name)},
            name=name,
        )
        if domain == "solarman":
            ent_reg.async_get_or_create(
                "sensor", "solarman", "abc_device_relay_sensor",
                device_id=device.id, translation_key="device_relay",
                suggested_object_id="inverter_device_relay",
            )
            ent_reg.async_get_or_create(
                "sensor", "solarman", "abc_generator_energy_sensor",
                device_id=device.id, translation_key="generator_energy",
                suggested_object_id="inverter_generator_energy",
            )
            hass.states.async_set(RELAY, "Inverter-Grid")
            hass.states.async_set("sensor.inverter_generator_energy", "0")
        else:
            ent_reg.async_get_or_create(
                "sensor", "deyecloud", "device_1_STSGridConnectionStatus",
                device_id=device.id, suggested_object_id="deye_pcs_1_stsgridconnectionstatus_1",
            )
            ent_reg.async_get_or_create(
                "sensor", "deyecloud", "device_1_CumulativeProductionGenerator",
                device_id=device.id, suggested_object_id="deye_pcs_1_generator",
            )
            hass.states.async_set(CLOUD, "Off-Grid")
            hass.states.async_set("sensor.deye_pcs_1_generator", generator_energy)


def _options(form) -> dict:
    """Option values of each select field of a form."""
    result = {}
    for key, selector in form["data_schema"].schema.items():
        config = getattr(selector, "config", {})
        if "options" in config:
            result[str(key)] = [
                opt["value"] if isinstance(opt, dict) else opt for opt in config["options"]
            ]
    return result


async def _start(hass, entry, step):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": step}
    )


async def test_add_group_with_solarman(hass: HomeAssistant) -> None:
    _set_states(hass, "Inverter-Grid")
    _add_inverters(hass)
    entry = _entry()
    entry.add_to_hass(hass)
    result = await _start(hass, entry, "add_zone")
    assert result["step_id"] == "add_zone"
    assert result["description_placeholders"]["found"] == "2"
    # Solarman first, then Deye Cloud, then manual and none.
    assert _options(result)["inverter"] == [RELAY, CLOUD, "manual", "none"]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"name": "Building", "inverter": RELAY}
    )
    assert result["step_id"] == "zone_meters"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"has_generator": False, "meters": METERS}
    )
    assert result["step_id"] == "meter_types"
    fields = [str(key) for key in result["data_schema"].schema]
    assert fields == [
        "all_meters",
        "Meter 0 · sensor.flat_1_energy",
        "Meter 1 · sensor.flat_2_energy",
        "Meter 2 · sensor.shop_energy",
    ]
    # No generator: commercial two-zone, not three-zone.
    assert _options(result)["all_meters"] == [
        "private_1", "private_2", "commercial_1", "commercial_2",
    ]

    # One meter left empty and no "all meters": error, nothing saved.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "Meter 0 · sensor.flat_1_energy": "private_2",
            "Meter 1 · sensor.flat_2_energy": "private_1",
        },
    )
    assert result["errors"] == {"base": "meter_type_required"}
    # A type not allowed for this equipment is rejected by the form itself.
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"], {"all_meters": "commercial_3"}
        )

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "all_meters": "commercial_2",
            "Meter 0 · sensor.flat_1_energy": "private_2",
            "Meter 1 · sensor.flat_2_energy": "private_1",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    zone = entry.options["zones"][0]
    assert zone["source_kind"] == "solarman"
    assert zone["source_entity"] == RELAY
    assert zone["states"]["GRID"] == ["Grid", "Inverter-Grid"]
    assert zone["has_generator"] is False
    assert zone["meter_types"] == {
        "sensor.flat_1_energy": "private_2",
        "sensor.flat_2_energy": "private_1",
        "sensor.shop_energy": "commercial_2",
    }


async def test_generator_detected_from_deye_cloud(hass: HomeAssistant) -> None:
    _set_states(hass, "Off-Grid")
    _add_inverters(hass, generator_energy="16598.1")
    entry = _entry()
    entry.add_to_hass(hass)
    result = await _start(hass, entry, "add_zone")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"name": "Office", "inverter": CLOUD}
    )
    assert result["step_id"] == "zone_meters"
    defaults = {
        str(key): key.default() for key in result["data_schema"].schema if str(key) == "has_generator"
    }
    assert defaults == {"has_generator": True}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"has_generator": True, "meters": METERS[2:]}
    )
    assert _options(result)["all_meters"][-1] == "commercial_3"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"all_meters": "commercial_3"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    zone = entry.options["zones"][0]
    assert zone["source_kind"] == "deyecloud"
    assert zone["states"]["BATTERY"] == ["Off-Grid"]
    assert zone["has_generator"] is True


async def test_group_without_inverter(hass: HomeAssistant) -> None:
    _set_states(hass, "x")
    entry = _entry()
    entry.add_to_hass(hass)
    result = await _start(hass, entry, "add_zone")
    assert _options(result)["inverter"] == ["manual", "none"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"name": "Flats", "inverter": "none"}
    )
    assert result["step_id"] == "zone_meters"
    assert [str(key) for key in result["data_schema"].schema] == ["meters"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"meters": METERS[:1]}
    )
    assert _options(result)["all_meters"] == ["private_1", "private_2", "commercial_1"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"all_meters": "private_2"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    zone = entry.options["zones"][0]
    assert (zone["source_kind"], zone["source_entity"], zone["states"]) == ("none", "", {})


async def test_manual_states(hass: HomeAssistant) -> None:
    _set_states(hass, "on")
    entry = _entry()
    entry.add_to_hass(hass)
    result = await _start(hass, entry, "add_zone")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"name": "Shop", "inverter": "manual"}
    )
    assert result["step_id"] == "zone_states"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"source_entity": SOURCE, "grid_states": ["on"], "battery_states": ["ON"]},
    )
    assert result["errors"] == {"base": "state_overlap"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"source_entity": SOURCE, "grid_states": ["on"], "battery_states": ["off"]},
    )
    assert result["step_id"] == "zone_meters"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"has_generator": False, "meters": METERS[2:]}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"all_meters": "commercial_2"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    zone = entry.options["zones"][0]
    assert zone["source_kind"] == "manual"
    assert zone["states"] == {"GRID": ["on"], "GENERATOR": [], "BATTERY": ["off"]}


async def test_edit_old_group_keeps_and_prefills(hass: HomeAssistant) -> None:
    """A 0.1.0-style group (no source_kind) is edited as manual."""
    _set_states(hass, "Off-Grid")
    entry = _entry(
        {
            "interval": 60,
            "include_timestamp": False,
            "zones": [
                {
                    "id": "z1",
                    "name": "Building",
                    "source_entity": SOURCE,
                    "states": {
                        "GRID": ["Grid-Tied (Utility Grid)"],
                        "GENERATOR": ["Grid-Tied (Generator)"],
                        "BATTERY": ["Off-Grid"],
                    },
                    "meters": METERS[:2],
                    "meter_types": {
                        "sensor.flat_1_energy": "private_2",
                        "sensor.flat_2_energy": "commercial_2",
                    },
                }
            ],
        }
    )
    entry.add_to_hass(hass)
    result = await _start(hass, entry, "edit_zone")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"zone": "z1"}
    )
    assert result["step_id"] == "edit_zone_form"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"name": "Building", "inverter": "manual"}
    )
    assert result["step_id"] == "zone_states"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "source_entity": SOURCE,
            "grid_states": ["Grid-Tied (Utility Grid)"],
            "generator_states": ["Grid-Tied (Generator)"],
            "battery_states": ["Off-Grid"],
        },
    )
    assert result["step_id"] == "zone_meters"
    # Drop flat_2, add the shop meter. No generator -> commercial two-zone.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"has_generator": False, "meters": [METERS[0], METERS[2]]}
    )
    assert result["step_id"] == "meter_types"
    suggested = {
        str(key): key.description.get("suggested_value")
        for key in result["data_schema"].schema
        if key.description
    }
    assert suggested == {"Meter 0 · sensor.flat_1_energy": "private_2"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "Meter 0 · sensor.flat_1_energy": "private_2",
            "Meter 2 · sensor.shop_energy": "commercial_1",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    zone = entry.options["zones"][0]
    assert zone["source_kind"] == "manual"
    assert zone["meter_types"] == {
        "sensor.flat_1_energy": "private_2",
        "sensor.shop_energy": "commercial_1",
    }


async def test_settings_night_hours(hass: HomeAssistant) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "interval": 60,
            "include_timestamp": False,
            "night_start": "22:00:00",
            "night_end": "22:00:00",
        },
    )
    assert result["errors"] == {"base": "night_empty"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "interval": 30,
            "include_timestamp": False,
            "night_start": "22:00:00",
            "night_end": "06:00:00",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["night_start"] == "22:00:00"
    assert entry.options["night_end"] == "06:00:00"
    assert entry.options["interval"] == 30


def _building(meter_types=None):
    return {
        "interval": 60,
        "include_timestamp": False,
        "zones": [
            {
                "id": "z1",
                "name": "Building",
                "source_kind": "deyecloud",
                "source_entity": SOURCE,
                "states": {
                    "GRID": ["Grid-Tied (Utility Grid)"],
                    "GENERATOR": ["Grid-Tied (Generator)"],
                    "BATTERY": ["Off-Grid"],
                },
                "has_generator": True,
                "meters": METERS,
                "meter_types": meter_types
                or {
                    "sensor.flat_1_energy": "private_2",
                    "sensor.flat_2_energy": "commercial_1",
                    "sensor.shop_energy": "commercial_3",
                },
            }
        ],
    }


async def _setup_with_client(hass, entry):
    client = MagicMock()
    client.connected = True
    client.publish.return_value = True
    patcher = patch(
        "custom_components.rentflow.coordinator.RentFlowMqttClient",
        return_value=client,
    )
    patcher.start()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return client, patcher


def _cycle_at(hass, entry, hour, minute=0):
    local = datetime(2026, 12, 12, hour, minute, tzinfo=dt_util.get_default_time_zone())
    with patch("custom_components.rentflow.coordinator.dt_util.now", return_value=local):
        entry.runtime_data._async_cycle()


def _sent(client):
    result = {}
    for call in client.publish.call_args_list:
        topic, body = call.args
        payload = json.loads(body)
        assert topic == f"user/rentflow/{payload['hardware_id']}"
        assert list(payload) == ["hardware_id", "power_source", "metrics"]
        result[payload["hardware_id"].removesuffix("_energy")] = payload["power_source"]
    return result


@pytest.mark.parametrize(
    ("source_state", "expected"),
    [
        ("Grid-Tied (Generator)", "GENERATOR"),
        ("Grid-Tied (Utility Grid)", "GRID"),
        ("Off-Grid", "BATTERY"),
        ("unavailable", None),
    ],
)
async def test_rentflow_gets_actual_source(hass: HomeAssistant, source_state, expected) -> None:
    """Whatever the metering type, RentFlow gets the actual source."""
    await hass.config.async_set_time_zone("Europe/Kyiv")
    _set_states(hass, source_state)
    entry = _entry(_building())
    entry.add_to_hass(hass)
    client, patcher = await _setup_with_client(hass, entry)
    try:
        _cycle_at(hass, entry, 23, 30)
    finally:
        patcher.stop()
    expected_sent = (
        {"flat_1": expected, "flat_2": expected, "shop": expected} if expected else {}
    )
    assert _sent(client) == expected_sent
    await hass.config_entries.async_unload(entry.entry_id)


async def test_zone_energy_sensors(hass: HomeAssistant) -> None:
    await hass.config.async_set_time_zone("Europe/Kyiv")
    _set_states(hass, "Grid-Tied (Utility Grid)")  # meters at 100, 101, 102 kWh
    entry = _entry(_building())
    entry.add_to_hass(hass)
    _, patcher = await _setup_with_client(hass, entry)
    try:
        ent_reg = er.async_get(hass)

        def zone_sensor(meter, zone):
            entity_id = ent_reg.async_get_entity_id(
                "sensor", DOMAIN, f"{entry.entry_id}_meter_{meter}_{zone}"
            )
            assert entity_id, (meter, zone)
            return entity_id

        # One-zone meter: only the total. Private two-zone: DAY / NIGHT.
        # Commercial three-zone: GRID / BATTERY / GENERATOR. Plus a total each.
        assert ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_meter_sensor.flat_2_energy_grid"
        ) is None
        flat_2_total = zone_sensor("sensor.flat_2_energy", "total")
        shop_total = zone_sensor("sensor.shop_energy", "total")
        day = zone_sensor("sensor.flat_1_energy", "day")
        night = zone_sensor("sensor.flat_1_energy", "night")
        grid = zone_sensor("sensor.shop_energy", "grid")
        gen = zone_sensor("sensor.shop_energy", "generator")
        zone_sensor("sensor.shop_energy", "battery")

        _cycle_at(hass, entry, 12)  # baseline
        await hass.async_block_till_done()
        assert hass.states.get(day).state == "0.0"

        hass.states.async_set("sensor.flat_1_energy", "101.5", {"unit_of_measurement": "kWh"})
        hass.states.async_set("sensor.shop_energy", "103", {"unit_of_measurement": "kWh"})
        _cycle_at(hass, entry, 12, 1)
        hass.states.async_set(SOURCE, "Grid-Tied (Generator)")
        hass.states.async_set("sensor.flat_1_energy", "102", {"unit_of_measurement": "kWh"})
        hass.states.async_set("sensor.shop_energy", "105.5", {"unit_of_measurement": "kWh"})
        _cycle_at(hass, entry, 23, 30)
        await hass.async_block_till_done()

        assert float(hass.states.get(day).state) == pytest.approx(1.5)
        assert float(hass.states.get(night).state) == pytest.approx(0.5)
        assert float(hass.states.get(grid).state) == pytest.approx(1.0)
        assert float(hass.states.get(gen).state) == pytest.approx(2.5)
        assert float(hass.states.get(shop_total).state) == pytest.approx(3.5)
        assert float(hass.states.get(flat_2_total).state) == pytest.approx(0.0)
        attrs = hass.states.get(gen).attributes
        assert attrs["unit_of_measurement"] == "kWh"
        assert attrs["state_class"] == "total_increasing"
        assert attrs["status"] == "collecting"
        assert hass.states.get(grid).attributes["status"] == "paused"
        assert hass.states.get(day).name.endswith("Meter 0 DAY")

        # Totals survive a reload (stored), and keep counting.
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert float(hass.states.get(gen).state) == pytest.approx(2.5)
        hass.states.async_set("sensor.shop_energy", "106", {"unit_of_measurement": "kWh"})
        _cycle_at(hass, entry, 23, 31)
        await hass.async_block_till_done()
        assert float(hass.states.get(gen).state) == pytest.approx(3.0)

        # New month: totals start from zero, the old ones go to last_period.
        local = datetime(2027, 1, 1, 0, 1, tzinfo=dt_util.get_default_time_zone())
        hass.states.async_set("sensor.shop_energy", "107", {"unit_of_measurement": "kWh"})
        with patch("custom_components.rentflow.coordinator.dt_util.now", return_value=local):
            entry.runtime_data._async_cycle()
        await hass.async_block_till_done()
        assert float(hass.states.get(gen).state) == pytest.approx(1.0)
        assert hass.states.get(gen).attributes["last_period"] == pytest.approx(3.0)
        assert hass.states.get(shop_total).attributes["last_period"] == pytest.approx(4.0)
    finally:
        patcher.stop()
    await hass.config_entries.async_unload(entry.entry_id)


async def test_publish_group_without_inverter(hass: HomeAssistant) -> None:
    _set_states(hass, "x")
    entry = _entry(
        {
            "interval": 60,
            "include_timestamp": False,
            "zones": [
                {
                    "id": "z1",
                    "name": "Flats",
                    "source_kind": "none",
                    "source_entity": "",
                    "states": {},
                    "has_generator": False,
                    "meters": METERS[:2],
                    "meter_types": {
                        "sensor.flat_1_energy": "private_2",
                        "sensor.flat_2_energy": "private_1",
                    },
                }
            ],
        }
    )
    entry.add_to_hass(hass)
    client = MagicMock()
    client.connected = True
    client.publish.return_value = True
    with patch(
        "custom_components.rentflow.coordinator.RentFlowMqttClient",
        return_value=client,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        entry.runtime_data._async_cycle()
        await hass.async_block_till_done()
    sent = sorted(json.loads(call.args[1])["power_source"] for call in client.publish.call_args_list)
    assert len(sent) == 2 and "GRID" in sent
    # No "power source" sensor for a group without an inverter, and no repair issue.
    ent_reg = er.async_get(hass)
    unique_ids = {e.unique_id for e in er.async_entries_for_config_entry(ent_reg, entry.entry_id)}
    assert f"{entry.entry_id}_zone_z1" not in unique_ids
    assert entry.runtime_data._open_issues == {}
    await hass.config_entries.async_unload(entry.entry_id)


async def test_cyrillic_names(hass: HomeAssistant) -> None:
    """Cyrillic group, meter and device names work end to end."""
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    z2m = MockConfigEntry(domain="mqtt", title="Z2M")
    z2m.add_to_hass(hass)
    device = dev_reg.async_get_or_create(
        config_entry_id=z2m.entry_id, identifiers={("mqtt", "qf11")}, name="Офіс 1 · QF-1-1"
    )
    ent_reg.async_get_or_create(
        "sensor", "mqtt", "qf11_energy", device_id=device.id,
        suggested_object_id="ofis_1_energy",
    )
    hass.states.async_set(
        "sensor.ofis_1_energy", "12.5",
        {"unit_of_measurement": "kWh", "friendly_name": "Офіс 1 Енергія"},
    )
    entry = _entry()
    entry.add_to_hass(hass)

    result = await _start(hass, entry, "add_zone")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"name": "Офіси, 1 поверх", "inverter": "none"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"meters": ["sensor.ofis_1_energy"]}
    )
    label = "Офіс 1 Енергія · sensor.ofis_1_energy"
    assert [str(key) for key in result["data_schema"].schema] == ["all_meters", label]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {label: "commercial_1"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY

    # A second group whose name differs only by Latin lookalike letters is a duplicate.
    result = await _start(hass, entry, "add_zone")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"name": "Oфiси, 1 поверх", "inverter": "none"}
    )
    assert result["errors"] == {"name": "name_exists"}

    client, patcher = await _setup_with_client(hass, entry)
    try:
        entry.runtime_data._async_cycle()
    finally:
        patcher.stop()
    topic, body = client.publish.call_args.args
    assert topic == "user/rentflow/Офіс 1 · QF-1-1"
    assert body == '{"hardware_id": "Офіс 1 · QF-1-1", "power_source": "GRID", "metrics": {"energy": 12.5}}'
    await hass.config_entries.async_unload(entry.entry_id)
