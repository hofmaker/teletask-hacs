"""Teletask coordinator — manages the TCP connection and component registry."""
from __future__ import annotations

import asyncio
import logging
import struct
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import aiohttp

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .client import (
    AUDIO_SOURCES,
    MOTOR_GO_TO_POSITION,
    MOTOR_SLAT_POSITION,
    MOTOR_STOP,
    MOTOR_SUN_PROTECTION,
    REPORT_ONLY_FUNCTIONS,
    RGB_COLOR,
    STATE_OFF,
    STATE_ON,
    TEMP_MANUAL_TARGET,
    TW_COLOR,
    TW_UNCHANGED_BRIGHTNESS,
    TW_UNCHANGED_KELVIN,
    TYPE_FUNCTIONS,
    WRITE_ONLY_FUNCTIONS,
    FunctionCode,
    TeletaskClient,
    TeletaskEvent,
    TeletaskNotConnectedError,
    celsius_to_preset_byte,
    celsius_to_short,
    decode_sensor,
    G3_FLAG_CENTRAL_ID,
    G3_TEMPERATURE_OFFSET,
    G3_UNSUPPORTED_FUNCTIONS,
    display_line_length,
    display_targets,
    wrap_display_text,
)
from .const import DOIP_ONLY_TYPES, DOMAIN, SIGNAL_HUB_CONNECTION, SIGNAL_HUB_STATUS, SIGNAL_STATE_UPDATED
from .webinfo import SERIAL_PATH, TIME_PATH, CentralInfo, parse_serial_page, parse_time_page

_LOGGER = logging.getLogger(__name__)

RECONNECT_INTERVAL = 30  # seconds

# Values of the central's "Connection status" sensor.
STATUS_CONNECTED = "connected"
STATUS_LICENSE_REFUSED = "license_refused"
STATUS_REFUSED = "refused"
STATUS_UNREACHABLE = "unreachable"
CONNECTION_STATUSES = [STATUS_CONNECTED, STATUS_LICENSE_REFUSED, STATUS_REFUSED, STATUS_UNREACHABLE]
# The central closes every LOG channel after a PROSOFT download (TDS library
# §3.5) without dropping the connection; sending the LOGs again reopens them.
LOG_REFRESH_INTERVAL = timedelta(minutes=5)
# On a G3 central that doesn't work. A PROSOFT download can make a PALAS release
# the session behind a connection it keeps open: subscriptions then fail
# ("JWT Token not found" in its log) and commands are lost, while the keep-alive
# is still acknowledged. Only a new TCP connection helps. So after this much
# silence the states are requested; a missed change or no answer → reconnect.
SILENCE_LIMIT = timedelta(seconds=210)
SILENCE_CHECK_INTERVAL = timedelta(seconds=10)
# Long before that, one state is requested of a device that answered before. A
# released session answers nothing, so this finds it within a minute, without
# requesting every state on a dead connection (two errors in the central's log
# for each request).
PING_AFTER = timedelta(seconds=20)
PING_REPLY_SECONDS = 5
PING_TRIES = 2  # different devices: one may be gone from the new project
# After this many new connections without an answer, request everything anyway:
# the devices that answered before may all be gone from the new project.
UNVERIFIED_MAX = 5
# G3: the first waits before reconnecting, then RECONNECT_INTERVAL. The central
# is usually back within a minute after a download.
RECONNECT_DELAYS_G3 = (3, 5, 10, 20)
# Each check without a report in between doubles the wait, up to this: a house
# where nothing happens doesn't get every state requested all night.
SILENCE_LIMIT_MAX = timedelta(minutes=15)
PROBE_REPLY_SECONDS = 5  # how long to wait for the answers to a check
# How long a (re)subscribe keeps `resyncing` set after its last frame, so the
# state replies that follow aren't taken for new presses.
RESYNC_SETTLE_SECONDS = 1.5
OUTAGE_ISSUE_DELAY = timedelta(minutes=5)  # disconnected this long → Repairs entry


def _config_bool(value: Any) -> bool | None:
    """true/false from config.json, also written as text; None when not set."""
    if isinstance(value, bool) or value is None:
        return value
    text = str(value).strip().lower()
    if text in ("true", "yes", "1", "ascii"):
        return True
    if text in ("false", "no", "0", "unicode"):
        return False
    return None


def _format_duration(delta: timedelta) -> str:
    """Compact human duration: '45s', '12m 5s', '3h 20m'."""
    seconds = max(0, int(delta.total_seconds()))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


WEB_POLL_INTERVAL = timedelta(minutes=5)
WEB_TIMEOUT = aiohttp.ClientTimeout(total=10)


@dataclass(frozen=True)
class CentralWebData:
    """Snapshot of the central's support web page."""

    info: CentralInfo
    clock: datetime | None
    clock_offset: float | None  # seconds; positive = central runs ahead of HA


