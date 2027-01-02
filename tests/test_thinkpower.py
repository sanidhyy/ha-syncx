"""Regression tests for the on-grid ThinkPower telemetry format."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import call, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.components.recorder.tasks import SynchronizeTask
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.syncx.api import SyncXConnectionError
from custom_components.syncx.const import (
    CONF_SCAN_INTERVAL,
    DETAIL_REFRESH_EVERY,
    DOMAIN,
)

from .test_init import ENTRY_DATA, setup_entry


@pytest.fixture
def mock_recorder_before_hass(recorder_db_url: str) -> None:
    """Prepare the database URL before the Home Assistant fixture starts."""


@pytest.fixture
def thinkpower_stats(mock_client) -> dict:
    """Return synthetic readings in the NXI T130 single-string format."""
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
        "lifetimeGeneration": "1234.5 kWh",
        "stats": {
            "last_updated_timestamp": int(time.time()),
            "grid_state": "0",
            "input_voltage": "0",
            "gridCTCurrent": "0",
            "phase_a_voltage": "231.4",
            "solar_power": "1.018",
            "generation": "6.75",
            "totalGrid": "1.018",
            "feed_in": "1234.5",
            "pvVoltage1": "248.0",
            "pvCurrent1": "4.1",
            "pvPower1": "1.02",
            "pvVoltage2": "0.0",
            "pvCurrent2": "0.0",
            "pvPower2": "0.0",
            "stringDetailsStats": {
                "pvNames": ["PV 1"],
                "pvVoltages": ["248.0"],
                "pvCurrents": ["4.1"],
                "pvPowers": ["1.02"],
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
        "grid_voltage": "231.4",
        "solar_voltage": "248.0",
        "solar_current": "4.1",
        "solar_power": "1018.0",
        "generation_today": "6.75",
        "lifetime_generation": "1234.5",
        "pv_string_1_voltage": "248.0",
        "pv_string_1_current": "4.1",
        "pv_string_1_power": "1020.0",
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
    assert hass.states.get("sensor.test_plant_pv_string_1_power").state == "1020.0"

    stats["last_updated_timestamp"] = int(time.time()) - 7200
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.test_plant_pv_string_1_power").state == STATE_UNKNOWN
    assert hass.states.get("sensor.test_plant_grid_voltage").state == STATE_UNKNOWN
    assert hass.states.get("sensor.test_plant_lifetime_generation").state == "1234.5"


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
    site_midnight = datetime(2025, 5, 12, tzinfo=ZoneInfo("Asia/Kolkata"))
    start = int(site_midnight.timestamp())
    client = mock_client.return_value
    client.async_get_plant.return_value = {"timeZone": "Asia/Kolkata"}
    client.async_get_generation_trend.side_effect = [
        {"generation": "6.75"},
        {"generation": "8.25"},
    ]
    client.async_get_generation_range.side_effect = [
        {"dateRangeSumGenerations": 92.6},
        {"dateRangeSumGenerations": 940.25},
    ]
    thinkpower_stats.update(
        peakDailyGeneration=12.8,
        peakDailyGenerationDate=int(site_midnight.replace(day=7).timestamp()),
        kwh_kwp=1.9,
        solarPVInstalled="3.6 kW",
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
            ("voltage", "instantiatepVVoltage", "260.0"),
            ("current", "instantiatepVCurrent", "5.2"),
            ("power", "instantiatepVPower", "1.3"),
        )
    }
    client.async_get_pv_string_trend.return_value["connectedStringCount"] = 1
    with patch(
        "custom_components.syncx.coordinator.local_midnight", return_value=site_midnight
    ):
        entry = await setup_entry(hass)
        await entry.runtime_data._history_task
        await hass.async_block_till_done()

    for key, value in {
        "generation_yesterday": "8.25",
        "generation_this_month": "92.6",
        "generation_this_year": "940.25",
        "best_daily_generation": "12.8",
        "specific_yield_today": "1.9",
        "connected_pv_strings": "1",
        "installed_pv_capacity": "3.6",
        "rated_inverter_power": "3.0",
        "pv_string_1_peak_voltage_today": "260.0",
        "pv_string_1_peak_current_today": "5.2",
        "pv_string_1_peak_power_today": "1300.0",
    }.items():
        state = hass.states.get(f"sensor.test_plant_{key}")
        assert state is not None, key
        assert state.state == value, key

    assert (
        hass.states.get("sensor.test_plant_best_daily_generation").attributes["date"]
        == "2025-05-07"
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
    midnight = datetime(2025, 5, 12, tzinfo=ZoneInfo("Asia/Kolkata"))
    client = mock_client.return_value
    client.async_get_generation_range.return_value = {"dateRangeSumGenerations": 125.25}
    with patch(
        "custom_components.syncx.coordinator.local_midnight", return_value=midnight
    ) as site_day:
        entry = await setup_entry(hass)
        coordinator = entry.runtime_data
        await coordinator._history_task
        await coordinator.async_refresh()
        assert client.async_get_generation_range.await_count == 2

        client.async_get_generation_range.side_effect = SyncXConnectionError(
            "optional fetch failed"
        )
        coordinator._history_refresh_after = 0
        await coordinator.async_refresh()
        await coordinator._history_task
        assert client.async_get_generation_range.await_count == 4
        assert (
            hass.states.get("sensor.test_plant_generation_this_month").state == "125.25"
        )
        assert hass.states.get("sensor.test_plant_grid_voltage").state == "231.4"

        site_day.return_value = midnight + timedelta(days=1)
        await coordinator.async_refresh()
        await coordinator._history_task
        assert client.async_get_generation_range.await_count == 6
        assert (
            hass.states.get("sensor.test_plant_generation_this_month").state
            == STATE_UNKNOWN
        )


@pytest.mark.parametrize("live_failure", [False, True])
async def test_slow_thinkpower_calendar_history_does_not_block_live_updates(
    hass: HomeAssistant, mock_client, thinkpower_stats, live_failure: bool
) -> None:
    """Publish calendar totals separately and preserve live sensor availability."""
    midnight = datetime(2025, 5, 12, tzinfo=UTC)
    month_start = int(midnight.replace(day=1).timestamp())
    client = mock_client.return_value
    history_started = asyncio.Event()
    release_history = asyncio.Event()

    async def generation_range(plant_id, start, end):
        if start == month_start:
            history_started.set()
            await release_history.wait()
        return {"dateRangeSumGenerations": 125.25}

    client.async_get_generation_range.side_effect = generation_range
    with patch(
        "custom_components.syncx.coordinator.local_midnight", return_value=midnight
    ):
        try:
            entry = await asyncio.wait_for(setup_entry(hass), timeout=5)
            await asyncio.wait_for(history_started.wait(), timeout=5)
            coordinator = entry.runtime_data
            task = coordinator._history_task
            assert hass.states.get("sensor.test_plant_solar_power").state == "1018.0"
            month_sensor = "sensor.test_plant_generation_this_month"
            assert hass.states.get(month_sensor).state == STATE_UNKNOWN

            thinkpower_stats["stats"]["solar_power"] = "1.125"
            coordinator._history_refresh_after = 0
            await asyncio.wait_for(coordinator.async_refresh(), timeout=5)
            assert coordinator._history_task is task
            assert hass.states.get("sensor.test_plant_solar_power").state == "1125.0"

            if live_failure:
                client.async_get_stats.side_effect = SyncXConnectionError("offline")
                await coordinator.async_refresh()

            release_history.set()
            await asyncio.wait_for(task, timeout=5)
            assert coordinator.data.thinkpower_history.generation_this_month == 125.25
            assert coordinator.last_update_success is not live_failure
            assert hass.states.get(month_sensor).state == (
                STATE_UNAVAILABLE if live_failure else "125.25"
            )
        finally:
            release_history.set()


async def test_thinkpower_backfills_solar_generation(
    recorder_mock, hass: HomeAssistant, mock_client, thinkpower_stats
) -> None:
    """Backfill the Energy source and keep old days when a refresh omits them."""
    zone = ZoneInfo("Asia/Kolkata")
    first_day = datetime(2025, 4, 10, tzinfo=zone)
    missing_day = first_day + timedelta(days=1)
    today = first_day + timedelta(days=2)
    client = mock_client.return_value
    plant = {
        "plantName": "Test Plant",
        "installationDate": int((first_day + timedelta(hours=10)).timestamp()),
    }
    client.async_get_plant.return_value = plant
    generations = [
        {"date": int(today.timestamp()), "generation": "2.75"},
        {"date": int(first_day.timestamp()), "generation": "6.25"},
        {"date": int(missing_day.timestamp()), "generation": "invalid"},
    ]

    def generation_range(plant_id, start, end):
        if start == int(first_day.timestamp()):
            return {"generations": generations}
        return {"dateRangeSumGenerations": 9.0}

    client.async_get_generation_range.side_effect = generation_range
    statistic_id = "syncx:plant_1_solar_generation_kwh"

    async def read_history(coordinator):
        await coordinator._generation_backfill_task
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
        "custom_components.syncx.coordinator.local_midnight",
        side_effect=lambda name: today.replace(tzinfo=ZoneInfo(name) if name else UTC),
    ):
        entry = await setup_entry(hass)
        coordinator = entry.runtime_data
        await coordinator._history_task
        assert client.async_get_generation_range.await_count == 2
        assert hass.states.get("sensor.test_plant_solar_power").state == "1018.0"

        assert coordinator._generation_backfill_task is None
        client.async_get_plant.return_value = plant | {"timeZone": zone.key}
        coordinator._poll_count = DETAIL_REFRESH_EVERY
        await coordinator.async_refresh()
        first_rows = [
            (first_day + timedelta(minutes=30), 6.25, 6.25),
            (today + timedelta(minutes=30), 2.75, 9.0),
        ]
        assert await read_history(coordinator) == first_rows
        client.async_get_generation_range.assert_any_await(
            "plant-1", int(first_day.timestamp()), int(today.timestamp())
        )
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
        assert [row["change"] for row in daily[statistic_id]] == pytest.approx(
            [6.25, 2.75]
        )

        for incomplete_plant in (plant, plant | {"timeZone": "Invalid/Zone"}):
            client.async_get_plant.return_value = incomplete_plant
            coordinator._poll_count = DETAIL_REFRESH_EVERY
            coordinator._generation_refresh_after = 0
            await coordinator.async_refresh()
            assert coordinator.last_update_success
            assert coordinator.data.plant["timeZone"] == zone.key
            assert await read_history(coordinator) == first_rows

        generations[:] = [{"date": int(today.timestamp()), "generation": "4.5"}]
        coordinator._generation_refresh_after = 0
        await coordinator.async_refresh()
        assert await read_history(coordinator) == [
            first_rows[0],
            (today + timedelta(minutes=30), 4.5, 10.75),
        ]

        client.async_get_generation_range.side_effect = SyncXConnectionError(
            "history temporarily unavailable"
        )
        coordinator._generation_refresh_after = 0
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        assert (await read_history(coordinator))[-1] == (
            today + timedelta(minutes=30),
            4.5,
            10.75,
        )
        assert (
            hass.states.get("sensor.test_plant_lifetime_generation").state == "1234.5"
        )


async def test_thinkpower_backfill_does_not_block_live_updates(
    recorder_mock, hass: HomeAssistant, mock_client, thinkpower_stats
) -> None:
    """A slow import leaves setup and refresh usable and is cancelled on unload."""
    first_day = datetime(2025, 4, 10, tzinfo=UTC)
    client = mock_client.return_value
    client.async_get_plant.return_value = {
        "timeZone": "UTC",
        "plantName": "Test Plant",
        "installationDate": int(first_day.timestamp()),
    }
    backfill_started = asyncio.Event()
    release_backfill = asyncio.Event()

    async def generation_range(plant_id, start, end):
        if start == int(first_day.timestamp()):
            backfill_started.set()
            await release_backfill.wait()
        return {}

    client.async_get_generation_range.side_effect = generation_range
    try:
        entry = await asyncio.wait_for(setup_entry(hass), timeout=5)
        await asyncio.wait_for(backfill_started.wait(), timeout=5)
        coordinator = entry.runtime_data
        task = coordinator._generation_backfill_task
        assert not task.done()
        assert hass.states.get("sensor.test_plant_solar_power").state == "1018.0"

        thinkpower_stats["stats"]["solar_power"] = "1.125"
        coordinator._generation_refresh_after = 0
        await asyncio.wait_for(coordinator.async_refresh(), timeout=5)
        assert hass.states.get("sensor.test_plant_solar_power").state == "1125.0"
        assert coordinator._generation_backfill_task is task

        assert await hass.config_entries.async_unload(entry.entry_id)
        assert task.cancelled()
    finally:
        release_backfill.set()
