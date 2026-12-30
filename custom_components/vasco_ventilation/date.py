"""Date platform for the Vasco/Kermi Ventilation integration."""

from __future__ import annotations

from datetime import date

from homeassistant.components.date import DateEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import ventilation_devices
from .coordinator import VascoConfigEntry, VascoCoordinator
from .entity import VascoEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: VascoConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the filter replacement date for every ventilation device."""
    coordinator = entry.runtime_data
    async_add_entities(
        VascoFilterReplacedDate(coordinator, device["serial"])
        for device in ventilation_devices(coordinator.data)
    )


class VascoFilterReplacedDate(VascoEntity, DateEntity):
    """When the filters were last replaced.

    Set by the "Filter replaced" button, when the unit's filter warning
    clears, or by hand. Setting it by hand doesn't reset the warning.
    """

    _attr_translation_key = "filter_replaced"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:calendar-check"

    def __init__(self, coordinator: VascoCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial)
        self._attr_unique_id = f"{serial}_filter_replaced"

    @property
    def native_value(self) -> date | None:
        return self.coordinator.filters.replaced_on(self._serial)

    async def async_set_value(self, value: date) -> None:
        self.coordinator.filters.set_replaced_on(self._serial, value)
        # The due date and the order reminder depend on it.
        self.coordinator.async_update_listeners()
