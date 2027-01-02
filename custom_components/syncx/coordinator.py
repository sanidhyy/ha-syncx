"""Polling coordinator for a single Luminous ConnectX plant."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, UnitOfPower
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util.unit_conversion import PowerConverter

from .api import SyncXApiClient, SyncXAuthError, SyncXConnectionError
from .battery import SocEstimator, SocEstimatorConfig, SocResult, parse_curve
from .const import (
    ALL_FLOWS,
    ANIMATION_FLOW_MAP,
    BATTERY_HISTORY_SPAN,
    BATTERY_MATCH_TOLERANCE,
    CONF_BATTERY_POWER_ENTITY,
    CONF_INVERTER_EFFICIENCY,
    CONF_PLANT_ID,
    CONF_POWER_FACTOR,
    CONF_SCAN_INTERVAL,
    CONF_SOC_CELLS,
    CONF_SOC_CURVE,
    CONF_SOC_ENABLED,
    CONF_SOC_RESISTANCE,
    CONF_SOC_SMOOTHING,
    DEFAULT_INVERTER_EFFICIENCY,
    DEFAULT_POWER_FACTOR,
    DEFAULT_SCAN_INTERVAL_MINUTES,
    DEFAULT_SOC_CELLS,
    DEFAULT_SOC_CURVE,
    DEFAULT_SOC_ENABLED,
    DEFAULT_SOC_RESISTANCE,
    DEFAULT_SOC_SMOOTHING,
    DETAIL_REFRESH_EVERY,
    DOMAIN,
    GRID_DEADBAND_W,
    STALE_AFTER,
)
from .generation import async_backfill_generation, plant_timezone

_LOGGER = logging.getLogger(__name__)
_HISTORY_REFRESH_SECONDS = 30 * 60
_HISTORY_REQUEST_TIMEOUT = 30

_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")
_PV_STRING_NAME = re.compile(r"PV\s*([1-9]\d*)", re.IGNORECASE)


def to_float(value: Any) -> float | None:
    """Coerce an API value to a float, tolerating units and null strings.

    The service mixes bare numbers, numeric strings and strings with a unit
    appended such as ``"940.1 kWh"`` or ``"670.48 kg CO2e"``. It also spells a
    missing value as the literal text ``"null kWh"``.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    if not isinstance(value, str):
        return None

    text = value.strip()
    if not text or text.lower().startswith("null"):
        return None

    match = _NUMBER.search(text)
    if not match:
        return None
    number = float(match.group())
    return number if math.isfinite(number) else None


def to_int(value: Any) -> int | None:
    """Coerce an API value to an int."""
    result = to_float(value)
    return None if result is None else int(result)


def duration_to_minutes(value: Any) -> float | None:
    """Convert an ``H:MM`` backup duration to minutes."""
    if not isinstance(value, str) or ":" not in value:
        return None
    hours_text, _, minutes_text = value.partition(":")
    try:
        return float(int(hours_text) * 60 + int(minutes_text))
    except ValueError:
        return None


def _load_power_watts(data: SyncXData, power_factor: float) -> float | None:
    """Return the household load in watts.

    Built from the inverter's own primary measurements, output current and
    output voltage, rather than from the load figure the service publishes.
    That figure is these same two numbers multiplied by a fixed 0.8, so
    computing it here reproduces it exactly at the default power factor while
    letting a truer one be set.

    Falls back to the published figure on hardware that does not report the
    output current and voltage.
    """
    amps = to_float(data.stat("inverterCurrent"))
    volts = to_float(data.top("outputVoltage"))
    if amps is not None and volts is not None:
        return round(amps * volts * power_factor, 1)

    published = to_float(data.stat("consumptionValue"))
    return None if published is None else round(published * 1000.0, 1)


def _inverter_battery_watts(data: SyncXData) -> float | None:
    """Return battery power from the inverter's own current readings."""
    volts = to_float(data.top("batteryVoltage"))
    if volts is None:
        return None
    charging = to_float(data.stat("charging_current")) or 0.0
    discharging = to_float(data.stat("discharge")) or 0.0
    return round(volts * (charging - discharging), 1)


