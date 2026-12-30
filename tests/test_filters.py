"""Filter replacement date, due date and order reminder."""

from __future__ import annotations

import copy
from typing import Any
from unittest.mock import AsyncMock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.vasco_ventilation.const import CONF_FILTER_REMINDER_DAYS
from custom_components.vasco_ventilation.exceptions import VascoConnectionError

from .conftest import SERIAL

REPLACED = "date.test_unit_filters_replaced_on"
DUE = "sensor.test_unit_filter_replacement_due"
BUTTON = "button.test_unit_filters_replaced"
ORDER = "binary_sensor.test_unit_order_filters"


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _set_date(hass: HomeAssistant, value: str) -> None:
    await hass.services.async_call(
        "date", "set_value", {"entity_id": REPLACED, "date": value}, blocking=True
    )


async def _refresh(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


def _state(hass: HomeAssistant, entity_id: str) -> str:
    return hass.states.get(entity_id).state


@pytest.fixture(autouse=True)
def _half_year_filters(account_config: dict[str, Any], freezer: FrozenDateTimeFactory) -> None:
    account_config["deviceProperties"][0]["filterReplaceTime"] = 180
    freezer.move_to("2027-01-10 12:00:00+00:00")


async def test_manual_date_and_reminder(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, config_entry)
    assert [_state(hass, e) for e in (REPLACED, DUE, ORDER)] == ["unknown", "unknown", "off"]

    await _set_date(hass, "2027-01-05")
    assert [_state(hass, e) for e in (REPLACED, DUE, ORDER)] == ["2027-01-05", "2027-07-04", "off"]

    freezer.move_to("2027-06-19 12:00:00+00:00")
    await _refresh(hass, config_entry)
    assert _state(hass, ORDER) == "off"
    freezer.move_to("2027-06-20 12:00:00+00:00")
    await _refresh(hass, config_entry)
    assert _state(hass, ORDER) == "on"

    await _set_date(hass, "2027-06-20")
    assert _state(hass, ORDER) == "off"


async def test_reminder_days_option(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: AsyncMock
) -> None:
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(config_entry, options={CONF_FILTER_REMINDER_DAYS: 30})
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    await _set_date(hass, "2026-08-10")  # due 2027-02-06, in 27 days
    assert _state(hass, ORDER) == "on"


async def test_reset_warning_sets_the_date(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    account_config: dict[str, Any],
) -> None:
    account_config["deviceProperties"][0]["filterDirty"] = 1
    await _setup(hass, config_entry)
    # On without a date too; the warning by itself doesn't set one.
    assert [_state(hass, e) for e in (REPLACED, ORDER)] == ["unknown", "on"]

    # A missing value is not a reset.
    for value, expected in ((None, "unknown"), (1, "unknown"), (0, "2027-01-10")):
        config = copy.deepcopy(account_config)
        config["deviceProperties"][0]["filterDirty"] = value
        mock_client.async_get_account_configuration.return_value = config
        await _refresh(hass, config_entry)
        assert _state(hass, REPLACED) == expected
    assert _state(hass, ORDER) == "off"


async def test_date_is_stored(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
) -> None:
    await _setup(hass, config_entry)
    await _set_date(hass, "2027-01-05")
    freezer.tick(5)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    key = f"vasco_ventilation.filters.{config_entry.entry_id}"
    assert list(hass_storage[key]["data"].values()) == ["2027-01-05"]

    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert _state(hass, REPLACED) == "2027-01-05"

    assert await hass.config_entries.async_remove(config_entry.entry_id)
    assert key not in hass_storage


async def _press(hass: HomeAssistant) -> None:
    await hass.services.async_call("button", "press", {"entity_id": BUTTON}, blocking=True)


def _waiting(hass: HomeAssistant) -> bool:
    return hass.states.get(BUTTON).attributes["waiting_for_unit"]


def _dirty(client: AsyncMock, config: dict[str, Any], value: int, **fields: Any) -> None:
    config = copy.deepcopy(config)
    config["deviceProperties"][0].update(filterDirty=value, **fields)
    client.async_get_account_configuration.return_value = config


async def test_button_resets_across_midnight(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    account_config: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    await hass.config.async_set_time_zone("UTC")
    freezer.move_to("2026-12-30 23:50:46+00:00")
    account_config["deviceProperties"][0]["filterDirty"] = 1
    await _setup(hass, config_entry)
    await _press(hass)
    assert mock_client.async_write_parameter.call_args.args[2:] == ("resetAirFilterTimer", 0)
    assert _state(hass, REPLACED) == "2026-12-30"
    assert _waiting(hass)

    # The unit confirms after midnight; the date stays that of the press.
    freezer.move_to("2026-12-31 00:00:14+00:00")
    _dirty(mock_client, account_config, 0)
    await _refresh(hass, config_entry)
    assert not _waiting(hass)
    assert [_state(hass, e) for e in (REPLACED, ORDER)] == ["2026-12-30", "off"]
    assert not ir.async_get(hass).issues


async def test_button_reports_an_ignored_reset(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    account_config: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    account_config["deviceProperties"][0]["filterDirty"] = 1
    await _setup(hass, config_entry)
    await _press(hass)
    freezer.tick(31 * 60)
    await _refresh(hass, config_entry)
    issue = ("vasco_ventilation", f"filter_reset_{SERIAL}")
    assert issue in ir.async_get(hass).issues
    assert not _waiting(hass)

    _dirty(mock_client, account_config, 0)
    await _refresh(hass, config_entry)
    assert issue not in ir.async_get(hass).issues


async def test_failed_write_leaves_the_date(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: AsyncMock
) -> None:
    await _setup(hass, config_entry)
    mock_client.async_write_parameter.side_effect = VascoConnectionError("boom")
    with pytest.raises(HomeAssistantError):
        await _press(hass)
    assert _state(hass, REPLACED) == "unknown"
