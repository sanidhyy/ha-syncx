"""Regression tests for the on-grid ThinkPower telemetry format."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from unittest.mock import call, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.components.recorder.tasks import SynchronizeTask
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.syncx.api import SyncXConnectionError
from custom_components.syncx.const import CONF_SCAN_INTERVAL, DOMAIN

from .test_init import ENTRY_DATA, setup_entry


@pytest.fixture
def mock_recorder_before_hass(recorder_db_url: str) -> None:
    """Prepare the database URL before the Home Assistant fixture starts."""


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
    }.items():
        assert hass.states.get(f"sensor.test_plant_{name}").state == value

    for name, value in {
        "grid_available": "on",
        "solar_producing": "on",
    }.items():
        assert hass.states.get(f"binary_sensor.test_plant_{name}").state == value

    assert hass.states.get("sensor.test_plant_pv_string_2_voltage") is None
    for key in (
        "battery_voltage",
        "battery_charged_energy",
        "grid_current",
        "grid_power",
        "grid_imported_energy",
        "grid_exported_energy",
        "load_power",
        "home_consumed_energy",
        "consumption_today",
        "lifetime_consumption",
        "output_voltage",
        "output_current",
        "grid_direction",
        "operating_mode",
        "energy_flow",
    ):
        assert hass.states.get(f"sensor.test_plant_{key}") is None
    for key in ("battery_charging", "importing_from_grid", "exporting_to_grid"):
        assert hass.states.get(f"binary_sensor.test_plant_{key}") is None
    mock_client.return_value.async_get_battery.assert_not_awaited()
    mock_client.return_value.async_get_consumption_trend.assert_not_awaited()


async def test_thinkpower_disables_existing_unsupported_entities(
    hass: HomeAssistant, thinkpower_stats
) -> None:
    """An upgraded plant keeps IDs for unsupported battery and meter entities."""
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
    old_meter = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "plant-1_grid_imported_energy",
        config_entry=entry,
        suggested_object_id="test_plant_grid_imported_energy",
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
    assert (
        registry.async_get(old_meter.entity_id).disabled_by
        is er.RegistryEntryDisabler.INTEGRATION
    )
    assert hass.states.get(old_meter.entity_id) is None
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


async def test_thinkpower_reports_calendar_generation_and_pv_peaks(
    hass: HomeAssistant, mock_client, thinkpower_stats
) -> None:
    """Use history for verified totals and peaks without adding an unused channel."""
    site_midnight = datetime(2026, 12, 26, tzinfo=ZoneInfo("Asia/Kolkata"))
    start = int(site_midnight.timestamp())
    client = mock_client.return_value
    client.async_get_plant.return_value = {"timeZone": "Asia/Kolkata"}
    client.async_get_generation_trend.side_effect = [
        {"generation": "5.40"},
        {"generation": "5.50"},
    ]
    client.async_get_generation_range.side_effect = [
        {"dateRangeSumGenerations": 187.7},
        {"dateRangeSumGenerations": 1455.8},
    ]
    thinkpower_stats.update(
        peakDailyGeneration=19.4,
        peakDailyGenerationDate=int(site_midnight.replace(day=19).timestamp()),
        kwh_kwp=1.8,
        solarPVInstalled="3 kW",
        inverterRating=3,
    )
    client.async_get_pv_string_trend.return_value = {
        metric: [
            {
                field: [
                    {"time": start - 300, metric: "9999"},
                    {"time": start + 300, metric: value},
                    {"time": start + 600, metric: "garbled"},
                ]
            },
            {field: [{"time": start + 300, metric: "0"}]},
        ]
        for metric, field, value in (
            ("voltage", "instantiatepVVoltage", "252.9"),
            ("current", "instantiatepVCurrent", "6.1"),
            ("power", "instantiatepVPower", "1.45"),
        )
    }
    client.async_get_pv_string_trend.return_value["connectedStringCount"] = 1
    with patch(
        "custom_components.syncx.coordinator.local_midnight", return_value=site_midnight
    ):
        await setup_entry(hass)

    for key, value in {
        "generation_yesterday": "5.5",
        "generation_this_month": "187.7",
        "generation_this_year": "1455.8",
        "best_daily_generation": "19.4",
        "specific_yield_today": "1.8",
        "connected_pv_strings": "1",
        "installed_pv_capacity": "3.0",
        "rated_inverter_power": "3.0",
        "pv_string_1_peak_voltage_today": "252.9",
        "pv_string_1_peak_current_today": "6.1",
        "pv_string_1_peak_power_today": "1450.0",
    }.items():
        state = hass.states.get(f"sensor.test_plant_{key}")
        assert state is not None, key
        assert state.state == value, key

    assert (
        hass.states.get("sensor.test_plant_best_daily_generation").attributes["date"]
        == "2026-12-19"
    )
    assert hass.states.get("sensor.test_plant_pv_string_2_peak_power_today") is None
    client.async_get_generation_range.assert_has_awaits(
        [
            call("plant-1", int(site_midnight.replace(day=1).timestamp()), start),
            call(
                "plant-1", int(site_midnight.replace(month=1, day=1).timestamp()), start
            ),
        ]
    )
    client.async_get_pv_string_trend.assert_awaited_once_with("plant-1", start)


async def test_thinkpower_history_recovers_and_rolls_over(
    hass: HomeAssistant, mock_client, thinkpower_stats
) -> None:
    """Reuse good same-day totals during outages and clear old-day values."""
    midnight = datetime(2026, 12, 26, tzinfo=ZoneInfo("Asia/Kolkata"))
    client = mock_client.return_value
    client.async_get_generation_range.return_value = {"dateRangeSumGenerations": 120.5}
    with patch(
        "custom_components.syncx.coordinator.local_midnight", return_value=midnight
    ) as site_day:
        entry = await setup_entry(hass)
        coordinator = entry.runtime_data
        await coordinator.async_refresh()
        assert client.async_get_generation_range.await_count == 2

        client.async_get_generation_range.side_effect = SyncXConnectionError(
            "optional fetch failed"
        )
        coordinator._history_refresh_after = 0
        await coordinator.async_refresh()
        assert client.async_get_generation_range.await_count == 4
        assert (
            hass.states.get("sensor.test_plant_generation_this_month").state == "120.5"
        )
        assert hass.states.get("sensor.test_plant_grid_voltage").state == "210.2"

        site_day.return_value = midnight + timedelta(days=1)
        await coordinator.async_refresh()
        assert client.async_get_generation_range.await_count == 6
        assert (
            hass.states.get("sensor.test_plant_generation_this_month").state
            == STATE_UNKNOWN
        )


async def test_thinkpower_backfills_solar_generation(
    recorder_mock, hass: HomeAssistant, mock_client, thinkpower_stats
) -> None:
    """Backfill the Energy source and keep old days when a refresh omits them."""
    zone = ZoneInfo("Asia/Kolkata")
    first_day = datetime(2026, 8, 23, tzinfo=zone)
    missing_day = first_day + timedelta(days=1)
    today = first_day + timedelta(days=2)
    client = mock_client.return_value
    client.async_get_plant.return_value = {
        "timeZone": zone.key,
        "plantName": "Test Plant",
        "installationDate": int((first_day + timedelta(hours=10)).timestamp()),
    }
    generations = [
        {"date": int(today.timestamp()), "generation": "2.4"},
        {"date": int(first_day.timestamp()), "generation": "7.0"},
        {"date": int(missing_day.timestamp()), "generation": "invalid"},
    ]

    def generation_range(plant_id, start, end):
        if start == int(first_day.timestamp()):
            return {"generations": generations}
        return {"dateRangeSumGenerations": 9.4}

    client.async_get_generation_range.side_effect = generation_range
    statistic_id = "syncx:plant_1_solar_generation_kwh"

    async def read_history():
        committed = hass.loop.create_future()
        recorder_mock.queue_task(SynchronizeTask(committed))
        await committed
        result = await recorder_mock.async_add_executor_job(
            statistics_during_period,
            hass,
            first_day.astimezone(UTC) - timedelta(hours=2),
            None,
            {statistic_id},
            "hour",
            None,
            {"state", "sum"},
        )
        return [
            (datetime.fromtimestamp(row["start"], zone), row.get("state"), row["sum"])
            for row in result[statistic_id]
        ]

    with patch(
        "custom_components.syncx.coordinator.local_midnight", return_value=today
    ):
        entry = await setup_entry(hass)
        client.async_get_generation_range.assert_any_await(
            "plant-1", int(first_day.timestamp()), int(today.timestamp())
        )
        first_rows = [
            (first_day + timedelta(minutes=30), 7.0, 7.0),
            (today + timedelta(minutes=30), 2.4, 9.4),
        ]
        assert await read_history() == first_rows
        with patch("homeassistant.util.dt.DEFAULT_TIME_ZONE", zone):
            daily = await recorder_mock.async_add_executor_job(
                statistics_during_period,
                hass,
                first_day.astimezone(UTC),
                None,
                {statistic_id},
                "day",
                None,
                {"change"},
            )
        assert [row["change"] for row in daily[statistic_id]] == pytest.approx([7, 2.4])

        coordinator = entry.runtime_data
        generations[:] = [{"date": int(today.timestamp()), "generation": "4.2"}]
        coordinator._history_refresh_after = 0
        await coordinator.async_refresh()
        assert await read_history() == [
            first_rows[0],
            (today + timedelta(minutes=30), 4.2, 11.2),
        ]

        client.async_get_generation_range.side_effect = SyncXConnectionError(
            "history temporarily unavailable"
        )
        coordinator._history_refresh_after = 0
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        assert (await read_history())[-1] == (
            today + timedelta(minutes=30),
            4.2,
            11.2,
        )
        assert (
            hass.states.get("sensor.test_plant_lifetime_generation").state == "1472.9"
        )
