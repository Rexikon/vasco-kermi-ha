"""Async client for the Vasco iqloud cloud API.

Protocol notes (learned the hard way, see the project README):

- Every REST call is POST https://vasco.iqloud.eu/api/<functionName> with a
  JSON body whose "payload" value is itself a JSON-encoded *string*, not a
  nested object -- sending a raw object there fails with
  errorCode "JSON PAYLOAD FAILED".
- REST's `setdeviceproperties` only updates the cloud's bookkeeping. It does
  **not** push a ventilation level change to the physical unit. That only
  happens over the bridge's WebSocket (`writeData`), which is why
  async_set_level below exists as a separate code path from the plain REST
  device-properties update used for polling.
- The WebSocket write's `requestedLevel` value is NOT the same integer as
  the cloud/account API's `requestedLevel` enum -- see WIRE_LEVEL_OFFSET in
  const.py.
- WebSocket frames must be sent as *binary* (opcode 0x2). Text frames are
  silently ignored by the server.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from typing import Any

import aiohttp

from .const import (
    API_BASE,
    MANUAL_UNTIL_NEXT_SCHEDULE,
    PRODUCT_CATEGORY_VENTILATION,
    USER_AGENT,
    WIRE_LEVEL_OFFSET,
)
from .exceptions import (
    VascoApiError,
    VascoAuthError,
    VascoBridgeRejectedError,
    VascoConnectionError,
)

_LOGGER = logging.getLogger(__name__)

_HEADERS = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)
_WS_TIMEOUT = 15
# Ping interval for the long-lived listening connection, so a silently
# dropped connection (NAT timeout, bridge offline) is noticed and redone.
_WS_HEARTBEAT = 55
# A listening connection that the bridge refuses only logs in again when the
# token is at least this old (seconds). A refusal right after a login more
# likely means the bridge is offline than an expired token, and logging in
# on every reconnect attempt would run into the login rate limit
# (TOO_MANY_LOGIN_ATTEMPTS) shared with polling.
_LISTEN_RELOGIN_MIN_AGE = 600


def ventilation_devices(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the VENTILATION-category devices in an account configuration."""
    return [
        device
        for device in config.get("deviceProperties", [])
        if device.get("productCategory") == PRODUCT_CATEGORY_VENTILATION
    ]


def find_bridge(config: dict[str, Any], device: dict[str, Any]) -> dict[str, Any]:
    """Find the bridge that owns a device."""
    for bridge in config.get("bridges", []):
        if bridge.get("macAddress") == device.get("macAddress"):
            return bridge
    bridges = config.get("bridges", [])
    if len(bridges) == 1:
        return bridges[0]
    raise VascoConnectionError(f"could not find the bridge for device {device.get('serial')!r}")


