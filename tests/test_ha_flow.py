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
from homeassistant.data_entry_flow import FlowResultType  # noqa: E402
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


ZONE_FORM = {
    "name": "Building",
    "source_entity": SOURCE,
    "grid_states": ["Grid-Tied (Utility Grid)"],
    "generator_states": ["Grid-Tied (Generator)"],
    "battery_states": ["Off-Grid"],
    "meters": METERS,
}


async def _open_add_zone(hass, entry):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "add_zone"}
    )
    assert result["step_id"] == "add_zone"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], ZONE_FORM
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "meter_types"
    return result


async def test_add_zone_with_meter_types(hass: HomeAssistant) -> None:
    _set_states(hass, "Grid-Tied (Utility Grid)")
    entry = _entry()
    entry.add_to_hass(hass)
    result = await _open_add_zone(hass, entry)

    fields = [str(key) for key in result["data_schema"].schema]
    assert fields == [
        "all_meters",
        "Meter 0 · sensor.flat_1_energy",
        "Meter 1 · sensor.flat_2_energy",
        "Meter 2 · sensor.shop_energy",
    ]

    # One meter left empty and no "all meters": error, nothing saved.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "Meter 0 · sensor.flat_1_energy": "private_2",
            "Meter 1 · sensor.flat_2_energy": "private_1",
        },
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "meter_type_required"}

    # "All meters" fills the empty one.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "all_meters": "commercial_3",
            "Meter 0 · sensor.flat_1_energy": "private_2",
            "Meter 1 · sensor.flat_2_energy": "private_1",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    zones = entry.options["zones"]
    assert len(zones) == 1
    assert zones[0]["meter_types"] == {
        "sensor.flat_1_energy": "private_2",
        "sensor.flat_2_energy": "private_1",
        "sensor.shop_energy": "commercial_3",
    }


async def test_edit_zone_keeps_and_prefills_types(hass: HomeAssistant) -> None:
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
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "edit_zone"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"zone": "z1"}
    )
    assert result["step_id"] == "edit_zone_form"
    # Drop flat_2, add the shop meter.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**ZONE_FORM, "meters": [METERS[0], METERS[2]]}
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
    assert entry.options["zones"][0]["meter_types"] == {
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


@pytest.mark.parametrize(
    ("source_state", "local_time", "expected"),
    [
        (
            "Grid-Tied (Generator)",
            (12, 0),
            {"flat_1": "DAY", "flat_2": "BATT", "shop": "GEN"},
        ),
        (
            "Grid-Tied (Utility Grid)",
            (23, 30),
            {"flat_1": "NIGHT", "flat_2": "GRID", "shop": "GRID"},
        ),
        ("unavailable", (3, 0), {"flat_1": "NIGHT"}),
    ],
)
async def test_publish_cycle(hass: HomeAssistant, source_state, local_time, expected) -> None:
    await hass.config.async_set_time_zone("Europe/Kyiv")
    _set_states(hass, source_state)
    # The device name is the hardware id; here there is no device, so the
    # entity's object id is used: flat_1_energy etc. Strip the suffix below.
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
                    "meters": METERS,
                    "meter_types": {
                        "sensor.flat_1_energy": "private_2",
                        "sensor.flat_2_energy": "commercial_2",
                        "sensor.shop_energy": "commercial_3",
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
        publisher = entry.runtime_data
        local = datetime(2026, 12, 12, *local_time, tzinfo=dt_util.get_default_time_zone())
        with patch(
            "custom_components.rentflow.coordinator.dt_util.now", return_value=local
        ):
            publisher._async_cycle()

    sent = {}
    for call in client.publish.call_args_list:
        topic, body = call.args
        payload = json.loads(body)
        assert topic == f"user/rentflow/{payload['hardware_id']}"
        sent[payload["hardware_id"].removesuffix("_energy")] = payload["power_source"]
    assert sent == expected
    await hass.config_entries.async_unload(entry.entry_id)
