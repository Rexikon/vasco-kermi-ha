"""DataUpdateCoordinator for the Vasco/Kermi Ventilation integration."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import VascoApiClient, find_bridge, ventilation_devices
from .const import (
    DOMAIN,
    MANUAL_DURATION_MINUTES,
    MANUAL_DURATION_PERMANENT,
    MANUAL_DURATION_UNTIL_SCHEDULE,
    MANUAL_PERMANENT,
    MANUAL_UNTIL_NEXT_SCHEDULE,
    PARAM_FILTER_RESET,
)
from .exceptions import VascoAuthError, VascoError, VascoNoDevicesError
from .filters import FilterLog

_LOGGER = logging.getLogger(__name__)

type VascoConfigEntry = ConfigEntry[VascoCoordinator]

# How long / how often to poll after a write, to reflect the change in the
# UI close to as fast as the official app does (~10s for a real success),
# without hammering the API. Independent of the regular scan_interval.
_CONFIRM_POLL_ATTEMPTS = 6
_CONFIRM_POLL_DELAY = 3

# Reconnect backoff for the live-updates connection, in seconds. A
# connection that stayed up for _LIVE_STABLE resets it to the minimum.
_LIVE_BACKOFF_MIN = 5
_LIVE_BACKOFF_MAX = 300
_LIVE_STABLE = 60
# Poll interval while every live-updates connection is up. Polling then
# only backs up the pushed values (and picks up fields the bridge doesn't
# push); it returns to the configured interval when a connection drops.
LIVE_POLL_INTERVAL = timedelta(minutes=5)

# How long the unit gets to clear the filter warning after a reset. An X425
# reports about every 10 minutes (at most 21 minutes apart over ten days).
_FILTER_RESET_TIMEOUT = 30 * 60
# A filter warning that clears this soon after the date was set belongs to
# that same replacement, so the date is kept.
_SAME_REPLACEMENT = timedelta(days=7)


def apply_value_changed(
    data: dict[str, Any], frame: dict[str, Any], mac_address: str | None = None
) -> dict[str, Any] | None:
    """Apply a bridge `valueChanged` frame to an account configuration.

    The frame names a deviceProperties entry by its index in the account's
    deviceProperties list, e.g.
    {"functionName": "valueChanged", "itemName": "deviceProperties",
     "index": 0, "parameterName": "actualFanSpeedInlet", "value": 70}.
    Only seen on single-bridge accounts so far, so it isn't known whether
    the index is account-wide or counts per bridge. mac_address, when given,
    is the MAC of the bridge the frame came from: a frame whose index points
    at a device of another bridge is dropped instead of applied to it.
    Returns the updated configuration (new dicts, the input is untouched),
    or None when the frame is something else or changes nothing.
    """
    if frame.get("functionName") != "valueChanged" or frame.get("itemName") != "deviceProperties":
        return None
    index = frame.get("index")
    parameter = frame.get("parameterName")
    devices = data.get("deviceProperties")
    if (
        not isinstance(index, int)
        or not isinstance(parameter, str)
        or not isinstance(devices, list)
        or not 0 <= index < len(devices)
    ):
        return None
    device = devices[index]
    if mac_address is not None and device.get("macAddress") != mac_address:
        _LOGGER.debug(
            "dropping %s for device %s: it belongs to another bridge than %s",
            parameter,
            index,
            mac_address,
        )
        return None
    value = frame.get("value")
    if parameter in device and device[parameter] == value:
        return None
    new_devices = list(devices)
    new_devices[index] = {**device, parameter: value}
    return {**data, "deviceProperties": new_devices}


class VascoCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polls getaccountconfiguration and mediates writes to the unit."""

    config_entry: VascoConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: VascoConfigEntry,
        client: VascoApiClient,
        update_interval: timedelta,
        filters: FilterLog,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=update_interval,
        )
        self.client = client
        self.filters = filters
        # When a filter reset was sent that the unit hasn't confirmed yet.
        self.filter_reset_sent: dict[str, float] = {}
        # Per-device choice of how long a level set from HA holds, kept by
        # the "manual level duration" select (restored across restarts).
        self.manual_duration: dict[str, str] = {}
        # Serials whose live-updates connection is currently up, out of the
        # ones a connection was started for (one per bridge).
        self.live_connected: set[str] = set()
        self._live_serials: set[str] = set()
        self._base_interval = update_interval

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            config = await self.client.async_get_account_configuration()
        except VascoAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except VascoError as err:
            raise UpdateFailed(str(err)) from err
        self._async_track_filters(config)
        return config

    @callback
    def _async_track_filters(self, config: dict[str, Any]) -> None:
        """Compare new data with the current; call before replacing self.data."""
        if self.data is None:
            return
        previous = {d.get("serial"): d for d in ventilation_devices(self.data)}
        for device in ventilation_devices(config):
            serial = device.get("serial")
            if serial is not None and serial in previous:
                self._async_track_filter(serial, previous[serial], device, time.time())

    @callback
    def _async_track_filter(
        self, serial: str, old: dict[str, Any], device: dict[str, Any], now: float
    ) -> None:
        """Follow the filter warning: note a reset, report one that failed."""
        issue_id = f"filter_reset_{serial}"
        if device.get("filterDirty") == 0:
            self.filter_reset_sent.pop(serial, None)
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            if old.get("filterDirty"):
                # Reset from here, on the unit or in the app.
                today = dt_util.now().date()
                known = self.filters.replaced_on(serial)
                if known is None or today - known > _SAME_REPLACEMENT:
                    self.filters.set_replaced_on(serial, today)
            return
        sent = self.filter_reset_sent.get(serial)
        if sent is not None and now - sent >= _FILTER_RESET_TIMEOUT:
            del self.filter_reset_sent[serial]
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="filter_reset_failed",
                translation_placeholders={"name": device.get("name") or serial},
            )

    async def async_reset_filter(self, serial: str) -> None:
        """Restart the unit's filter timer and set the date to today.

        Doesn't wait for the warning to clear like other writes do: the unit
        only reports that with its next update, up to ten minutes later.
        """
        device = self.device_by_serial(serial)
        await self._async_write(
            self.client.async_write_parameter(self.data, device, PARAM_FILTER_RESET, 0)
        )
        self.filters.set_replaced_on(serial, dt_util.now().date())
        if device.get("filterDirty"):
            self.filter_reset_sent[serial] = time.time()
        self.async_update_listeners()

    @callback
    def async_start_live_updates(self) -> None:
        """Listen for pushed changes and apply them to the data.

        Like the official app, this keeps a WebSocket open to the Vasco cloud
        server (appServerURL), which relays the frames of the user's bridge;
        nothing connects to the bridge on the local network.

        Changes then show up within a second or two, including ones made
        from the official app or the RF remote, instead of on the next poll.
        Polling keeps running as a fallback and to pick up fields that aren't
        pushed, at LIVE_POLL_INTERVAL while connected. One connection per
        bridge; the tasks end when the config entry is unloaded.
        """
        listeners: dict[str, str] = {}
        for device in ventilation_devices(self.data):
            try:
                bridge = find_bridge(self.data, device)
            except VascoError as err:
                _LOGGER.debug("no live updates for %s: %s", device.get("serial"), err)
                continue
            listeners.setdefault(str(bridge.get("bridgeToken")), device["serial"])
        for serial in listeners.values():
            self._live_serials.add(serial)
            self.config_entry.async_create_background_task(
                self.hass, self._async_live_loop(serial), f"{DOMAIN} live updates {serial}"
            )

    async def _async_live_loop(self, serial: str) -> None:
        """Keep the live-updates connection up, reconnecting with backoff."""
        backoff = _LIVE_BACKOFF_MIN
        while True:
            started = time.monotonic()
            try:
                device = self.device_by_serial(serial)
                mac_address = device.get("macAddress")
                await self.client.async_listen(
                    self.data,
                    device,
                    lambda frame, mac=mac_address: self._async_handle_frame(frame, mac),
                    lambda: self._async_live_connected(serial),
                )
                reason = "closed by the server"
            except VascoAuthError as err:
                # Polling raises reauth for bad credentials; don't hammer
                # the login endpoint from here meanwhile.
                reason = str(err)
                backoff = _LIVE_BACKOFF_MAX
            except VascoError as err:
                reason = str(err)
            except Exception:
                # Anything else would end the task for good, while
                # live_connected still claims the connection is up and
                # polling stays slowed down. Log it and reconnect instead.
                _LOGGER.exception("Unexpected error in live updates for %s", serial)
                reason = "unexpected error"
            if serial in self.live_connected:
                self.live_connected.discard(serial)
                self._async_apply_poll_interval()
                # Catch up on anything missed while the connection was down.
                await self.async_request_refresh()
            if time.monotonic() - started >= _LIVE_STABLE:
                backoff = _LIVE_BACKOFF_MIN
            _LOGGER.debug(
                "live updates for %s disconnected after %.0fs (%s); reconnecting in %ss",
                serial,
                time.monotonic() - started,
                reason,
                backoff,
            )
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, _LIVE_BACKOFF_MAX)

    @callback
    def _async_live_connected(self, serial: str) -> None:
        _LOGGER.debug("live updates for %s connected", serial)
        self.live_connected.add(serial)
        self._async_apply_poll_interval()

    @callback
    def _async_apply_poll_interval(self) -> None:
        """Poll less often while all live-updates connections are up."""
        if self._live_serials and self._live_serials <= self.live_connected:
            interval = max(self._base_interval, LIVE_POLL_INTERVAL)
        else:
            interval = self._base_interval
        if interval != self.update_interval:
            _LOGGER.debug("poll interval now %s", interval)
            self.update_interval = interval

    @callback
    def _async_handle_frame(self, frame: dict[str, Any], mac_address: str | None = None) -> None:
        """Apply one pushed frame and notify the entities.

        Sets data directly instead of async_set_updated_data(): that would
        reschedule the next poll on every frame, and frames arrive often
        enough (temperatures) that polling would never run.
        """
        if self.data is None:
            return
        updated = apply_value_changed(self.data, frame, mac_address)
        if updated is None:
            return
        self._async_track_filters(updated)
        self.data = updated
        self.async_update_listeners()

    def device_by_serial(self, serial: str) -> dict[str, Any]:
        """Look up a ventilation device in the last-known configuration."""
        for device in ventilation_devices(self.data):
            if device.get("serial") == serial:
                return device
        raise VascoNoDevicesError(f"device {serial!r} not found in account configuration")

    async def async_set_level(self, serial: str, level: int) -> None:
        """Write a new level and poll briefly to reflect it quickly."""
        device = self.device_by_serial(serial)
        manual_till = self._manual_till(serial)
        if device.get("level") == level and device.get("manualSettingActiveTill") == manual_till:
            # Nothing would change. Automations often re-send the current
            # level, and every write opens a session to the bridge (issue #5).
            _LOGGER.debug("level %s already set on %s; not writing", level, serial)
            return
        await self._async_write(self.client.async_set_level(self.data, device, level, manual_till))
        await self._async_confirm(serial, lambda d: d.get("level") == level, f"level {level}")

    def _manual_till(self, serial: str) -> int:
        """manualSettingActiveTill for a level write, from the chosen duration."""
        option = self.manual_duration.get(serial, MANUAL_DURATION_UNTIL_SCHEDULE)
        if option == MANUAL_DURATION_PERMANENT:
            return MANUAL_PERMANENT
        minutes = MANUAL_DURATION_MINUTES.get(option)
        if not minutes:
            return MANUAL_UNTIL_NEXT_SCHEDULE
        return int((time.time() + minutes * 60) * 1000)

    async def async_write_parameter(
        self,
        serial: str,
        parameter: str,
        value: int,
        confirmed: Callable[[dict[str, Any]], bool],
    ) -> None:
        """Write a raw parameter (e.g. a timed function's minutes) and poll
        briefly until `confirmed(device)` holds."""
        device = self.device_by_serial(serial)
        await self._async_write(
            self.client.async_write_parameter(self.data, device, parameter, value)
        )
        await self._async_confirm(serial, confirmed, f"{parameter}={value}")

    async def _async_write(self, write: Awaitable[None]) -> None:
        """Run a write, turning API errors into a readable HA error.

        Without this a network or auth problem surfaces as an unexpected
        exception with a stack trace instead of a message in the UI.
        """
        try:
            await write
        except VascoAuthError as err:
            self.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="auth_failed",
            ) from err
        except VascoError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="write_failed",
                translation_placeholders={"error": str(err)},
            ) from err

    async def _async_confirm(
        self,
        serial: str,
        confirmed: Callable[[dict[str, Any]], bool],
        what: str,
    ) -> None:
        """Poll briefly after a write to reflect it in the UI quickly.

        This does not raise if the unit never actually applies the write --
        that's a known, unresolved reliability limitation of the underlying
        protocol (see README), not something a HA integration can paper
        over. It logs a warning instead so the failure is visible without
        breaking the service call.
        """
        for attempt in range(_CONFIRM_POLL_ATTEMPTS):
            await asyncio.sleep(_CONFIRM_POLL_DELAY)
            try:
                config = await self.client.async_get_account_configuration()
            except VascoError as err:
                _LOGGER.debug(
                    "poll %s/%s after %s failed: %s", attempt + 1, _CONFIRM_POLL_ATTEMPTS, what, err
                )
                continue
            self._async_track_filters(config)
            self.async_set_updated_data(config)
            try:
                if confirmed(self.device_by_serial(serial)):
                    return
            except VascoNoDevicesError:
                return

        _LOGGER.warning(
            "Vasco unit %s did not confirm %s within %ss. "
            "The write was acknowledged by the cloud but the physical unit "
            "may not have applied it -- this is a known intermittent "
            "reliability issue in the vendor's protocol, not necessarily a "
            "bug here. Check the official app.",
            serial,
            what,
            _CONFIRM_POLL_ATTEMPTS * _CONFIRM_POLL_DELAY,
        )
