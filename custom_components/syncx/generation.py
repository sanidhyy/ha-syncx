"""Backfill ConnectX daily solar generation into Recorder."""

from __future__ import annotations

import logging
import math
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import slugify

from .api import SyncXApiClient, SyncXAuthError, SyncXConnectionError
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
_HOUR = timedelta(hours=1)
_FALLBACK_LOOKBACK = timedelta(days=730)


def plant_timezone(value: Any) -> ZoneInfo | None:
    """Resolve the plant timezone if ConnectX supplied a valid name."""
    if isinstance(value, str) and value:
        try:
            return ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return None


def _local_date(value: Any, zone: tzinfo) -> date | None:
    """Decode a ConnectX timestamp or installation date in the plant timezone."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        timestamp = float(value)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=zone)
        return parsed.astimezone(zone).date()
    if timestamp <= 0:
        return None
    if timestamp >= 1e12:
        timestamp /= 1000
    try:
        return datetime.fromtimestamp(timestamp, zone).date()
    except (OverflowError, OSError, ValueError):
        return None


def _daily_generation(
    payload: dict[str, Any], start: datetime, end: datetime, now: datetime
) -> dict[datetime, float]:
    """Return valid daily readings assigned to the first UTC hour of each day."""
    rows = payload.get("generations")
    if not isinstance(rows, list) or start.tzinfo is None:
        return {}
    readings: dict[datetime, float] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        day = _local_date(row.get("date"), start.tzinfo)
        if day is None or not start.date() <= day <= end.date():
            continue
        raw = row.get("generation")
        if isinstance(raw, bool) or not isinstance(raw, int | float | str):
            continue
        try:
            amount = float(raw)
        except ValueError:
            continue
        if not math.isfinite(amount) or amount < 0:
            continue
        midnight = datetime.combine(day, time.min, start.tzinfo).astimezone(UTC)
        hour = midnight.replace(minute=0, second=0, microsecond=0)
        if hour < midnight:
            hour += _HOUR
        if hour <= now:
            readings[hour] = round(amount, 3)
    return readings


async def async_backfill_generation(
    hass: HomeAssistant,
    client: SyncXApiClient,
    plant_id: str,
    plant: dict[str, Any],
    midnight: datetime,
) -> None:
    """Refresh the plant's external solar statistic when Recorder is enabled."""
    if (
        "recorder" not in hass.config.components
        or midnight.tzinfo is None
        or plant_timezone(plant.get("timeZone")) is None
    ):
        return

    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.models import (
        StatisticData,
        StatisticMetaData,
    )
    from homeassistant.components.recorder.statistics import (
        async_add_external_statistics,
        statistics_during_period,
    )
    from sqlalchemy.exc import SQLAlchemyError

    first_day = _local_date(plant.get("installationDate"), midnight.tzinfo)
    if first_day is None or first_day > midnight.date():
        first_day = midnight.date() - _FALLBACK_LOOKBACK
    start = datetime.combine(first_day, time.min, midnight.tzinfo)
    statistic_id = f"{DOMAIN}:{slugify(plant_id)}_solar_generation_kwh"

    try:
        result = await client.async_get_generation_range(
            plant_id, int(start.timestamp()), int(midnight.timestamp())
        )
        fresh = _daily_generation(result, start, midnight, datetime.now(UTC))
        if not fresh:
            return

        # Keep already imported days if the service later returns an incomplete
        # range. Recompute subsequent sums when a daily reading is corrected.
        prior = await get_instance(hass).async_add_executor_job(
            statistics_during_period,
            hass,
            datetime(1970, 1, 1, tzinfo=UTC),
            None,
            {statistic_id},
            "hour",
            None,
            {"state", "sum"},
        )
        existing = {
            datetime.fromtimestamp(row["start"], UTC): (row.get("state"), row["sum"])
            for row in prior.get(statistic_id, [])
        }
        readings = {hour: values[0] for hour, values in existing.items()} | fresh
        running_sum = 0.0
        rows: list[StatisticData] = []
        for hour, amount in sorted(readings.items()):
            if amount is not None:
                running_sum = round(running_sum + amount, 3)
            if existing.get(hour) != (amount, running_sum):
                row = StatisticData(start=hour, sum=running_sum)
                if amount is not None:
                    row["state"] = amount
                rows.append(row)

        if not rows:
            return
        metadata: dict[str, Any] = {
            "has_sum": True,
            "name": f"{plant.get('plantName') or 'Luminous ConnectX'} solar generation",
            "source": DOMAIN,
            "statistic_id": statistic_id,
            "unit_class": "energy",
            "unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
        }
        try:
            from homeassistant.components.recorder.models import StatisticMeanType
        except ImportError:
            metadata["has_mean"] = False
        else:
            metadata["mean_type"] = StatisticMeanType.NONE
        async_add_external_statistics(hass, StatisticMetaData(**metadata), rows)
    except (
        SyncXAuthError,
        SyncXConnectionError,
        HomeAssistantError,
        RuntimeError,
        SQLAlchemyError,
    ) as err:
        _LOGGER.debug("Skipping ConnectX generation history this cycle: %s", err)
