"""UCM config entry lifecycle and polling coordinator."""

from __future__ import annotations

import asyncio
import logging
from copy import deepcopy
from datetime import timedelta
from time import monotonic
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import (
    async_create_clientsession,
    async_get_clientsession,
)
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_PASSWORD,
    CONF_PORT,
    CONF_PRODUCT_MODEL,
    CONF_UCM_PUSH,
    CONF_UCM_SNMP,
    CONF_UCM_SNMP_AUTH,
    CONF_UCM_SNMP_PORT,
    CONF_UCM_SNMP_PRIV,
    CONF_UCM_SNMP_USER,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    DEFAULT_UCM_PORT,
    DOMAIN,
)
from .ucm_api import UCMAuthError, UCMClient, UCMError
from .ucm_events import decode
from .ucm_services import async_register_ucm_services
from .ucm_snmp import UCMSNMPClient, UCMSNMPError
from .ucm_ws import UCMWebSocket, reject_redirect
from .utils import decrypt_password

_LOGGER = logging.getLogger(__name__)
UCM_PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR]


class UCMCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Poll documented PBX endpoints without changing PBX configuration."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, api: UCMClient):
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name="Grandstream UCM",
            update_interval=timedelta(seconds=30),
        )
        self.api = api
        self.entry = entry
        self.info: dict[str, Any] = {}
        self.push_enabled = entry.data.get(CONF_UCM_PUSH, False)
        self.push_connected = False
        self._push_task: asyncio.Task | None = None
        self._push_session: aiohttp.ClientSession | None = None
        self._account_events: dict[str, dict[str, tuple[float, Any]]] = {}
        self._trunk_events: dict[str, tuple[float, str]] = {}
        self._push_metrics: dict[str, Any] = {}
        self._polled: dict[str, Any] = {}
        self._optional_failures: dict[str, str] = {}
        self.call_lock = asyncio.Lock()
        self.closing = False
        self.snmp: UCMSNMPClient | None = None
        if entry.data.get(CONF_UCM_SNMP):
            unique_id = entry.unique_id or entry.entry_id
            self.snmp = UCMSNMPClient(
                entry.data[CONF_HOST],
                entry.data.get(CONF_UCM_SNMP_PORT, 161),
                entry.data[CONF_UCM_SNMP_USER],
                decrypt_password(entry.data[CONF_UCM_SNMP_AUTH], unique_id),
                decrypt_password(entry.data[CONF_UCM_SNMP_PRIV], unique_id),
            )

    async def _async_setup(self) -> None:
        try:
            self.info = await self.api.system()
            if not str(self.info.get("product-model", "")).upper().startswith("UCM63"):
                raise ConfigEntryNotReady("Configured endpoint is not a UCM630x")
        except UCMAuthError as err:
            raise ConfigEntryAuthFailed("PBX rejected API credentials") from err
        except UCMError as err:
            raise UpdateFailed(str(err)) from err

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self.entry.unique_id or self.entry.entry_id)},
            name=self.entry.title,
            manufacturer="Grandstream",
            model=self.info.get(
                "product-model", self.entry.data.get(CONF_PRODUCT_MODEL)
            ),
            sw_version=self.info.get("prog-version"),
            configuration_url=str(self.api.url.with_path("/")),
        )

    def extension_identifier(self, extension: str) -> tuple[str, str]:
        """Use the PBX identity and extension, not the mutable display name."""
        return (
            DOMAIN,
            f"{self.entry.unique_id or self.entry.entry_id}_extension_{extension}",
        )

    def extension_name(self, extension: str, row: dict) -> str:
        """An assigned PBX display name plus its extension number."""
        fullname = row.get("fullname")
        if isinstance(fullname, str) and fullname.strip():
            return f"{fullname.strip()} ({extension})"
        return f"Extension {extension}"

    def extension_device_info(self, extension: str) -> DeviceInfo:
        """Group extension entities under a separate device linked to the PBX."""
        row = self.data["accounts"].get(extension, {})
        fields = {
            "identifiers": {self.extension_identifier(extension)},
            "name": self.extension_name(extension, row),
            "manufacturer": "Grandstream",
            "model": "PBX extension",
        }
        # HA's modern registry links via a device ID, rather than an
        # identifier shared across config entries. Older HA releases still
        # use via_device; in either case the PBX remains the same device.
        if hasattr(DeviceInfo, "via_device_id"):
            parent = dr.async_get(self.hass).async_get_or_create_from_info(
                config_entry_id=self.entry.entry_id, device_info=self.device_info
            )
            fields["via_device_id"] = parent.id
        else:
            fields["via_device"] = (DOMAIN, self.entry.unique_id or self.entry.entry_id)
        return DeviceInfo(**fields)

    @callback
    def _refresh_extension_names(self, accounts: dict[str, dict]) -> None:
        """Update integration-provided names without changing user overrides."""
        registry = dr.async_get(self.hass)
        for extension, row in accounts.items():
            if "fullname" not in row:
                continue
            identifier = self.extension_identifier(extension)
            if hasattr(registry, "async_get_device_by_identifier"):
                device = registry.async_get_device_by_identifier(
                    identifier, self.entry.entry_id
                )
            else:
                device = registry.async_get_device(identifiers={identifier})
            name = self.extension_name(extension, row)
            if device is not None and device.name != name:
                registry.async_update_device(device.id, name=name)

    @callback
    def _with_push(
        self, baseline: dict[str, Any], *, started: float | None = None
    ) -> dict[str, Any]:
        result = deepcopy(baseline)
        if started is not None:
            # An event received while polling is newer than the start of the
            # poll. Older events must not overwrite authoritative polled state.
            self._account_events = {
                ext: {key: item for key, item in patch.items() if item[0] >= started}
                for ext, patch in self._account_events.items()
                if ext in result.get("accounts", {})
            }
        for ext, patch in self._account_events.items():
            if ext in result.get("accounts", {}):
                result["accounts"][ext].update(
                    {k: item[1] for k, item in patch.items()}
                )
        result["push_connected"] = self.push_connected
        result["push_metrics"] = dict(self._push_metrics)
        # A current SNMP poll is authoritative for known trunk names, unless a
        # push arrived during it. Without SNMP, keep notification-only values
        # until disconnect and never pretend there was an initial status.
        if started is not None and result.get("snmp_trunks") is not None:
            snmp_names = set(result["snmp_trunks"])
            self._trunk_events = {
                key: item
                for key, item in self._trunk_events.items()
                if item[0] >= started
                or not any(
                    str(row.get("trunk_index")) == key
                    and row.get("trunk_name") in snmp_names
                    for row in result.get("trunks") or []
                )
            }
        result["trunk_events"] = {
            key: item[1] for key, item in self._trunk_events.items()
        }
        return result

    @callback
    def _push_changed(self) -> None:
        if self._polled:
            # Do not reset the polling timer or mark unsuccessful HTTP reads
            # successful just because a WebSocket notification arrived.
            self.data = self._with_push(self._polled)
            self.async_update_listeners()

    @callback
    def _on_connection(self, connected: bool) -> None:
        self.push_connected = connected
        if not connected:
            self._account_events.clear()
            self._trunk_events.clear()
            self._push_metrics.clear()
        self._push_changed()

    @callback
    def _on_event(self, name: str, body: Any) -> None:
        accounts, trunks, metrics, calls = decode(name, body)
        now = monotonic()
        for ext, patch in accounts.items():
            if ext in self._polled.get("accounts", {}):
                self._account_events.setdefault(ext, {}).update(
                    {key: (now, val) for key, val in patch.items()}
                )
        known_trunks = {
            str(row.get("trunk_index"))
            for row in (self._polled.get("trunks") or [])
            + (self._polled.get("analog_trunks") or [])
        }
        self._trunk_events.update(
            {key: (now, val) for key, val in trunks.items() if key in known_trunks}
        )
        for key, value in metrics.items():
            if key.startswith("clear_"):
                prefix = key[6:]
                self._push_metrics = {
                    k: v
                    for k, v in self._push_metrics.items()
                    if not k.startswith(prefix)
                }
            else:
                self._push_metrics[key] = value
        self._push_changed()
        # Only the channel operation and generic state are emitted, never
        # phone numbers, names, bridge identifiers, or raw payloads.
        for call in calls:
            self.hass.bus.async_fire(
                f"{DOMAIN}_ucm_call", {"entry_id": self.entry.entry_id, **call}
            )

    async def async_start_push(self) -> None:
        if not self.push_enabled:
            return
        trace = aiohttp.TraceConfig()
        trace.on_request_redirect.append(reject_redirect)
        self._push_session = async_create_clientsession(
            self.hass,
            verify_ssl=self.api.verify_ssl,
            auto_cleanup=False,
            cookie_jar=aiohttp.DummyCookieJar(),
            trace_configs=[trace],
        )
        ws = UCMWebSocket(
            self.api, self._push_session, self._on_event, self._on_connection
        )
        self._push_task = self.entry.async_create_background_task(
            self.hass, ws.run(), "Grandstream UCM push monitoring"
        )

    async def async_stop_push(self) -> None:
        if self._push_task:
            self._push_task.cancel()
            try:
                await self._push_task
            except asyncio.CancelledError:
                pass
            self._push_task = None
        if self._push_session:
            await self._push_session.close()
            self._push_session = None

    def _optional_error(self, key: str, message: str | None) -> None:
        """Log only new or changed failures, and recoveries, not every poll."""
        if message is not None:
            if self._optional_failures.get(key) != message:
                _LOGGER.warning("UCM optional monitoring (%s): %s", key, message)
            self._optional_failures[key] = message
        elif self._optional_failures.pop(key, None) is not None:
            _LOGGER.info("UCM optional monitoring (%s) recovered", key)

    async def _async_update_data(self) -> dict[str, Any]:
        started = monotonic()
        try:
            health = await self.api.health()
            accounts = await self.api.accounts()
        except UCMAuthError as err:
            raise ConfigEntryAuthFailed("PBX rejected API credentials") from err
        except UCMError as err:
            raise UpdateFailed(str(err)) from err
        if (
            self.entry.unique_id
            != f"ucm_{str(health.get('serial-number', '')).strip().lower()}"
        ):
            raise UpdateFailed("PBX identity differs from configured device")
        result: dict[str, Any] = {
            "health": health,
            "accounts": {
                str(row["extension"]): row for row in accounts if row.get("extension")
            },
        }
        # Older firmware and API policies may not support all optional reads.
        # Unknown or failed reads must not be mistaken for an empty PBX.
        for key, method in (
            ("trunks", self.api.trunks),
            ("analog_trunks", self.api.analog_trunks),
            ("bridged", self.api.bridged_calls),
            ("unbridged", self.api.unbridged_calls),
        ):
            try:
                result[key] = await method()
                self._optional_error(key, None)
            except UCMAuthError as err:
                raise ConfigEntryAuthFailed("PBX rejected API credentials") from err
            except UCMError as err:
                result[key] = None
                self._optional_error(key, str(err))
        if self.snmp:
            try:
                result["snmp"] = await self.snmp.metrics()
                self._optional_error("snmp", None)
            except UCMSNMPError:
                result["snmp"] = None
                self._optional_error("snmp", "SNMPv3 system health query failed")
            if result["snmp"] is not None:
                try:
                    result["snmp_trunks"] = await self.snmp.trunk_states()
                    self._optional_error("snmp_trunks", None)
                except UCMSNMPError:
                    result["snmp_trunks"] = None
                    self._optional_error("snmp_trunks", "SNMPv3 trunk query failed")
        self._refresh_extension_names(result["accounts"])
        self._polled = result
        return self._with_push(result, started=started)


