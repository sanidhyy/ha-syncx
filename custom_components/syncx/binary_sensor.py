"""Binary sensor platform for Luminous ConnectX."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import SyncXConfigEntry
from .const import (
    BATTERY_ENTITY_KEYS,
    FLOW_BATTERY_TO_CENTER,
    FLOW_CENTER_TO_BATTERY,
    FLOW_SOLAR_TO_CENTER,
)
from .coordinator import SyncXData
from .entity import SyncXEntity


@dataclass(frozen=True, kw_only=True)
class SyncXBinarySensorDescription(BinarySensorEntityDescription):
    """Describes one Luminous ConnectX binary sensor."""

    value_fn: Callable[[SyncXData], bool | None]


def _grid_available(data: SyncXData) -> bool | None:
    """Report AC presence using the model's grid telemetry."""
    if data.is_thinkpower_grid_tie:
        voltage = data.grid_voltage
        return None if voltage is None else voltage > 0
    state = data.stat("grid_state")
    return None if state is None else str(state) == "1"


def _solar_producing(data: SyncXData) -> bool | None:
    """Use measured solar output when the inverter has no solar-state flag."""
    if data.is_thinkpower_grid_tie:
        power = data.solar_power_kw
        return None if power is None else power > 0
    state = data.stat("solar_state")
    return None if state is None else str(state) == "1"


def _grid_flow(data: SyncXData, direction: str) -> bool | None:
    """Report the measured direction, if this inverter can determine it."""
    if data.is_thinkpower_grid_tie and data.grid_direction == "unknown":
        return None
    return data.grid_direction == direction


BINARY_SENSORS: tuple[SyncXBinarySensorDescription, ...] = (
    SyncXBinarySensorDescription(
        key="online",
        translation_key="online",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.online,
    ),
    SyncXBinarySensorDescription(
        key="grid_available",
        translation_key="grid_available",
        device_class=BinarySensorDeviceClass.POWER,
        value_fn=_grid_available,
    ),
    SyncXBinarySensorDescription(
        key="solar_producing",
        translation_key="solar_producing",
        device_class=BinarySensorDeviceClass.POWER,
        value_fn=_solar_producing,
    ),
    SyncXBinarySensorDescription(
        key="battery_charging",
        translation_key="battery_charging",
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
        value_fn=lambda d: d.flows.get(FLOW_CENTER_TO_BATTERY),
    ),
    SyncXBinarySensorDescription(
        key="battery_discharging",
        translation_key="battery_discharging",
        value_fn=lambda d: d.flows.get(FLOW_BATTERY_TO_CENTER),
    ),
    SyncXBinarySensorDescription(
        key="exporting_to_grid",
        translation_key="exporting_to_grid",
        # Resolved direction rather than the raw flow code, so this stays right
        # on the samples the vendor's own lookup table has no entry for.
        value_fn=lambda d: _grid_flow(d, "export"),
    ),
    SyncXBinarySensorDescription(
        key="importing_from_grid",
        translation_key="importing_from_grid",
        value_fn=lambda d: _grid_flow(d, "import"),
    ),
    SyncXBinarySensorDescription(
        key="solar_contributing",
        translation_key="solar_contributing",
        value_fn=lambda d: d.flows.get(FLOW_SOLAR_TO_CENTER),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SyncXConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the binary sensor platform."""
    coordinator = entry.runtime_data
    async_add_entities(
        SyncXBinarySensor(coordinator, description)
        for description in BINARY_SENSORS
        if not coordinator.data.is_thinkpower_grid_tie
        or description.key not in BATTERY_ENTITY_KEYS
    )


class SyncXBinarySensor(SyncXEntity, BinarySensorEntity):
    """A single on or off state derived from the plant."""

    entity_description: SyncXBinarySensorDescription

    @property
    def is_on(self) -> bool | None:
        """Return the current state."""
        return self.entity_description.value_fn(self.data)