def _scan_interval(entry: ConfigEntry) -> timedelta:
    """Return the configured poll interval, clamped to a sane range."""
    minutes = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL_MINUTES)
    try:
        minutes = float(minutes)
    except (TypeError, ValueError):
        minutes = DEFAULT_SCAN_INTERVAL_MINUTES
    minutes = min(max(minutes, 1), 30)
    return timedelta(minutes=minutes)


def _grid_power_watts(data: SyncXData, efficiency: float = 1.0) -> float | None:
    """Return grid power in watts, positive importing and negative exporting.

    This comes from the inverter's own solar, load and battery figures rather
    than from its grid current transformer. The CT reading does not reconcile
    with the rest of the same sample: it runs 200 to 1200 W above the balance,
    and neither treating it as import nor as export produces the load the
    inverter itself reports. It most likely clamps the whole incoming mains
    rather than the inverter's grid port, which would also explain an air
    conditioner metering more energy than the inverter ever measured.

    The balance is self consistent by construction, so the flow always adds up:
    solar = home + battery + grid.

    ``solar_power`` is measured on the DC side -- it equals ``pvCurrent`` times
    ``solarVoltage`` exactly -- while the load is AC, so the two are not
    directly comparable. ``efficiency`` converts the solar figure to its AC
    equivalent before the subtraction; at 1.0 no correction is applied and
    export reads high by whatever the inverter loses in conversion.

    The load carries an approximation of its own: the service derives it as
    output current times output voltage times a fixed 0.8, so it assumes a
    power factor rather than measuring one. Nothing in the API can correct for
    that.

    The CT is still published as a raw current and voltage for anyone who
    wants it.

    When the mains is absent the inverter is islanded and there is no grid port
    to cross, so the balance is forced to zero rather than being trusted. Off
    grid the residual of solar, load and battery is pure estimation error -- the
    assumed power factor, the conversion efficiency, sensor noise -- and left
    alone it reads as a phantom export even though nothing is connected.
    """
    grid_state = data.stat("grid_state")
    if grid_state is not None and str(grid_state) == "0":
        return 0.0

    solar = to_float(data.stat("solar_power"))
    if solar is None or data.load_power is None:
        return None
    load = data.load_power / 1000.0

    if data.battery_power is None:
        return None
    battery_kw = data.battery_power / 1000.0

    # Positive surplus is energy the house and battery did not take.
    surplus_kw = solar * efficiency - load - battery_kw
    return round(-surplus_kw * 1000.0, 1)


def _grid_direction(power: float | None) -> str:
    """Return which way power is crossing the meter."""
    if power is None:
        return "unknown"
    if power > GRID_DEADBAND_W:
        return "import"
    if power < -GRID_DEADBAND_W:
        return "export"
    return "idle"


def local_midnight(timezone_name: str | None) -> datetime:
    """Return midnight today in the plant timezone.

    The trend endpoints reject an ISO date and expect the same local midnight
    epoch the web dashboard sends. The site record carries its own timezone, so
    that is preferred over the Home Assistant one.
    """
    tzinfo = plant_timezone(timezone_name) or UTC
    return datetime.now(tzinfo).replace(hour=0, minute=0, second=0, microsecond=0)


@dataclass(frozen=True, slots=True)
class PVString:
    """Measurements for one PV input."""

    voltage: float | None
    current: float | None
    power_kw: float | None


