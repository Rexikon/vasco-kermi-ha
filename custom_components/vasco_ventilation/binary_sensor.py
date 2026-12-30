"""Binary sensor platform for the Vasco/Kermi Ventilation integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .api import ventilation_devices
from .const import CONF_FILTER_REMINDER_DAYS, DEFAULT_FILTER_REMINDER_DAYS
from .coordinator import VascoConfigEntry, VascoCoordinator
from .entity import VascoEntity
from .filters import filter_due


@dataclass(frozen=True, kw_only=True)
class VascoBinarySensorDescription(BinarySensorEntityDescription):
    """Describes a Vasco binary sensor and how to read it off a device dict."""

    is_on_fn: Callable[[dict[str, Any]], bool]


BINARY_SENSOR_DESCRIPTIONS: tuple[VascoBinarySensorDescription, ...] = (
    # No PROBLEM device_class: that forces HA's "OK"/"Problem" labels.
    # Custom off/on translations (e.g. No/Yes) are used instead.
    VascoBinarySensorDescription(
        key="filter_dirty",
        translation_key="filter_dirty",
        icon="mdi:air-filter",
        is_on_fn=lambda d: bool(d.get("filterDirty")),
    ),
    VascoBinarySensorDescription(
        key="fault",
        translation_key="fault",
        icon="mdi:alert-circle-outline",
        is_on_fn=lambda d: bool(d.get("faultStatus")),
    ),
    VascoBinarySensorDescription(
        key="defrost",
        translation_key="defrost",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:snowflake-melt",
        is_on_fn=lambda d: bool(d.get("defrost")),
    ),
    # Set by the Fireplace mode button (or the official app); the unit
    # clears it itself when the fireplace timer runs out.
    VascoBinarySensorDescription(
        key="fireplace_boost_active",
        translation_key="fireplace_boost_active",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:fireplace",
        is_on_fn=lambda d: bool(d.get("fireplaceModeStatus")),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: VascoConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up binary sensors for every ventilation device on the account."""
    coordinator = entry.runtime_data
    devices = ventilation_devices(coordinator.data)
    entities: list[BinarySensorEntity] = [
        VascoBinarySensor(coordinator, device["serial"], description)
        for device in devices
        for description in BINARY_SENSOR_DESCRIPTIONS
    ]
    entities.extend(VascoOrderFiltersSensor(coordinator, device["serial"]) for device in devices)
    async_add_entities(entities)


class VascoBinarySensor(VascoEntity, BinarySensorEntity):
    """A single read-only flag off a Vasco ventilation device."""

    entity_description: VascoBinarySensorDescription

    def __init__(
        self,
        coordinator: VascoCoordinator,
        serial: str,
        description: VascoBinarySensorDescription,
    ) -> None:
        super().__init__(coordinator, serial)
        self.entity_description = description
        self._attr_unique_id = f"{serial}_{description.key}"

    @property
    def is_on(self) -> bool:
        return self.entity_description.is_on_fn(self.device)


class VascoOrderFiltersSensor(VascoEntity, BinarySensorEntity):
    """On from some days before the filters are due, until they are replaced.

    Also on while the unit reports dirty filters, so it works without a
    replacement date too, only without the advance notice.
    """

    _attr_translation_key = "order_filters"
    _attr_icon = "mdi:cart-outline"

    def __init__(self, coordinator: VascoCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial)
        self._attr_unique_id = f"{serial}_order_filters"

    @property
    def is_on(self) -> bool:
        if self.device.get("filterDirty"):
            return True
        due = filter_due(self.device, self.coordinator.filters.replaced_on(self._serial))
        if due is None:
            return False
        days = self.coordinator.config_entry.options.get(
            CONF_FILTER_REMINDER_DAYS, DEFAULT_FILTER_REMINDER_DAYS
        )
        return dt_util.now().date() >= due - timedelta(days=days)
