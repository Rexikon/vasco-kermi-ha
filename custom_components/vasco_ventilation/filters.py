"""When the filters were replaced, and when the next ones are due.

The cloud only has a "filter dirty" flag and the replacement interval, not
the date of the last replacement, so that date is kept in Home Assistant.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN

_STORAGE_VERSION = 1


class FilterLog:
    """The last filter replacement date per unit, stored on disk.

    Not restored entity state: Home Assistant drops that after a week
    without the entity, and this has to last for months.
    """

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store: Store[dict[str, str]] = Store(
            hass, _STORAGE_VERSION, f"{DOMAIN}.filters.{entry_id}"
        )
        self._dates: dict[str, str] = {}

    async def async_load(self) -> None:
        self._dates = await self._store.async_load() or {}

    async def async_remove(self) -> None:
        await self._store.async_remove()

    def replaced_on(self, serial: str) -> date | None:
        value = self._dates.get(serial)
        return None if value is None else date.fromisoformat(value)

    def set_replaced_on(self, serial: str, value: date) -> None:
        self._dates[serial] = value.isoformat()
        self._store.async_delay_save(lambda: self._dates, 1)


def filter_due(device: dict[str, Any], replaced_on: date | None) -> date | None:
    """The replacement date plus the interval configured in the unit."""
    days = device.get("filterReplaceTime")
    if replaced_on is None or not isinstance(days, int) or days <= 0:
        return None
    return replaced_on + timedelta(days=days)