def _pv_strings(data: SyncXData) -> dict[int, PVString]:
    """Read the named PV inputs, falling back to active numbered channels."""
    details = data.stat("stringDetailsStats")
    if not isinstance(details, dict):
        details = {}

    names = details.get("pvNames")
    named_inputs: dict[int, int] = {}
    if isinstance(names, list):
        for index, name in enumerate(names):
            match = (
                _PV_STRING_NAME.fullmatch(name.strip())
                if isinstance(name, str)
                else None
            )
            if match:
                named_inputs[int(match[1])] = index

    def reading(array: str, field: str, number: int, index: int | None) -> float | None:
        values = details.get(array)
        if index is not None and isinstance(values, list) and index < len(values):
            value = to_float(values[index])
            if value is not None:
                return value
        return to_float(data.stat(f"{field}{number}"))

    strings = {}
    for number in named_inputs or range(1, 4):
        index = named_inputs.get(number)
        string = PVString(
            voltage=reading("pvVoltages", "pvVoltage", number, index),
            current=reading("pvCurrents", "pvCurrent", number, index),
            power_kw=reading("pvPowers", "pvPower", number, index),
        )
        # The flattened fields include zero-filled slots for unused inputs.
        if index is not None or any((string.voltage, string.current, string.power_kw)):
            strings[number] = string

    return strings


def _pv_string_peaks(trend: dict[str, Any], midnight: datetime) -> dict[int, PVString]:
    """Read the highest valid sample per channel on the requested local day."""
    day_start = midnight.timestamp()
    day_end = (midnight + timedelta(days=1)).timestamp()
    peaks: dict[int, dict[str, float]] = {}
    for metric, series_field, member in (
        ("voltage", "instantiatepVVoltage", "voltage"),
        ("current", "instantiatepVCurrent", "current"),
        ("power", "instantiatepVPower", "power_kw"),
    ):
        channels = trend.get(metric)
        if not isinstance(channels, list):
            continue
        for number, channel in enumerate(channels, start=1):
            samples = channel.get(series_field) if isinstance(channel, dict) else None
            if not isinstance(samples, list):
                continue
            values = []
            for sample in samples:
                if not isinstance(sample, dict):
                    continue
                timestamp = to_float(sample.get("time"))
                value = to_float(sample.get(metric))
                if (
                    timestamp is not None
                    and day_start <= timestamp < day_end
                    and value is not None
                    and value >= 0
                ):
                    values.append(value)
            if values:
                peaks.setdefault(number, {})[member] = max(values)

    # Unused slots return a full day of zero-filled series.
    return {
        number: PVString(
            values.get("voltage"), values.get("current"), values.get("power_kw")
        )
        for number, values in peaks.items()
        if any(values.values())
    }


@dataclass(frozen=True, slots=True)
class ThinkPowerHistory:
    """Calendar totals and PV peaks from the supplementary endpoints."""

    generation_yesterday: float | None = None
    generation_this_month: float | None = None
    generation_this_year: float | None = None
    connected_pv_strings: int | None = None
    pv_peaks: dict[int, PVString] = field(default_factory=dict)


@dataclass
class SyncXData:
    """Everything one poll produced, normalised for the entity layer."""

    stats: dict[str, Any] = field(default_factory=dict)
    plant: dict[str, Any] = field(default_factory=dict)
    battery: dict[str, Any] = field(default_factory=dict)
    inverter: dict[str, Any] = field(default_factory=dict)
    solar: dict[str, Any] = field(default_factory=dict)
    logger: dict[str, Any] = field(default_factory=dict)
    generation_trend: dict[str, Any] = field(default_factory=dict)
    consumption_trend: dict[str, Any] = field(default_factory=dict)
    alerts: list[dict[str, Any]] = field(default_factory=list)
    flows: dict[str, bool] = field(default_factory=dict)
    pv_strings: dict[int, PVString] = field(default_factory=dict)
    thinkpower_history: ThinkPowerHistory = field(default_factory=ThinkPowerHistory)
    load_power: float | None = None
    battery_power: float | None = None
    battery_power_source: str = "inverter"
    grid_power: float | None = None
    grid_direction: str = "unknown"
    soc: SocResult | None = None
    online: bool = False
    last_updated: datetime | None = None

    @property
    def inner(self) -> dict[str, Any]:
        """Return the nested live readings block of the stats payload."""
        inner = self.stats.get("stats")
        return inner if isinstance(inner, dict) else {}

    def stat(self, key: str) -> Any:
        """Return a value from the nested live readings block."""
        return self.inner.get(key)

    def top(self, key: str) -> Any:
        """Return a value from the top level of the stats payload."""
        return self.stats.get(key)

    @property
    def is_thinkpower_grid_tie(self) -> bool:
        """Identify the batteryless ThinkPower telemetry format."""
        inverter_type = self.top("inverterType")
        return (
            isinstance(inverter_type, str)
            and inverter_type.strip().casefold() == "thinkpower"
        )

    @property
    def grid_voltage(self) -> float | None:
        """Return grid voltage using the field for this inverter."""
        if self.is_thinkpower_grid_tie:
            return to_float(self.stat("phase_a_voltage")) if self.online else None
        return to_float(self.stat("input_voltage"))

    @property
    def solar_power_kw(self) -> float | None:
        """Return solar power from a usable sample."""
        if self.is_thinkpower_grid_tie and not self.online:
            return None
        return to_float(self.stat("solar_power"))

    @property
    def single_pv_string(self) -> PVString | None:
        """Return the only active or advertised input for the legacy sensors."""
        if self.online and len(self.pv_strings) == 1:
            return next(iter(self.pv_strings.values()))
        return None


