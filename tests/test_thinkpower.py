"""Regression tests for the on-grid ThinkPower telemetry format."""

from __future__ import annotations

import time

import pytest
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.syncx.const import CONF_SCAN_INTERVAL, DOMAIN

from .test_init import ENTRY_DATA, setup_entry


@pytest.fixture
def thinkpower_stats(mock_client) -> dict:
    """Return the shape reported by an NXI T130 with one PV string."""
    stats = {
        "inverterType": "ThinkPower",
        "inverterModel": "Grid Tie Inverter-NXIT 130",
        "solarVoltage": None,
        "outputVoltage": None,
        "batteryVoltage": None,
        "operatingMode": "UPS",
        "animationFlow": "5.1",
        "todayConsumption": "0 kWh",
        "lifetimeConsumption": "null kWh",
        "lifetimeGeneration": "1472.9 kWh",
        "stats": {
            "last_updated_timestamp": int(time.time()),
            "grid_state": "0",
            "input_voltage": "0",
            "gridCTCurrent": "0",
            "phase_a_voltage": "210.2",
            "solar_power": "0.729",
            "generation": "5.0",
            "totalGrid": "0.729",
            "feed_in": "1472.9",
            "pvVoltage1": "243.2",
            "pvCurrent1": "3.1",
            "pvPower1": "0.75",
            "pvVoltage2": "0.0",
            "pvCurrent2": "0.0",
            "pvPower2": "0.0",
            "stringDetailsStats": {
                "pvNames": ["PV 1"],
                "pvVoltages": ["243.2"],
                "pvCurrents": ["3.1"],
                "pvPowers": ["0.75"],
            },
        },
    }
    mock_client.return_value.async_get_stats.return_value = stats
    return stats


async def test_thinkpower_reports_measured_solar_and_grid_data(
    hass: HomeAssistant, mock_client, thinkpower_stats
) -> None:
    """Expose real readings while keeping inverter output out of grid totals."""
    await setup_entry(hass)

    for name, value in {
        "grid_voltage": "210.2",
        "solar_voltage": "243.2",
        "solar_current": "3.1",
        "solar_power": "729.0",
        "generation_today": "5.0",
        "lifetime_generation": "1472.9",
        "pv_string_1_voltage": "243.2",
        "pv_string_1_current": "3.1",
        "pv_string_1_power": "750.0",
        "grid_current": STATE_UNKNOWN,
        "grid_power": STATE_UNKNOWN,
        "grid_imported_energy": STATE_UNKNOWN,
        "grid_exported_energy": STATE_UNKNOWN,
        "load_power": STATE_UNKNOWN,
        "home_consumed_energy": STATE_UNKNOWN,
        "consumption_today": STATE_UNKNOWN,
        "lifetime_consumption": STATE_UNKNOWN,
    }.items():
        assert hass.states.get(f"sensor.test_plant_{name}").state == value

    for name, value in {
        "grid_available": "on",
        "solar_producing": "on",
        "importing_from_grid": STATE_UNKNOWN,
        "exporting_to_grid": STATE_UNKNOWN,
    }.items():
        assert hass.states.get(f"binary_sensor.test_plant_{name}").state == value

    assert hass.states.get("sensor.test_plant_pv_string_2_voltage") is None
    assert hass.states.get("sensor.test_plant_battery_voltage") is None
    assert hass.states.get("sensor.test_plant_battery_charged_energy") is None
    assert hass.states.get("binary_sensor.test_plant_battery_charging") is None
    mock_client.return_value.async_get_battery.assert_not_awaited()
    mock_client.return_value.async_get_consumption_trend.assert_not_awaited()


async def test_thinkpower_disables_existing_battery_entities(
    hass: HomeAssistant, thinkpower_stats
) -> None:
    """An upgraded plant keeps its entity IDs but drops battery states."""
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, unique_id="plant-1")
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    old_battery = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "plant-1_battery_voltage",
        config_entry=entry,
        suggested_object_id="test_plant_battery_voltage",
    )
    user_disabled = registry.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        "plant-1_battery_charging",
        config_entry=entry,
        disabled_by=er.RegistryEntryDisabler.USER,
    )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert (
        registry.async_get(old_battery.entity_id).disabled_by
        is er.RegistryEntryDisabler.INTEGRATION
    )
    assert (
        registry.async_get(user_disabled.entity_id).disabled_by
        is er.RegistryEntryDisabler.USER
    )
    assert hass.states.get(old_battery.entity_id) is None


async def test_thinkpower_discovers_strings_after_darkness(
    hass: HomeAssistant, thinkpower_stats
) -> None:
    """An empty string list at setup does not block later discovery."""
    stats = thinkpower_stats["stats"]
    active = stats.copy()
    stats.update(
        stringDetailsStats={},
        pvVoltage1="0.0",
        pvCurrent1="0.0",
        pvPower1="0.0",
        solar_power="0.0",
    )

    entry = await setup_entry(hass)
    assert hass.states.get("sensor.test_plant_pv_string_1_power") is None
    assert hass.states.get("binary_sensor.test_plant_solar_producing").state == "off"

    stats.update(active)
    thinkpower_stats.pop("inverterType")
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.test_plant_pv_string_1_power").state == "750.0"

    stats["last_updated_timestamp"] = int(time.time()) - 7200
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.test_plant_pv_string_1_power").state == STATE_UNKNOWN
    assert hass.states.get("sensor.test_plant_grid_voltage").state == STATE_UNKNOWN
    assert hass.states.get("sensor.test_plant_lifetime_generation").state == "1472.9"


async def test_thinkpower_options_only_expose_polling(
    hass: HomeAssistant, thinkpower_stats
) -> None:
    """Battery and hybrid balance options are absent for the grid-tie plant."""
    entry = await setup_entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "grid_tie"
    assert set(result["data_schema"].schema) == {CONF_SCAN_INTERVAL}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SCAN_INTERVAL: 3}
    )
    await hass.async_block_till_done()
    assert result["data"][CONF_SCAN_INTERVAL] == 3