async def async_setup_ucm(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Load a PBX using an isolated path, with no device provisioning."""
    api = UCMClient(
        async_get_clientsession(hass),
        entry.data[CONF_HOST],
        entry.data.get(CONF_PORT, DEFAULT_UCM_PORT),
        entry.data[CONF_USERNAME],
        decrypt_password(entry.data[CONF_PASSWORD], entry.unique_id or entry.entry_id),
        verify_ssl=entry.data.get(CONF_VERIFY_SSL, True),
    )
    coordinator = UCMCoordinator(hass, entry, api)
    try:
        await coordinator.async_config_entry_first_refresh()
        entry.runtime_data = {"ucm": coordinator}
        await hass.config_entries.async_forward_entry_setups(entry, UCM_PLATFORMS)
        await coordinator.async_start_push()
        async_register_ucm_services(hass)
    except BaseException:
        await coordinator.async_stop_push()
        if coordinator.snmp:
            coordinator.snmp.close()
        await api.close()
        raise
    return True


async def async_unload_ucm(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload PBX platforms and close its session."""
    if not await hass.config_entries.async_unload_platforms(entry, UCM_PLATFORMS):
        return False
    coordinator = entry.runtime_data["ucm"]
    async with coordinator.call_lock:
        coordinator.closing = True
        await coordinator.async_stop_push()
        if coordinator.snmp:
            coordinator.snmp.close()
        await coordinator.api.close()
    return True