class SyncXCoordinator(DataUpdateCoordinator[SyncXData]):
    """Polls one plant on a fixed interval and derives its state."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: SyncXApiClient,
    ) -> None:
        """Initialise the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} {entry.data.get(CONF_PLANT_ID)}",
            update_interval=_scan_interval(entry),
            config_entry=entry,
        )
        self.client = client
        self.plant_id: str = entry.data[CONF_PLANT_ID]
        self._poll_count = 0
        self._details: dict[str, dict[str, Any]] = {}
        self._thinkpower_history = ThinkPowerHistory()
        self._history_day: datetime | None = None
        self._history_refresh_after = 0.0
        self._history_task: asyncio.Task[None] | None = None
        self._generation_refresh_after = 0.0
        self._generation_backfill_task: asyncio.Task[None] | None = None
        self._applied_options = entry.options
        self._estimator: SocEstimator | None = None
        self._soc_enabled = True
        self._efficiency = DEFAULT_INVERTER_EFFICIENCY
        self._power_factor = DEFAULT_POWER_FACTOR
        self._battery_entity: str | None = None
        self._battery_history: deque[tuple[datetime, float]] = deque(maxlen=4000)
        self._unsub_battery: CALLBACK_TYPE | None = None
        self.config_entry.async_on_unload(self._stop_watching_battery)

    def _configure_estimator(self) -> None:
        """Build the state-of-charge estimator from the entry options."""
        options = self.config_entry.options
        self._efficiency = float(
            options.get(CONF_INVERTER_EFFICIENCY, DEFAULT_INVERTER_EFFICIENCY)
        )
        self._power_factor = float(options.get(CONF_POWER_FACTOR, DEFAULT_POWER_FACTOR))
        entity = options.get(CONF_BATTERY_POWER_ENTITY) or None
        if entity != self._battery_entity:
            self._battery_entity = entity
            self._battery_history.clear()
            self._watch_battery_entity()
        self._soc_enabled = options.get(CONF_SOC_ENABLED, DEFAULT_SOC_ENABLED)
        if not self._soc_enabled:
            self._estimator = None
            return

        raw_curve = options.get(CONF_SOC_CURVE, DEFAULT_SOC_CURVE)
        try:
            curve = parse_curve(raw_curve)
        except ValueError:
            _LOGGER.warning(
                "Stored discharge curve is unusable, falling back to the default"
            )
            curve = parse_curve(DEFAULT_SOC_CURVE)

        config = SocEstimatorConfig(
            cells=int(options.get(CONF_SOC_CELLS, DEFAULT_SOC_CELLS)),
            resistance=float(options.get(CONF_SOC_RESISTANCE, DEFAULT_SOC_RESISTANCE)),
            smoothing=float(options.get(CONF_SOC_SMOOTHING, DEFAULT_SOC_SMOOTHING)),
            curve=curve,
        )

        if self._estimator is None:
            self._estimator = SocEstimator(config)
        else:
            self._estimator.reconfigure(config)

    async def async_options_updated(self) -> None:
        """Apply new settings after the options flow saved them."""
        if self.config_entry.options == self._applied_options:
            return
        self.update_interval = _scan_interval(self.config_entry)
        if not self.data.is_thinkpower_grid_tie:
            self._configure_estimator()
        self._applied_options = self.config_entry.options
        await self.async_request_refresh()

    def _stop_watching_battery(self) -> None:
        """Cancel the current external battery subscription."""
        if self._unsub_battery is not None:
            self._unsub_battery()
            self._unsub_battery = None

    def _watch_battery_entity(self) -> None:
        """Record every reading of the external battery sensor as it arrives.

        The sensor updates continuously while the solar service only refreshes
        every few minutes, so its readings are buffered and matched against the
        inverter's own timestamp later rather than being read at poll time.
        """
        self._stop_watching_battery()

        if not self._battery_entity:
            return

        @callback
        def _record(event) -> None:
            state = event.data.get("new_state")
            if state is None:
                return
            try:
                power = float(state.state)
            except ValueError:
                return
            unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT, UnitOfPower.WATT)
            if not isinstance(unit, str) or unit not in PowerConverter.VALID_UNITS:
                return
            watts = PowerConverter.convert(power, unit, UnitOfPower.WATT)
            if not math.isfinite(watts):
                return
            self._battery_history.append((state.last_updated, watts))
            cutoff = datetime.now(tz=UTC) - BATTERY_HISTORY_SPAN
            while self._battery_history and self._battery_history[0][0] < cutoff:
                self._battery_history.popleft()

        self._unsub_battery = async_track_state_change_event(
            self.hass, [self._battery_entity], _record
        )

    def _aligned_battery_watts(self, reading_time: datetime | None) -> float | None:
        """Return the buffered battery reading closest to the given moment."""
        if reading_time is None or not self._battery_history:
            return None
        when, watts = min(self._battery_history, key=lambda s: abs(s[0] - reading_time))
        if abs(when - reading_time) > BATTERY_MATCH_TOLERANCE:
            return None
        return watts

    def _battery_watts(self, data: SyncXData) -> float | None:
        """Return battery power in watts, positive while charging.

        An external sensor is used when one is configured, because the
        inverter's own current reading sits at zero below a few amps. On the
        reference system it reported no current at all while the battery
        management system measured 9 A going in, which was enough to put the
        grid figure on the wrong side of zero.

        Falls back to the inverter's own reading when the external sensor is
        missing or unavailable, so losing it degrades accuracy rather than
        breaking the integration.
        """
        if self._battery_entity:
            aligned = self._aligned_battery_watts(data.last_updated)
            if aligned is not None:
                data.battery_power_source = "bms"
                return aligned
            _LOGGER.debug(
                "No %s reading within %s of the inverter timestamp %s, using the "
                "inverter's own figure instead",
                self._battery_entity,
                BATTERY_MATCH_TOLERANCE,
                data.last_updated,
            )

        data.battery_power_source = "inverter"
        return _inverter_battery_watts(data)

    async def _optional(self, awaitable, label: str):
        """Await a supplementary fetch, logging and swallowing its failures.

        Authentication failures are re-raised so the caller can still open the
        reauth flow; only connection level problems are treated as skippable.
        """
        try:
            return await awaitable
        except SyncXAuthError:
            raise
        except SyncXConnectionError as err:
            _LOGGER.debug("Skipping %s this cycle: %s", label, err)
            return None

    @callback
    def _schedule_thinkpower_history(self, midnight: datetime) -> None:
        """Refresh calendar and PV history independently of live telemetry."""
        now = time.monotonic()
        task = self._history_task
        if midnight == self._history_day:
            if now < self._history_refresh_after or (
                task is not None and not task.done()
            ):
                return
        else:
            if task is not None and not task.done():
                task.cancel()
            self._history_day = midnight
            self._thinkpower_history = ThinkPowerHistory()

        self._history_refresh_after = now + _HISTORY_REFRESH_SECONDS
        self._history_task = self.config_entry.async_create_background_task(
            self.hass,
            self._async_refresh_thinkpower_history(midnight),
            f"{self.name} calendar and PV history",
            eager_start=False,
        )

    async def _async_refresh_thinkpower_history(self, midnight: datetime) -> None:
        """Fetch supplementary readings and publish them with the latest poll."""

        async def fetch(awaitable, label: str) -> dict[str, Any]:
            try:
                async with asyncio.timeout(_HISTORY_REQUEST_TIMEOUT):
                    return await awaitable
            except (SyncXAuthError, SyncXConnectionError, TimeoutError) as err:
                _LOGGER.debug("Skipping %s this cycle: %s", label, err)
                return {}

        previous = self._thinkpower_history
        yesterday = previous.generation_yesterday
        if yesterday is None:
            trend = await fetch(
                self.client.async_get_generation_trend(
                    self.plant_id, int((midnight - timedelta(days=1)).timestamp())
                ),
                "yesterday's generation",
            )
            yesterday = to_float(trend.get("generation"))

        async def generation_total(
            start: datetime, cached: float | None
        ) -> float | None:
            trend = await fetch(
                self.client.async_get_generation_range(
                    self.plant_id, int(start.timestamp()), int(midnight.timestamp())
                ),
                "calendar generation totals",
            )
            total = to_float(trend.get("dateRangeSumGenerations"))
            return cached if total is None else total

        this_month = midnight.replace(day=1)
        this_year = this_month.replace(month=1)
        month_total = await generation_total(this_month, previous.generation_this_month)
        year_total = (
            month_total
            if this_month == this_year
            else await generation_total(this_year, previous.generation_this_year)
        )
        pv_trend = await fetch(
            self.client.async_get_pv_string_trend(
                self.plant_id, int(midnight.timestamp())
            ),
            "PV string history",
        )
        connected_pv_strings = pv_trend.get("connectedStringCount")
        history = ThinkPowerHistory(
            connected_pv_strings=(
                connected_pv_strings
                if type(connected_pv_strings) is int and connected_pv_strings >= 0
                else previous.connected_pv_strings
            ),
            generation_yesterday=yesterday,
            generation_this_month=month_total,
            generation_this_year=year_total,
            pv_peaks=_pv_string_peaks(pv_trend, midnight) or previous.pv_peaks,
        )
        if self._history_day != midnight or history == previous:
            return
        self._thinkpower_history = history
        if self.data is not None and self.data.is_thinkpower_grid_tie:
            # A history update should preserve the live poll's status and interval.
            self.data = replace(self.data, thinkpower_history=history)
            self.async_update_listeners()

    @callback
    def _schedule_generation_backfill(
        self, plant: dict[str, Any], midnight: datetime
    ) -> None:
        """Refresh Recorder history in an entry-owned background task."""
        if (
            "recorder" not in self.hass.config.components
            or plant_timezone(plant.get("timeZone")) is None
        ):
            return
        now = time.monotonic()
        task = self._generation_backfill_task
        if now < self._generation_refresh_after or (
            task is not None and not task.done()
        ):
            return

        self._generation_refresh_after = now + _HISTORY_REFRESH_SECONDS
        self._generation_backfill_task = self.config_entry.async_create_background_task(
            self.hass,
            async_backfill_generation(
                self.hass, self.client, self.plant_id, plant, midnight
            ),
            f"{self.name} generation backfill",
            eager_start=False,
        )

    async def _async_update_data(self) -> SyncXData:
        """Fetch one round of data for the configured plant."""
        try:
            stats = await self.client.async_get_stats(self.plant_id)
            if not stats:
                raise UpdateFailed("ConnectX returned no plant statistics")

            # A partial refresh must not switch the plant to hybrid decoding.
            if not stats.get("inverterType") and self.data is not None:
                stats = stats | {"inverterType": self.data.top("inverterType")}
            data = SyncXData(stats=stats.copy())
            if self._poll_count == 0 and not data.is_thinkpower_grid_tie:
                self._configure_estimator()

            # Site, battery bank and hardware records change rarely, so they are
            # only re-read every so often rather than on every five minute poll.
            if self._poll_count % DETAIL_REFRESH_EVERY == 0 or not self._details:
                plant = await self.client.async_get_plant(self.plant_id)
                # Keep the last known timezone so a partial response does not
                # move imported daily readings to different Recorder hours.
                if plant_timezone(plant.get("timeZone")) is None:
                    previous_zone = plant_timezone(
                        self._details.get("plant", {}).get("timeZone")
                    )
                    if previous_zone is not None:
                        plant = plant | {"timeZone": previous_zone.key}
                self._details = {
                    "plant": plant,
                    "battery": (
                        {}
                        if data.is_thinkpower_grid_tie
                        else await self.client.async_get_battery(self.plant_id)
                    ),
                    "inverter": await self.client.async_get_inverter(self.plant_id),
                    "solar": await self.client.async_get_solar(self.plant_id),
                    "logger": await self.client.async_get_data_logger(self.plant_id),
                }
            midnight = local_midnight(self._details.get("plant", {}).get("timeZone"))
            day_start = int(midnight.timestamp())

            # A missing trend or alert should leave the live readings usable.
            generation = await self._optional(
                self.client.async_get_generation_trend(self.plant_id, day_start),
                "generation trend",
            )
            consumption = (
                None
                if data.is_thinkpower_grid_tie
                else await self._optional(
                    self.client.async_get_consumption_trend(self.plant_id, day_start),
                    "consumption trend",
                )
            )
            alerts = await self._optional(
                self.client.async_get_alerts(self.plant_id), "alerts"
            )
        except SyncXAuthError as err:
            # Surfacing this as an auth failure makes Home Assistant open the
            # reauth flow rather than retrying bad credentials indefinitely.
            raise ConfigEntryAuthFailed(str(err)) from err
        except SyncXConnectionError as err:
            raise UpdateFailed(str(err)) from err

        self._poll_count += 1

        data.plant = self._details.get("plant", {})
        data.battery = self._details.get("battery", {})
        data.inverter = self._details.get("inverter", {})
        data.solar = self._details.get("solar", {})
        data.logger = self._details.get("logger", {})
        data.generation_trend = generation or {}
        data.consumption_trend = consumption or {}
        data.alerts = alerts or []

        inner = data.inner

        timestamp = to_int(inner.get("last_updated_timestamp"))
        if timestamp:
            data.last_updated = datetime.fromtimestamp(timestamp, tz=UTC)
            data.online = (datetime.now(tz=UTC) - data.last_updated) < STALE_AFTER

        active = ANIMATION_FLOW_MAP.get(str(stats.get("animationFlow") or ""), ())
        data.flows = {flow: flow in active for flow in ALL_FLOWS}
        if data.is_thinkpower_grid_tie:
            data.pv_strings = _pv_strings(data)
            self._schedule_thinkpower_history(midnight)
            data.thinkpower_history = self._thinkpower_history
            self._schedule_generation_backfill(data.plant, midnight)
            # The inverter's AC output does not measure the flow at the meter.
            return data

        # Match the external battery reading against the inverter timestamp.
        data.battery_power = self._battery_watts(data)
        data.load_power = _load_power_watts(data, self._power_factor)
        data.grid_power = _grid_power_watts(data, self._efficiency)
        data.grid_direction = _grid_direction(data.grid_power)

        if self._estimator is not None and data.online:
            pack_volts = to_float(stats.get("batteryVoltage"))
            if pack_volts:
                data.soc = self._estimator.estimate(
                    pack_volts,
                    to_float(inner.get("charging_current")) or 0.0,
                    to_float(inner.get("discharge")) or 0.0,
                    time.time(),
                )

        return data