class VascoApiClient:
    """Thin async wrapper around the Vasco iqloud REST + WebSocket API."""

    def __init__(self, session: aiohttp.ClientSession, email: str, password: str) -> None:
        self._session = session
        self._email = email
        self._password = password
        self._token: str | None = None
        self._login_time: float | None = None
        # One bridge WebSocket session at a time. Overlapping writes (e.g.
        # an automation firing while the UI writes) would otherwise open
        # parallel sessions to the same bridge, which has a small, easily
        # overwhelmed network stack (issue #5).
        # Only writes take it: the long-lived listening connection (live
        # updates) would otherwise block every write.
        self._ws_lock = asyncio.Lock()

    @property
    def token(self) -> str | None:
        return self._token

    async def async_login(self) -> str:
        """Log in and cache the userToken. Raises VascoAuthError on bad
        credentials, VascoConnectionError on network failure."""
        # Bad credentials come back as errorCode "FAILED" with extraInfo
        # "LOGIN_FAILED"; _api_post classifies that as VascoAuthError. Any
        # other failure (server error, rate limit) stays a VascoApiError so
        # a vendor outage doesn't ask the user to re-enter a valid password.
        payload = await self._api_post(
            "login",
            {"userInfo": {"email": self._email, "password": self._password}},
            authed=False,
        )
        if not isinstance(payload, dict) or not payload.get("userToken"):
            raise VascoAuthError("login succeeded but no userToken was returned")
        self._token = payload["userToken"]
        self._login_time = time.monotonic()
        return self._token

    async def async_get_account_configuration(self) -> dict[str, Any]:
        """Fetch rooms, device properties, bridges, schedule -- everything."""
        config = await self._api_post("getaccountconfiguration", {})
        if not isinstance(config, dict):
            raise VascoApiError("getaccountconfiguration returned an unexpected payload")
        return config

    async def async_set_device_properties(self, device: dict[str, Any]) -> None:
        """REST bookkeeping update. Full object only, never a delta -- a
        partial object here has been observed to corrupt the account's
        stored device state (duplicate entry, sensor fields wiped to null).
        Does NOT push a level change to the physical unit; see
        async_set_level for that."""
        await self._api_post("setdeviceproperties", [device])

    async def async_set_level(
        self,
        config: dict[str, Any],
        device: dict[str, Any],
        level: int,
        manual_till: int = MANUAL_UNTIL_NEXT_SCHEDULE,
    ) -> None:
        """Write a ventilation level to the unit over the bridge WebSocket.

        manual_till is how long the level holds, the same choice the
        official app offers: MANUAL_UNTIL_NEXT_SCHEDULE (0), MANUAL_PERMANENT
        (-1), or an end time in epoch milliseconds. It must always be sent
        explicitly: the field keeps its old value after a boost or a timed
        level has ended, and echoing that back makes the new level end at
        the old deadline.
        """
        await self.async_write_parameter(
            config,
            {**device, "manualSettingActiveTill": manual_till},
            "requestedLevel",
            WIRE_LEVEL_OFFSET.get(level, level),
        )

    async def async_write_parameter(
        self, config: dict[str, Any], device: dict[str, Any], parameter: str, value: int
    ) -> None:
        """Write one raw parameter to the unit over the bridge WebSocket.

        This sends the ack-worthy command and returns once the bridge has
        acknowledged the write (or after a short timeout if it never does).
        It intentionally does NOT poll/confirm the physical state changed --
        that's the coordinator's job, since the only trustworthy source of
        truth is a fresh REST read, never the WS ack alone.
        """
        async with self._ws_lock:
            if self._token is None:
                await self.async_login()
            try:
                await self._ws_write(config, device, parameter, value)
            except VascoBridgeRejectedError:
                # Most likely an expired userToken: REST only refreshes it
                # when a poll fails, so a write can get there first. Retry
                # once.
                _LOGGER.debug("bridge rejected the connection; logging in again")
                self._token = None
                await self.async_login()
                await self._ws_write(config, device, parameter, value)

    async def async_listen(
        self,
        config: dict[str, Any],
        device: dict[str, Any],
        on_frame: Callable[[dict[str, Any]], None],
        on_connected: Callable[[], None] | None = None,
    ) -> None:
        """Stay connected to the bridge's WebSocket on the Vasco cloud server
        (the same relay the official app and writes use) and pass every JSON
        frame it pushes to on_frame, until the connection closes.

        The bridge pushes a `valueChanged` frame for each property that
        changes on the unit (temperatures, fan speeds, level, timers, ...),
        whoever caused the change: the official app, the RF remote, the
        schedule or this integration. Returns when the server closes the
        connection; raises VascoConnectionError (VascoBridgeRejectedError
        when the bridge refuses the handshake) on failure. A refusal logs in
        again and retries once, but only when the token is older than
        _LISTEN_RELOGIN_MIN_AGE.
        """
        if self._token is None:
            await self.async_login()
        try:
            await self._ws_listen(config, device, on_frame, on_connected)
        except VascoBridgeRejectedError:
            if (
                self._login_time is not None
                and time.monotonic() - self._login_time < _LISTEN_RELOGIN_MIN_AGE
            ):
                # The token is fresh: leave it alone and let the caller
                # back off before trying again.
                _LOGGER.debug(
                    "bridge rejected the listening connection; token is fresh, not logging in"
                )
                raise
            _LOGGER.debug("bridge rejected the listening connection; logging in again")
            self._token = None
            await self.async_login()
            await self._ws_listen(config, device, on_frame, on_connected)

    async def _ws_listen(
        self,
        config: dict[str, Any],
        device: dict[str, Any],
        on_frame: Callable[[dict[str, Any]], None],
        on_connected: Callable[[], None] | None,
    ) -> None:
        url, params = self._ws_target(config, device)
        try:
            async with self._session.ws_connect(url, params=params, heartbeat=_WS_HEARTBEAT) as ws:
                async with asyncio.timeout(_WS_TIMEOUT):
                    await _ws_handshake(ws)
                if on_connected is not None:
                    on_connected()
                async for msg in ws:
                    frame = _decode_ws_json(msg)
                    if frame is not None:
                        on_frame(frame)
        except TimeoutError as err:
            raise VascoConnectionError("bridge did not confirm the WebSocket connection") from err
        except (aiohttp.ClientError, OSError) as err:
            raise VascoConnectionError(f"WebSocket connection failed: {err}") from err

    def _ws_target(
        self, config: dict[str, Any], device: dict[str, Any]
    ) -> tuple[str, dict[str, str]]:
        """The bridge WebSocket URL and query parameters for a device."""
        bridge = find_bridge(config, device)
        url = bridge["appServerURL"].replace("ws://", "wss://")
        return url, {"bridgeToken": bridge["bridgeToken"], "userToken": self._token or ""}

    async def _ws_write(
        self, config: dict[str, Any], device: dict[str, Any], parameter: str, value: int
    ) -> None:
        url, params = self._ws_target(config, device)

        # Round-trip the device object as received (apart from
        # manualSettingActiveTill, set by async_set_level like the app
        # does). Forcing controlMode to "manual" (an earlier, wrong
        # assumption) actively broke writes.
        account_properties_changed = json.dumps(
            {
                "functionName": "accountPropertiesChanged",
                "itemName": "deviceProperties",
                "mustSyncOtherApps": True,
                "payload": json.dumps([device]),
            }
        )
        write_data = json.dumps(
            {
                "functionName": "writeData",
                "parameterName": parameter,
                "data": value,
                "modbusAddress": device["modbusAddress"],
                "swVersion": device["swVersion"],
                "productType": device["productType"],
            }
        )

        try:
            async with asyncio.timeout(_WS_TIMEOUT):
                async with self._session.ws_connect(url, params=params) as ws:
                    await _ws_handshake(ws)

                    await ws.send_bytes(account_properties_changed.encode())
                    await ws.send_bytes(write_data.encode())

                    async for msg in ws:
                        frame = _decode_ws_json(msg)
                        if frame is None:
                            continue
                        if (
                            frame.get("functionName") == "dataWritten"
                            and frame.get("parameterName") == parameter
                        ):
                            return
        except TimeoutError:
            # Not fatal -- the bridge sometimes doesn't send a timely ack
            # even on a real, successful app write. The caller re-polls
            # REST afterwards to find out what actually happened.
            _LOGGER.debug("no dataWritten ack within %ss for %s=%s", _WS_TIMEOUT, parameter, value)
        except (aiohttp.ClientError, OSError) as err:
            # OSError covers ConnectionResetError from sending on a socket
            # the bridge has already closed.
            raise VascoConnectionError(f"WebSocket write failed: {err}") from err

    async def _api_post(
        self,
        function_name: str,
        inner_payload: Any = None,
        authed: bool = True,
        _retried: bool = False,
    ) -> Any:
        body: dict[str, Any] = {}
        if inner_payload is not None:
            body["payload"] = json.dumps(inner_payload)
        if authed:
            if self._token is None:
                await self.async_login()
            body["userToken"] = self._token

        try:
            async with self._session.post(
                f"{API_BASE}/{function_name}",
                json=body,
                headers=_HEADERS,
                timeout=_REQUEST_TIMEOUT,
            ) as resp:
                try:
                    data = await resp.json(content_type=None)
                except (ValueError, aiohttp.ContentTypeError) as err:
                    raise VascoConnectionError(
                        f"{function_name} returned non-JSON (HTTP {resp.status})"
                    ) from err
        except (aiohttp.ClientError, TimeoutError) as err:
            raise VascoConnectionError(f"network error calling {function_name}: {err}") from err

        if not isinstance(data, dict) or data.get("status") != "success":
            payload = data.get("payload") if isinstance(data, dict) else None
            if not isinstance(payload, dict):
                payload = {}
            error_code = str(
                payload.get("errorCode")
                or (data.get("status") if isinstance(data, dict) else None)
                or "unknown"
            )
            if payload.get("extraInfo"):
                error_code = f"{error_code}/{payload['extraInfo']}"
            is_auth_error = _is_auth_error(error_code)
            if authed and is_auth_error and not _retried:
                _LOGGER.debug("re-authenticating after %s from %s", error_code, function_name)
                self._token = None
                return await self._api_post(
                    function_name, inner_payload, authed=authed, _retried=True
                )
            if is_auth_error:
                raise VascoAuthError(f"{function_name} failed: {error_code}")
            raise VascoApiError(f"{function_name} failed: {error_code}")

        return data.get("payload")


def _is_auth_error(error_code: str) -> bool:
    """Whether an API error code means the credentials or token were rejected.

    Bad credentials: errorCode "FAILED", extraInfo "LOGIN_FAILED". A rate
    limit ("too many login attempts") is transient, not an auth failure.
    """
    code = error_code.upper()
    if "TOO_MANY" in code:
        return False
    return any(kw in code for kw in ("LOGIN", "TOKEN", "AUTH", "NOT_VERIFIED"))


async def _ws_handshake(ws: aiohttp.ClientWebSocketResponse) -> None:
    """Wait for the bridge's connectionStatus frame after connecting."""
    async for msg in ws:
        frame = _decode_ws_json(msg)
        if frame is None or frame.get("functionName") != "connectionStatus":
            continue
        _LOGGER.debug("bridge connectionStatus: %s", frame.get("status"))
        if frame.get("status") != "OK":
            raise VascoBridgeRejectedError(
                f"bridge rejected the WebSocket connection: {frame.get('status')}"
            )
        return
    raise VascoConnectionError("bridge closed the WebSocket before it was ready")


def _decode_ws_json(msg: aiohttp.WSMessage) -> dict[str, Any] | None:
    if msg.type not in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
        return None
    try:
        data = json.loads(msg.data)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None