class TeletaskHub:
    """Central hub: owns the TCP client, config, and dispatches HA events."""

    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        port: int,
        central_id: str,
        config: dict,
    ) -> None:
        self.hass = hass
        self.host = host
        self.port = port
        self.central_id = central_id
        self.config = config
        # Central generation: "G2" (MICROS+/NANOS/PICOS) is the default;
        # "G3" (PALAS/DOMUS, PROSOFT 5) reads sensors as 4-byte floats and
        # subscribes per device (0x22/0x23). Set "generation" in config.json.
        self.g3 = str(config.get("generation", "G2")).upper() == "G3"
        self._client = TeletaskClient(
            host, port, self._on_event, self._on_disconnect, send_checksum=not self.g3,
            send_gap=0.15 if self.g3 else 0.0,
            flag_central_id=G3_FLAG_CENTRAL_ID if self.g3 else None,
        )
        self._reconnect_task: asyncio.Task | None = None
        self._unsub_log_refresh: CALLBACK_TYPE | None = None
        self._unsub_web: Any = None
        self._components: dict[tuple[int, int], dict] = {}
        self._component_states: dict[tuple[int, int], dict] = {}
        # Components the central said it doesn't have, warned about once.
        self._not_found: set[tuple[int, int]] = set()
        # Control-connection status, shown by the central's diagnostic entities.
        self.connected = False
        self.last_event: datetime | None = None
        # G3: since when the central reported nothing by itself, how long that
        # may last before a check, and the running check's result.
        self._silent_since: datetime | None = None
        self._silence_limit = SILENCE_LIMIT
        self._probing = False
        self._probe_replies = 0
        self._probe_missed: tuple[int, int] | None = None
        # G3: devices that sent a state, the latest last; the device being
        # pinged and its answer; new connections in a row that didn't answer.
        self._answered: dict[tuple[int, int], None] = {}
        self._ping_key: tuple[int, int] | None = None
        self._ping_answer = asyncio.Event()
        self._unverified = 0
        # The central has no support page (404): not an error, don't ask again.
        self.web_page_missing = False
        self.status_signal = SIGNAL_HUB_STATUS.format(central_id=central_id)
        self.connection_signal = SIGNAL_HUB_CONNECTION.format(central_id=central_id)
        # Device registry id of the central, set by async_setup_entry before the
        # platforms load; component devices link to it ("Connected via").
        self.central_device_id: str | None = None
        self.outage_since: datetime | None = None
        self._reconnect_attempts = 0
        self._cancel_outage_issue: CALLBACK_TYPE | None = None
        # Last failure reason that was logged/shown (connection_status value).
        self._failure_status: str | None = None
        # True while (re)subscribing: the central then replays current states,
        # which event entities must not mistake for new presses.
        self.resyncing = False
        self.web_coordinator: DataUpdateCoordinator[CentralWebData] = DataUpdateCoordinator(
            hass,
            _LOGGER,
            name=f"teletask_{central_id}_web",
            update_method=self._async_fetch_web,
            update_interval=WEB_POLL_INTERVAL,
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def async_setup(self) -> bool:
        self._parse_config()
        # Best effort: the support page is optional and must never block setup.
        await self.web_coordinator.async_refresh()
        self._unsub_web = self.web_coordinator.async_add_listener(
            self._async_sync_device_registry
        )
        connected = await self._client.connect()
        if connected:
            self._set_connected(True)
            # Run subscription in the background so async_setup_entry returns
            # quickly and entity platforms are set up immediately.  Entities
            # get their initial state from the HA recorder; real-time updates
            # arrive via the dispatcher as the central responds.
            self.hass.async_create_task(self._subscribe_all())
        else:
            _LOGGER.warning(
                "Could not connect to Teletask central at %s:%s (%s) — retrying every %ss",
                self.host, self.port, self._client.last_error, RECONNECT_INTERVAL,
            )
            self._set_connected(False)
            self._note_failure()
            self._schedule_reconnect()
        if self.g3:
            self._unsub_log_refresh = async_track_time_interval(
                self.hass, self._check_silence, SILENCE_CHECK_INTERVAL
            )
        else:
            self._unsub_log_refresh = async_track_time_interval(
                self.hass, self._refresh_logs, LOG_REFRESH_INTERVAL
            )
        return True

    @property
    def connection_status(self) -> str:
        """connected, license_refused, refused or unreachable."""
        if self.connected:
            return STATUS_CONNECTED
        if self._client.license_refused:
            return STATUS_LICENSE_REFUSED
        if self._client.refusal_code is not None:
            return STATUS_REFUSED
        return STATUS_UNREACHABLE

    @property
    def last_error(self) -> str | None:
        """Why the last connection attempt failed or the connection dropped."""
        return None if self.connected else self._client.last_error

    @property
    def license_issue_id(self) -> str:
        return f"license_refused_{self.central_id}"

    @callback
    def _note_failure(self) -> None:
        """Log and show why the central can't be used, once per new reason.

        A licence refusal gets its own Repairs entry right away: unlike a
        network outage it won't go away by itself, the user has to act.
        """
        status = self.connection_status
        if status == self._failure_status:
            return
        previous, self._failure_status = self._failure_status, status
        if status == STATUS_LICENSE_REFUSED:
            _LOGGER.warning(
                "Teletask central at %s:%s refuses the connection (no free DoIP "
                "connection): the DoIP licence (TDS15132) is missing or its 3-day test "
                "period has expired, or another client (a second Home Assistant, "
                "PROSOFT, the Teletask app) already uses the connection. Stop the other "
                "client, or send the project with a (test) licence to the central from "
                "PROSOFT; the integration reconnects by itself within %ss.",
                self.host, self.port, RECONNECT_INTERVAL,
            )
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self.license_issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="license_refused",
                translation_placeholders={
                    "central_id": self.central_id,
                    "host": self.host,
                    "port": str(self.port),
                    "since": dt_util.as_local(dt_util.utcnow()).strftime("%Y-%m-%d %H:%M"),
                },
            )
        elif previous is not None:
            _LOGGER.warning(
                "Teletask central at %s:%s still unavailable, now: %s",
                self.host, self.port, self._client.last_error,
            )
        if status != STATUS_LICENSE_REFUSED:
            ir.async_delete_issue(self.hass, DOMAIN, self.license_issue_id)
        async_dispatcher_send(self.hass, self.status_signal)

    async def async_stop(self) -> None:
        if self._unsub_web:
            self._unsub_web()
            self._unsub_web = None
        if self._unsub_log_refresh:
            self._unsub_log_refresh()
            self._unsub_log_refresh = None
        if self._reconnect_task and not self._reconnect_task.done():
            self._reconnect_task.cancel()
        # The next setup (reload) re-evaluates the connection; an unloaded or
        # removed entry must not leave a stale Repairs entry behind.
        self._cancel_outage_issue_timer()
        ir.async_delete_issue(self.hass, DOMAIN, self.outage_issue_id)
        ir.async_delete_issue(self.hass, DOMAIN, self.license_issue_id)
        await self._client.disconnect()

    # ------------------------------------------------------------------
    # Central web page (serial.cgi / time.cgi)
    # ------------------------------------------------------------------

    @property
    def central_info(self) -> CentralInfo:
        data = self.web_coordinator.data
        return data.info if data else CentralInfo()

    @property
    def central_device_info(self) -> dict[str, Any]:
        """Device-registry kwargs for the central unit itself."""
        info = self.central_info
        device: dict[str, Any] = {
            "identifiers": {(DOMAIN, self.central_id)},
            "name": f"Teletask {info.model or 'central'} ({self.central_id})",
            "manufacturer": "Teletask",
            "model": info.model or "DOIP central unit",
            "configuration_url": f"http://{self.host}/",
        }
        if info.serial_number:
            device["serial_number"] = info.serial_number
        if info.prosoft_version:
            device["sw_version"] = info.prosoft_version
        if info.disk_version:
            device["hw_version"] = info.disk_version
        if info.mac_address:
            device["connections"] = {(dr.CONNECTION_NETWORK_MAC, info.mac_address)}
        return device

    async def _async_get_page(self, path: str) -> str:
        session = async_get_clientsession(self.hass)
        async with session.get(f"http://{self.host}{path}", timeout=WEB_TIMEOUT) as resp:
            resp.raise_for_status()
            # Plain bytes → latin-1 never fails; the UTF-16 filename's NULs are
            # stripped by the parser.
            return (await resp.read()).decode("latin-1")

    async def _async_fetch_web(self) -> CentralWebData:
        try:
            serial_html = await self._async_get_page(SERIAL_PATH)
            time_html = await self._async_get_page(TIME_PATH)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            if self.g3 and getattr(exc, "status", None) == 404:
                _LOGGER.debug("The central has no support web page (404)")
                self.web_page_missing = True
                self.web_coordinator.update_interval = None  # stop polling
                return CentralWebData(CentralInfo(), None, None)
            raise UpdateFailed(f"Central web page at {self.host} unreachable: {exc}") from exc
        now = dt_util.now()
        clock = parse_time_page(time_html, dt_util.get_default_time_zone())
        offset = round((clock - now).total_seconds()) if clock else None
        return CentralWebData(parse_serial_page(serial_html), clock, offset)

    @callback
    def _async_sync_device_registry(self) -> None:
        """Push refreshed versions/serial/MAC into the central's device entry."""
        if self.central_device_id is None:
            return  # setup registers the central with the info it has then
        # By registry id: looking it up by identifier (async_get_device) is
        # deprecated, and its replacement only exists in HA 2026.11+.
        registry = dr.async_get(self.hass)
        device = registry.async_get(self.central_device_id)
        if device is None:
            return
        info = self.central_device_info
        changes = {
            key: info[key]
            for key in ("model", "serial_number", "sw_version", "hw_version")
            if key in info and getattr(device, key) != info[key]
        }
        if "connections" in info and not info["connections"] <= device.connections:
            changes["merge_connections"] = info["connections"]
        if changes:
            registry.async_update_device(device.id, **changes)

    # ------------------------------------------------------------------
    # Config parsing
    # ------------------------------------------------------------------

    def _parse_config(self) -> None:
        component_types = self.config.get("componentsTypes", {})
        function_map = TYPE_FUNCTIONS
        for type_name, components in component_types.items():
            fn = function_map.get(type_name)
            if fn is None:
                continue
            if self.g3 and fn in G3_UNSUPPORTED_FUNCTIONS:
                _LOGGER.warning(
                    "%s is not part of the DoIP API of G3 centrals; %d component(s) skipped",
                    type_name, len(components),
                )
                continue
            for comp in components:
                number = comp["number"]
                if self.g3 and str(comp.get("type") or "").upper() == "TEMPERATURECONTROL":
                    _LOGGER.warning(
                        "SENSOR %s: climate zones (TEMPERATURECONTROL) are not supported "
                        "on G3 centrals yet; skipped", number,
                    )
                    continue
                key = (int(fn), number)
                self._components[key] = {
                    "function":      int(fn),
                    "function_name": type_name,
                    "number":        number,
                    "description":   comp.get("description", f"{type_name} {number}"),
                    "type":          comp.get("type"),
                    "ha_type":       comp.get("hatype"),
                    "area":          comp.get("area"),
                    "config":        comp,
                }
                self._component_states[key] = {}

    # ------------------------------------------------------------------
    # Subscribe
    # ------------------------------------------------------------------

    async def _subscribe_all(self) -> None:
        self.resyncing = True
        try:
            await self._subscribe_all_inner()
        finally:
            self.resyncing = False
            self._silent_since = dt_util.utcnow()

    def _log_functions(self) -> list[int]:
        """Function types to open a LOG channel for, in config order."""
        return list(dict.fromkeys(
            fn for fn, _ in self._components if fn not in WRITE_ONLY_FUNCTIONS
        ))

    async def _send_subscriptions(self) -> bool:
        """Subscribe to state changes; False when the connection dropped."""
        if self.g3:
            await self._subscribe_all_g3()
            return self._client.connected
        return await self._send_logs()

    async def _send_logs(self) -> bool:
        """Open the LOG channel of every function type.

        False when the central didn't acknowledge one: the client then has
        dropped the connection and the reconnect subscribes again.
        """
        for fn in self._log_functions():
            if fn in REPORT_ONLY_FUNCTIONS:
                # Badge reports need the DoIP per-device subscription on 202/1;
                # LOG is sent as well for centrals that only know the legacy one.
                _LOGGER.debug("SUBSCRIBE fn=%d num=1", fn)
                await self._client.subscribe_device(fn, 1)
            _LOGGER.debug("LOG subscribe fn=%d", fn)
            try:
                await self._client.log_subscribe(fn)
            except TeletaskNotConnectedError as exc:
                _LOGGER.warning(
                    "Could not subscribe to state changes of function %d on the "
                    "Teletask central (%s); reconnecting", fn, exc,
                )
                return False
            await asyncio.sleep(0.02)
        return True

    async def _refresh_logs(self, _now: datetime | None = None) -> None:
        """Renew the subscriptions a PROSOFT download may have closed."""
        if not self._client.connected or self.resyncing:
            return  # a reconnect or subscribe is already doing this
        _LOGGER.debug("Refreshing subscriptions")
        self.resyncing = True
        try:
            if await self._send_subscriptions():
                await asyncio.sleep(RESYNC_SETTLE_SECONDS)
        finally:
            self.resyncing = False

    async def _check_silence(self, _now: datetime | None = None) -> None:
        """G3: find out whether a silent central still reports changes.

        After a PROSOFT download the connection can stay up, with every
        keep-alive acknowledged, while the central reports nothing any more.
        Only a new connection brings the reports back.
        """
        if (
            not self._client.connected or self.resyncing
            or self._silent_since is None or self._ping_key is not None
        ):
            return
        now = dt_util.utcnow()
        if now - max(self._silent_since, self.last_event or self._silent_since) >= PING_AFTER:
            if not await self._session_answers():
                if self._client.connected:
                    self._client.drop("the central no longer answers state requests")
                return
        silence = now - self._silent_since
        if silence < self._silence_limit:
            return
        _LOGGER.debug("No reports for %s, requesting the states", _format_duration(silence))
        await self._probe_states()
        if not self._client.connected:
            return  # dropped meanwhile; the reconnect is already scheduled
        self._silence_limit = min(self._silence_limit * 2, SILENCE_LIMIT_MAX)
        self._silent_since = dt_util.utcnow()
        if self._probe_missed is not None:
            fn, number = self._probe_missed
            comp = self._components.get((fn, number), {})
            what = f"a change of {comp.get('function_name', fn)} {number} was not reported"
        elif self._probe_replies == 0 and any(self.can_request_state(fn) for fn, _ in self._components):
            what = "no answer to a state request"
        else:
            return  # nothing missed: it's just quiet
        self._client.drop(f"the central stopped reporting changes: {what}")

    async def _session_answers(self) -> bool:
        """G3: request one known state; False when the central doesn't answer.

        True as well when no device ever answered: there is nothing to ask then.
        """
        keys = list(reversed(self._answered))[:PING_TRIES]
        try:
            for key in keys:
                self._ping_answer.clear()
                self._ping_key = key
                await self._client.groupget(*key)
                try:
                    await asyncio.wait_for(self._ping_answer.wait(), PING_REPLY_SECONDS)
                    return True
                except asyncio.TimeoutError:
                    if not self._client.connected:
                        return False
        finally:
            self._ping_key = None
        return not keys

    async def _probe_states(self) -> None:
        """Request the states; stops at the first one that changed unreported."""
        self.resyncing = self._probing = True
        self._probe_replies, self._probe_missed = 0, None
        try:
            for fn, number in list(self._components):
                if self._probe_missed is not None or not self._client.connected:
                    return
                if self.can_request_state(fn):
                    await self._client.groupget(fn, number)
            for _ in range(int(PROBE_REPLY_SECONDS / 0.5)):
                await asyncio.sleep(0.5)
                if self._probe_missed is not None or not self._client.connected:
                    return
        finally:
            self.resyncing = self._probing = False

    async def _subscribe_all_inner(self) -> None:
        _LOGGER.debug(
            "Subscribing %d components across %d function types",
            len(self._components),
            len({fn for fn, _ in self._components}),
        )
        # Step 1: Subscribe per function type (LOG covers all components of that type).
        # G3 centrals use 0x22/0x23 instead (deprecated LOG).
        if not await self._send_subscriptions():
            return
        if self.g3 and self._unverified < UNVERIFIED_MAX:
            # The central may accept connections before it is ready after a
            # download. Try again later instead of requesting every state.
            if not await self._session_answers():
                self._unverified += 1
                if self._client.connected:
                    self._client.drop("the central doesn't answer state requests yet")
                return
        self._unverified = 0
        # Step 2: GROUPGET per component to guarantee an immediate state reply.
        for fn, number in self._components:
            if not self.can_request_state(fn):
                continue
            _LOGGER.debug("GROUPGET fn=%d num=%d", fn, number)
            await self._client.groupget(fn, number)
            await asyncio.sleep(0.02)
        _LOGGER.debug("Waiting for central to deliver all subscription replies…")
        await asyncio.sleep(RESYNC_SETTLE_SECONDS)
        _LOGGER.debug("Subscription complete. Cached states: %s", self._component_states)

    async def _subscribe_all_g3(self) -> None:
        """G3: one 0x22/0x23 subscription per function type, listing its devices."""
        by_function: dict[int, list[int]] = {}
        for fn, number in self._components:
            if fn in WRITE_ONLY_FUNCTIONS:
                continue
            if fn in REPORT_ONLY_FUNCTIONS:
                # Badge reports: subscription on device 202, number 1.
                number = 1
            by_function.setdefault(fn, [])
            if number not in by_function[fn]:
                by_function[fn].append(number)
        for fn, numbers in by_function.items():
            _LOGGER.debug("SUBSCRIBE fn=%d numbers=%s", fn, numbers)
            await self._client.subscribe_devices(fn, sorted(numbers))
            await asyncio.sleep(0.02)

    # ------------------------------------------------------------------
    # Event / disconnect callbacks (called from client)
    # ------------------------------------------------------------------

    @callback
    def _set_connected(self, connected: bool) -> None:
        if connected:
            self._end_outage()
        else:
            self._start_outage()
        if connected != self.connected:
            self.connected = connected
            async_dispatcher_send(self.hass, self.status_signal)
            async_dispatcher_send(self.hass, self.connection_signal)

    # ------------------------------------------------------------------
    # Outage tracking (Repairs entry)
    # ------------------------------------------------------------------

    @property
    def outage_issue_id(self) -> str:
        return f"central_unreachable_{self.central_id}"

    @callback
    def _start_outage(self) -> None:
        if self.outage_since is not None:
            return  # already in an outage
        self.outage_since = dt_util.utcnow()
        self._reconnect_attempts = 0
        # Short blips (e.g. a central reboot) shouldn't raise a Repairs entry.
        self._cancel_outage_issue = async_call_later(
            self.hass, OUTAGE_ISSUE_DELAY, self._create_outage_issue
        )

    @callback
    def _end_outage(self) -> None:
        if self.outage_since is None:
            return
        duration = dt_util.utcnow() - self.outage_since
        # WARNING, not INFO: pairs with the "lost connection" warning and stays
        # visible when debug logging is off (the logger level is WARNING then).
        _LOGGER.warning(
            "Reconnected to Teletask central at %s:%s after %s (%d reconnect attempts)",
            self.host, self.port, _format_duration(duration), self._reconnect_attempts,
        )
        self.outage_since = None
        self._failure_status = None
        self._cancel_outage_issue_timer()
        ir.async_delete_issue(self.hass, DOMAIN, self.outage_issue_id)
        ir.async_delete_issue(self.hass, DOMAIN, self.license_issue_id)

    @callback
    def _create_outage_issue(self, _now: datetime) -> None:
        self._cancel_outage_issue = None
        if self.outage_since is None:
            return
        if self.connection_status == STATUS_LICENSE_REFUSED:
            return  # the licence entry already says what's wrong and what to do
        since = dt_util.as_local(self.outage_since)
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self.outage_issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="central_unreachable",
            translation_placeholders={
                "central_id": self.central_id,
                "host": self.host,
                "port": str(self.port),
                "since": since.strftime("%Y-%m-%d %H:%M"),
                "error": self._client.last_error or "connection lost",
            },
        )

    @callback
    def _cancel_outage_issue_timer(self) -> None:
        if self._cancel_outage_issue is not None:
            self._cancel_outage_issue()
            self._cancel_outage_issue = None

    @callback
    def _on_event(self, event: TeletaskEvent) -> None:
        self.last_event = dt_util.utcnow()
        async_dispatcher_send(self.hass, self.status_signal)
        key = (event.function, event.number)
        if event.not_found:
            if not self._probing:  # a dead session may refuse every request
                self._warn_not_found(key)
            return
        if event.function == FunctionCode.SENSOR and event.raw and key in self._components:
            # The report layout is the same for every sensor zone; how its
            # values convert depends on the sensor type in config.json.
            config = self._components[key].get("config", {})
            decoded = decode_sensor(
                config.get("type", "TEMPERATURE"), event.raw, config, g3=self.g3
            )
            if decoded is not None:
                event.state = decoded
        if self._ping_key is not None:
            self._ping_answer.set()  # any state proves that the session works
        if self.g3 and key in self._components and self.can_request_state(event.function):
            self._answered.pop(key, None)
            self._answered[key] = None
        prev = self._component_states.get(key)
        self._component_states[key] = event.state
        if self._probing:
            self._probe_replies += 1
            if prev and prev != event.state and self._probe_missed is None:
                self._probe_missed = key
        elif not self.resyncing and key != self._ping_key:
            # Reported by itself, so the subscriptions work.
            self._silent_since = self.last_event
            self._silence_limit = SILENCE_LIMIT
        if prev != event.state:
            _LOGGER.debug(
                "STATE CHANGE  fn=%d num=%d  %s → %s",
                event.function, event.number, prev, event.state,
            )
        else:
            _LOGGER.debug(
                "STATE SAME    fn=%d num=%d  %s (no change)",
                event.function, event.number, event.state,
            )
        signal = SIGNAL_STATE_UPDATED.format(
            central_id=self.central_id,
            function=event.function,
            number=event.number,
        )
        async_dispatcher_send(self.hass, signal, event.state)

    def _warn_not_found(self, key: tuple[int, int]) -> None:
        if key in self._not_found:
            return
        self._not_found.add(key)
        comp = self._components.get(key)
        if comp is None:
            _LOGGER.debug("Central has no function %d number %d", *key)
            return
        type_name = comp["function_name"]
        hint = (
            f" {type_name} exists only on centrals with the DoIP protocol (PROSOFT 5);"
            " for an input on a TDS12117 or a push button, use INPUT."
            if type_name in DOIP_ONLY_TYPES
            else " Check the number in PROSOFT."
        )
        _LOGGER.warning(
            'The Teletask central has no %s %d ("%s"), so it stays unknown.%s',
            type_name, key[1], comp["description"], hint,
        )

    @callback
    def _on_disconnect(self) -> None:
        """Called by the client when the TCP connection is lost."""
        _LOGGER.warning(
            "Lost connection to Teletask central at %s:%s (%s) — retrying every %ss",
            self.host, self.port, self._client.last_error, RECONNECT_INTERVAL,
        )
        self._set_connected(False)
        self._note_failure()
        self._schedule_reconnect()

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------

    async def _send_command(self, send, *args, **kwargs) -> None:
        """Send a user command; raise a readable error if the central is offline.

        Raising before the optimistic update keeps the UI from showing a change
        that never reached the central.
        """
        try:
            await send(*args, **kwargs)
        except TeletaskNotConnectedError as exc:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="not_connected",
                translation_placeholders={
                    "host": self.host,
                    "port": str(self.port),
                    "error": str(exc),
                },
            ) from exc

    async def _set(self, function: int, number: int, param1: int, *data: int | None) -> None:
        await self._send_command(self._client.set_state, function, number, param1, *data)

    def _optimistic_update(self, function: int, number: int, state: dict) -> None:
        """Update local state immediately after a SET command.

        The central does not echo SET commands back to the sender — push events
        (CMD=0x06) only go to OTHER subscribed clients.  We update state
        optimistically so HA reflects the change without waiting for a push.
        """
        prev = self._component_states.get((function, number))
        _LOGGER.debug(
            "OPTIMISTIC    fn=%d num=%d  %s → %s",
            function, number, prev, state,
        )
        key = (function, number)
        self._component_states[key] = state
        signal = SIGNAL_STATE_UPDATED.format(
            central_id=self.central_id,
            function=function,
            number=number,
        )
        async_dispatcher_send(self.hass, signal, state)

    async def async_set_relay(self, number: int, state: bool) -> None:
        await self._set(FunctionCode.RELAY, number, 0xFF if state else 0x00)
        self._optimistic_update(FunctionCode.RELAY, number, {"state": "ON" if state else "OFF"})

    async def async_set_dimmer(self, number: int, brightness: int, function: int = FunctionCode.DIMMER) -> None:
        # 103 = PREVIOUS_STATE (restore last brightness); all other values clamp to 0-100.
        if brightness != 103:
            brightness = max(0, min(100, brightness))
        await self._set(function, number, brightness)
        # Optimistic update: if PREVIOUS_STATE (103) we don't know the actual brightness,
        # so just mark as ON without changing the brightness value.
        if brightness == 103:
            current = dict(self._component_states.get((function, number), {}))
            current["state"] = "ON"
            self._optimistic_update(function, number, current)
        else:
            self._optimistic_update(function, number, {
                "state": "ON" if brightness > 0 else "OFF",
                "brightness": brightness,
            })

    async def async_set_motor(self, number: int, direction: str, function: int = FunctionCode.MOTOR) -> None:
        # STOP=3 per Teletask protocol (SET_MTRSTOP=3, not 0)
        param = {"UP": 1, "DOWN": 2, "STOP": MOTOR_STOP}.get(direction.upper(), MOTOR_STOP)
        await self._set(function, number, param)

    async def async_set_motor_position(self, number: int, position: int, function: int = FunctionCode.MOTOR) -> None:
        position = max(0, min(100, position))
        # MOTOR_GO_TO_POSITION=11 with position percentage as extra byte
        await self._set(function, number, MOTOR_GO_TO_POSITION, position)

    async def async_set_mood(self, function: int, number: int, state: bool) -> None:
        await self._set(function, number, 0xFF if state else 0x00)
        self._optimistic_update(function, number, {"state": "ON" if state else "OFF"})

    async def async_set_flag(self, number: int, state: bool) -> None:
        await self._set(FunctionCode.FLAG, number, 0xFF if state else 0x00)
        self._optimistic_update(FunctionCode.FLAG, number, {"state": "ON" if state else "OFF"})

    async def async_set_timedfnc(self, number: int, state: bool) -> None:
        await self._set(FunctionCode.TIMEDFNC, number, 0xFF if state else 0x00)
        self._optimistic_update(FunctionCode.TIMEDFNC, number, {"state": "ON" if state else "OFF"})

    async def async_set_onoff(self, function: int, number: int, state: bool) -> None:
        """ON/OFF for any single-byte function (process, service, alarm, ...)."""
        await self._set(function, number, STATE_ON if state else STATE_OFF)
        self._optimistic_update(function, number, {
            **self._component_states.get((function, number), {}),
            "state": "ON" if state else "OFF",
        })

    # Motors -------------------------------------------------------------

    async def async_set_motor_tilt(self, function: int, number: int, position: int) -> None:
        await self._set(function, number, MOTOR_SLAT_POSITION, max(0, min(100, position)))

    async def async_set_motor_sun_protection(self, function: int, number: int, on: bool) -> None:
        await self._set(function, number, MOTOR_SUN_PROTECTION, STATE_ON if on else STATE_OFF)

    # Climate (sensor zone) ----------------------------------------------

    async def async_climate_command(
        self, number: int, setting: int, *data: int, function: int = FunctionCode.SENSOR
    ) -> None:
        await self._set(function, number, setting, *data)

    async def async_climate_set_target(
        self, number: int, celsius: float, function: int = FunctionCode.SENSOR
    ) -> None:
        if function == FunctionCode.CLIMATE:
            # DoIP: TEMPMANUAL_TARGET with a 4-byte big-endian float. The API
            # says °C, but a Palas reads it as Kelvin (20.0 showed as -253 °C
            # in PROSOFT on 01/12/2026), like its sensor reports.
            kelvin = float(celsius) + G3_TEMPERATURE_OFFSET
            await self._set(function, number, TEMP_MANUAL_TARGET, *struct.pack(">f", kelvin))
        else:
            value = celsius_to_short(celsius)
            await self._set(
                function, number, TEMP_MANUAL_TARGET, (value >> 8) & 0xFF, value & 0xFF
            )
        self.optimistic_merge(function, number, {"target_temperature": celsius})

    async def async_climate_set_preset_temperature(self, number: int, setting: int, key: str, celsius: float) -> None:
        await self._set(FunctionCode.SENSOR, number, setting, celsius_to_preset_byte(celsius))
        self.optimistic_merge(FunctionCode.SENSOR, number, {key: celsius})

    # Audio -----------------------------------------------------------------

    async def async_audio_command(self, number: int, setting: int) -> None:
        await self._set(FunctionCode.AUDIO, number, setting)

    async def async_audio_select_source(self, number: int, source: int) -> None:
        setting = AUDIO_SOURCES.get(source)
        if setting is None:
            raise ValueError(f"Audio source must be 1-8, got {source}")
        await self._set(FunctionCode.AUDIO, number, setting)
        self.optimistic_merge(FunctionCode.AUDIO, number, {"state": "ON", "source": source})

    # RGB / tunable white -----------------------------------------------

    async def async_set_rgb(self, function: int, number: int, rgb: tuple[int, int, int]) -> None:
        r, g, b = (max(0, min(255, int(c))) for c in rgb)
        await self._set(function, number, RGB_COLOR, r, g, b)
        self.optimistic_merge(function, number, {"state": "ON" if (r or g or b) else "OFF", "rgb": [r, g, b]})

    async def async_set_tw(
        self, function: int, number: int, kelvin: int | None = None, brightness: int | None = None
    ) -> None:
        k = TW_UNCHANGED_KELVIN if kelvin is None else max(0, min(0xFEFD, int(kelvin)))
        level = TW_UNCHANGED_BRIGHTNESS if brightness is None else max(0, min(100, int(brightness)))
        await self._set(function, number, TW_COLOR, (k >> 8) & 0xFF, k & 0xFF, level)
        changes: dict[str, Any] = {}
        if kelvin is not None:
            changes["kelvin"] = k
        if brightness is not None:
            changes["brightness"] = level
            changes["state"] = "ON" if level > 0 else "OFF"
        self.optimistic_merge(function, number, changes)

    # Display messages ---------------------------------------------------

    async def async_display_message(
        self,
        number: int,
        *,
        message: str | None = None,
        line1: str | None = None,
        line2: str | None = None,
        message_type: str | None = None,
        beeps: int | None = None,
        ascii_mode: bool | None = None,
    ) -> None:
        """Show text on the displays of a DISPLAYMESSAGE component.

        Either ``message`` (spread over both lines) or ``line1``/``line2``.
        Leaving out the type, beeps or ascii takes the component's default
        from config.json; without one, ascii is chosen when all text is ASCII.
        """
        comp = self._components.get((FunctionCode.DISPLAYMESSAGE, number))
        if comp is None:
            raise ValueError(f"Unknown display message {number}")
        cfg = comp.get("config", {})
        texts = [t for t in (message, line1, line2) if t]
        if ascii_mode is None:
            ascii_mode = _config_bool(cfg.get("ascii"))
        if ascii_mode is None:
            ascii_mode = all(t.isascii() for t in texts)
        ascii_mode = bool(ascii_mode)
        if message is not None:
            line1, line2 = wrap_display_text(message, display_line_length(ascii_mode))
        line1, line2 = line1 or "", line2 or ""
        length = display_line_length(ascii_mode)
        for index, line in ((1, line1), (2, line2)):
            if len(line) > length:
                _LOGGER.warning(
                    "Display message %s line %d %r has %d characters, the display shows %d: cut to %r",
                    number, index, line, len(line), length, line[:length],
                )
        if message_type is None:
            message_type = cfg.get("message_type", "alarm")
        if beeps is None:
            beeps = cfg.get("message_beeps", 1)
        beeps = int(beeps)
        if not 0 <= beeps <= 255:
            _LOGGER.warning("Display message %s asks for %d beeps; the display can do 0 to 255", number, beeps)
        buses, addresses = display_targets(cfg)
        await self._send_command(
            self._client.display_message,
            buses, addresses, line1, line2,
            is_message=str(message_type).lower() == "message",
            ascii_mode=ascii_mode,
            beeps=beeps,
        )

    # ------------------------------------------------------------------

    def optimistic_merge(self, function: int, number: int, changes: dict) -> None:
        if changes:
            self._optimistic_update(
                function, number, {**self._component_states.get((function, number), {}), **changes}
            )

    @staticmethod
    def can_request_state(function: int) -> bool:
        return function not in WRITE_ONLY_FUNCTIONS and function not in REPORT_ONLY_FUNCTIONS

    async def async_request_state(self, function: int, number: int) -> None:
        """Send a GET to the central; the response arrives via dispatcher signal."""
        if not self.can_request_state(function):
            return
        await self._client.get_state(function, number)

    # ------------------------------------------------------------------
    # State queries
    # ------------------------------------------------------------------

    def get_state(self, function: int, number: int) -> dict:
        return self._component_states.get((function, number), {})

    @property
    def components(self) -> dict[tuple[int, int], dict]:
        return self._components

    @property
    def last_error(self) -> str | None:
        """Why the last connect or command failed (None after a clean connect)."""
        return self._client.last_error

    @property
    def reconnect_attempts(self) -> int:
        return self._reconnect_attempts

    def device_identifiers_in_use(self) -> set[str]:
        """Identifiers of the central and of every device a component uses."""
        from .entity import group_device_identifier  # entity imports hub

        used = {self.central_id}
        for (fn, number), comp in self._components.items():
            group = str((comp.get("config") or {}).get("device") or "").strip()
            if group:
                used.add(group_device_identifier(self.central_id, group))
            else:
                used.add(f"{self.central_id}_{fn}_{number}")
        return used

    def get_components_by_function(self, function: int) -> list[dict]:
        return [c for (fn, _), c in self._components.items() if fn == function]

    # ------------------------------------------------------------------
    # Reconnect
    # ------------------------------------------------------------------

    def _schedule_reconnect(self) -> None:
        if self._reconnect_task and not self._reconnect_task.done():
            return  # already running
        self._reconnect_task = self.hass.loop.create_task(self._reconnect_loop())

    async def _reconnect_loop(self) -> None:
        # Keeps going until the connection is up AND survived the resubscribe.
        # The connection can drop again during the resubscribe; the disconnect
        # callback can't start a new loop then (this one is still running), so
        # this loop must notice it and carry on, or nobody retries any more.
        delays = iter(RECONNECT_DELAYS_G3 if self.g3 else ())
        while True:
            await asyncio.sleep(min(next(delays, RECONNECT_INTERVAL), RECONNECT_INTERVAL))
            if self._client.connected:
                return
            self._reconnect_attempts += 1
            self._client.clear_subscriptions()
            if await self._client.connect():
                self._set_connected(True)
                await self._subscribe_all()
                if self._client.connected:
                    return
                _LOGGER.debug("Connection dropped during resubscribe, retrying")
                continue
            # Only the start and end of an outage, and a change of reason, are
            # logged at WARNING; every retry would otherwise log every 30 s.
            _LOGGER.debug(
                "Reconnect attempt %d to %s:%s failed: %s",
                self._reconnect_attempts, self.host, self.port, self._client.last_error,
            )
            self._note_failure()
