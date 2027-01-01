"""Independent, polling-only handset coordinator for Grandstream Home."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta
from time import monotonic
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_DEVICE_TYPE,
    CONF_PASSWORD,
    CONF_PHONE_CONTROL,
    CONF_PHONE_FINGERPRINT,
    CONF_PHONE_MAC,
    CONF_PHONE_PBX_ID,
    CONF_PRODUCT_MODEL,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    DEVICE_TYPE_UCM,
    DOMAIN,
)
from .phone_api import (
    LEGACY_STATUS_MODELS,
    AccountLocked,
    GrandstreamClient,
    GrandstreamError,
    InvalidAuth,
    SessionTakenOver,
    async_get_model_info,
    base_url,
)
from .phone_gxv import GXV_MODELS, GXVClient
from .phone_inventory import VERIFIED_MODELS, account_ownership, phone_unique_id
from .phone_tls import tls_policy
from .phone_wp820 import WP820_MODELS, WP820Client
from .utils import decrypt_password

_LOGGER = logging.getLogger(__name__)
PHONE_PLATFORMS = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SWITCH,
]
CONF_MANAGED_ACCOUNTS = "phone_managed_accounts"


# P-values and scales from the MIT reference, only enabled for explicitly
# supported models. Reading a value with an unknown key does not confer write
# permission. Never expose generic P-value services or provisioning writes.
@dataclass(frozen=True)
class Setting:
    key: str
    label: str
    kind: str
    values: tuple[str, ...]
    scale: float = 1.0


def settings_for(model: str) -> dict[str, Setting]:
    if model not in VERIFIED_MODELS:
        return {}
    brightness = (
        ("0", "1", "2", "3", "4", "5", "6", "7", "8")
        if model == "GRP2602P"
        else tuple(str(i) for i in range(10, 101, 10))
    )
    settings = (
        Setting(
            "334",
            "LCD brightness",
            "number",
            brightness,
            12.5 if model == "GRP2602P" else 1,
        ),
        Setting("8352", "Ring volume", "number", tuple(map(str, range(11)))),
        Setting("sp_vol", "Speaker volume", "number", tuple(map(str, range(1, 9)))),
        Setting("hn_vol", "Earpiece volume", "number", tuple(map(str, range(1, 9)))),
        Setting(
            "1413",
            "Backlight timeout",
            "select",
            ("0", "15", "30", "60", "120", "300", "600", "1200", "1800"),
        ),
        Setting("22234", "Keypad backlight", "select", ("0", "1", "2")),
        Setting("351", "Missed call backlight", "select", ("0", "1", "2")),
        Setting("82311", "Ringer mode", "select", ("0", "1", "2")),
        Setting("1439", "Headset ringing", "select", ("0", "1", "2")),
        Setting(":dnd", "Do not disturb", "switch", ("0", "1")),
        Setting("82312", "Notification sound", "switch", ("0", "1")),
        Setting("82314", "Vibrate on calls", "switch", ("0", "1")),
        Setting("82315", "Vibrate on notifications", "switch", ("0", "1")),
        Setting("22651", "Silent while charging", "switch", ("0", "1")),
        # Notification LEDs are inverted in the web API.
        *(
            Setting(key, label, "inverted_switch", ("0", "1"))
            for key, label in (
                ("82285", "Incoming call LED"),
                ("82286", "Missed call LED"),
                ("82288", "Charged LED"),
                ("82289", "Voicemail LED"),
                ("82290", "Message LED"),
            )
        ),
    )
    # Known GRP2612P firmware ignores DND and call volume writes. Do not offer
    # controls whose validity differs by firmware on that model.
    return {
        s.key: s
        for s in settings
        if not (model == "GRP2612P" and s.key in {":dnd", "sp_vol", "hn_vol"})
    }


def safe_accounts(rows: list[dict]) -> list[dict]:
    result = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or not str(row.get("id", "")).isdigit():
            continue
        slot = int(row["id"])
        ext = row.get("sip_id")
        if (
            slot not in range(1, 17)
            or slot in seen
            or not isinstance(ext, str)
            or not ext.strip()
        ):
            continue
        seen.add(slot)
        result.append(
            {
                "id": slot,
                "sip_id": ext[:64],
                "sip_server": str(row.get("sip_server", ""))[:255],
                "reg": registration(row.get("reg")),
            }
        )
    return result


def find_pbx(
    hass: HomeAssistant, mac: str, host: str, accounts: list[dict]
) -> tuple[str | None, set[int]]:
    """Find a unique loaded UCM with matching MAC, IP, account and SIP server."""
    matches = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.data.get(CONF_DEVICE_TYPE) != DEVICE_TYPE_UCM:
            continue
        coordinator = (getattr(entry, "runtime_data", None) or {}).get("ucm")
        if not coordinator or not coordinator.last_update_success:
            continue
        data = coordinator.data or {}
        if not any(
            row["mac"] == mac and row["ip"] == host
            for row in data.get("phone_inventory") or []
        ):
            continue
        matched = account_ownership(
            accounts, entry.data[CONF_HOST], set(data.get("accounts", {}))
        )
        if matched:
            matches.append((entry.entry_id, matched))
    return matches[0] if len(matches) == 1 else (None, set())


def persisted_ownership(
    hass: HomeAssistant, entry: ConfigEntry, accounts: list[dict]
) -> tuple[str | None, set[int]]:
    """Keep confirmed account ownership through reload ordering, not IP or account changes."""
    pbx_id = entry.data.get(CONF_PHONE_PBX_ID)
    pbx = hass.config_entries.async_get_entry(pbx_id) if pbx_id else None
    if not pbx or pbx.data.get(CONF_DEVICE_TYPE) != DEVICE_TYPE_UCM:
        return None, set()
    stored = entry.data.get(CONF_MANAGED_ACCOUNTS, [])
    # Exact account tuples, including configured SIP server; no loose matches.
    matches = {
        row["id"]
        for row in accounts
        if any(
            all(row[k] == old.get(k) for k in ("id", "sip_id", "sip_server"))
            and old.get("pbx_host") == pbx.data.get(CONF_HOST)
            for old in stored
        )
    }
    return (pbx_id, matches) if matches else (None, set())


def managed_ownership(
    hass: HomeAssistant, entry: ConfigEntry, accounts: list[dict]
) -> tuple[str | None, set[int]]:
    pbx_id, slots = find_pbx(
        hass, entry.data[CONF_PHONE_MAC], entry.data[CONF_HOST], accounts
    )
    if pbx_id:
        return pbx_id, slots
    # Only reuse the enrollment mapping when UCM has not yet loaded or is
    # unreachable. A successful inventory that disagrees is authoritative.
    pbx = hass.config_entries.async_get_entry(entry.data.get(CONF_PHONE_PBX_ID, ""))
    coordinator = (getattr(pbx, "runtime_data", None) or {}).get("ucm") if pbx else None
    if (
        coordinator
        and coordinator.last_update_success
        and coordinator.data.get("phone_inventory") is not None
    ):
        return None, set()
    return persisted_ownership(hass, entry, accounts)


def int_range(value: Any, low: int, high: int) -> int | None:
    try:
        result = int(str(value))
    except (ValueError, TypeError):
        return None
    return result if low <= result <= high else None


def registration(value: Any) -> bool | None:
    return {"0": False, "1": True, "false": False, "true": True}.get(str(value).lower())


class PhoneCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """One session and write lock per physical handset, no webhook side effects."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        session: aiohttp.ClientSession,
        native_session: aiohttp.ClientSession | None = None,
    ):
        super().__init__(
            hass,
            _LOGGER,
            name="Grandstream handset",
            config_entry=entry,
            update_interval=timedelta(seconds=60),
        )
        self.entry = entry
        self.session = session
        self.native_session = native_session
        self.model = entry.data[CONF_PRODUCT_MODEL]
        self.mac = entry.data[CONF_PHONE_MAC]
        self.wp820 = self.model in WP820_MODELS
        self.gxv = self.model in GXV_MODELS or self.wp820
        self.legacy_status = self.model in LEGACY_STATUS_MODELS
        self.tls = tls_policy(
            entry.data.get(CONF_VERIFY_SSL, True),
            entry.data.get(CONF_PHONE_FINGERPRINT),
        )
        self.api = (
            (WP820Client if self.wp820 else GXVClient)(
                session,
                entry.data[CONF_HOST],
                entry.data[CONF_USERNAME],
                decrypt_password(
                    entry.data[CONF_PASSWORD], entry.unique_id or entry.entry_id
                ),
                verify_ssl=self.tls,
                expected_mac=self.mac,
                native_session=native_session,
            )
            if self.gxv
            else GrandstreamClient(
                session,
                entry.data[CONF_HOST],
                entry.data[CONF_USERNAME],
                decrypt_password(
                    entry.data[CONF_PASSWORD], entry.unique_id or entry.entry_id
                ),
                verify_ssl=self.tls,
                takeover_window=120,
                legacy_status=self.legacy_status,
                expected_mac=self.mac,
            )
        )
        self.lock = asyncio.Lock()
        self.backoff = 0.0
        self.auth_failed = False
        self.closing = False
        self.settings = settings_for(self.model)
        self.control = bool(entry.data.get(CONF_PHONE_CONTROL, False) and self.settings)
        self.has_wifi = not (self.legacy_status or self.wp820) and (
            self.model.startswith("WP") or self.model.endswith("W")
        )
        self.has_battery = not (
            self.legacy_status or self.wp820
        ) and self.model.startswith("WP")
        self.has_voicemail = not (self.gxv or self.legacy_status)
        self._native_health: dict[str, Any] = {}
        self._native_health_checked: float | None = None
        self._legacy_health: dict[str, Any] = {}
        self._legacy_health_checked: float | None = None
        self.accounts = []
        self.pbx_id = None
        self.managed_slots = set()

    @property
    def device_info(self) -> DeviceInfo:
        parent = (
            self.hass.config_entries.async_get_entry(self.pbx_id)
            if self.pbx_id
            else None
        )
        fields = dict(
            identifiers={(DOMAIN, phone_unique_id(self.mac))},
            connections={(CONNECTION_NETWORK_MAC, self.mac)},
            name=self.entry.title,
            manufacturer="Grandstream",
            model=self.model,
            sw_version=self.api.login_info.firmware if self.api.login_info else None,
            configuration_url=base_url(self.entry.data[CONF_HOST]),
        )
        if self.gxv and isinstance(self.api.health_info, dict):
            fields["hw_version"] = self.api.health_info.get("hardware_revision")
        if parent and parent.unique_id:
            # Modern Home Assistant's via_device_id takes an actual device id.
            from homeassistant.helpers import device_registry as dr

            registry = dr.async_get(self.hass)
            if hasattr(registry, "async_get_device_by_identifier"):
                parent_device = registry.async_get_device_by_identifier(
                    (DOMAIN, parent.unique_id), parent.entry_id
                )
            else:
                parent_device = registry.async_get_device(
                    identifiers={(DOMAIN, parent.unique_id)}
                )
            if parent_device:
                if hasattr(DeviceInfo, "via_device_id"):
                    fields["via_device_id"] = parent_device.id
                else:
                    fields["via_device"] = (DOMAIN, parent.unique_id)
        return DeviceInfo(**fields)

    async def _async_setup(self) -> None:
        try:
            if not self.gxv:
                model = await async_get_model_info(
                    self.session,
                    self.api.host,
                    verify_ssl=self.tls,
                )
                if str(model.get("model", "")).upper() != self.model:
                    raise InvalidAuth("handset model changed")
            await self.api.async_login()
            self.accounts = safe_accounts(await self.api.async_get_accounts())
        except (AccountLocked, InvalidAuth) as err:
            raise ConfigEntryAuthFailed(
                "Handset authentication failed or identity changed"
            ) from err
        except GrandstreamError as err:
            raise UpdateFailed(str(err)) from err
        self.pbx_id, self.managed_slots = managed_ownership(
            self.hass, self.entry, self.accounts
        )

    async def _optional(self, method):
        try:
            return await method()
        except (InvalidAuth, AccountLocked, SessionTakenOver):
            raise
        except GrandstreamError:
            return None

    async def _poll(self) -> dict[str, Any]:
        # Probe required settings to establish connectivity. No generic reads
        # of SIP passwords or subscriber details are exposed.
        started = monotonic()
        accounts = safe_accounts(await self.api.async_get_accounts())
        response_ms = round((monotonic() - started) * 1000)
        slots = [a["id"] for a in accounts]
        if self.gxv:
            result = {
                "settings": {},
                "uptime": await self.api.async_get_uptime(),
                "api_response_ms": response_ms,
                "accounts": {a["id"]: {"registered": a.get("reg")} for a in accounts},
            }
            if isinstance(self.api.health_info, dict):
                result.update(
                    {
                        key: self.api.health_info[key]
                        for key in ("android_version", "cpe_version")
                        if key in self.api.health_info
                    }
                )
            # Separate native web health is enabled by default for GXV admin
            # enrollment. Its failure must never take down external API status.
            now = monotonic()
            if (
                self._native_health_checked is None
                or now - self._native_health_checked >= 300
            ):
                native = await self.api.async_get_native_health()
                self._native_health = native if isinstance(native, dict) else {}
                self._native_health_checked = now
            result.update(self._native_health)
            if not slots or not set(slots).issubset(self.managed_slots):
                status = await self.api.async_get_phone_status()
                result["call_state"] = {
                    "available": "idle",
                    "ringing": "ringing",
                    "busy": "busy",
                }.get(status)
            return result
        keys = list(self.settings)
        keys.extend(f":unread_vm_{n}" for n in slots if n not in self.managed_slots)
        values = {} if self.legacy_status else await self.api.async_get_values(keys)
        result = {
            "api_response_ms": response_ms,
            "settings": {
                k: v
                for k, v in values.items()
                if k in self.settings and v in self.settings[k].values
            },
            "accounts": {
                a["id"]: {
                    "registered": a.get("reg"),
                    "voicemail": int_range(
                        values.get(f":unread_vm_{a['id']}"), 0, 100000
                    ),
                }
                for a in accounts
            },
        }
        if self.legacy_status:
            # Health reads are separate from essential telephony status, sampled
            # once per five minutes to avoid unnecessary wireless wakeups.
            now = monotonic()
            if (
                self._legacy_health_checked is None
                or now - self._legacy_health_checked >= 300
            ):
                uptime = await self._optional(self.api.async_get_legacy_uptime)
                self._legacy_health = {
                    "uptime": uptime[0] if uptime else None,
                    "uptime_precision": uptime[1] if uptime else None,
                    "user_space_used": await self._optional(
                        self.api.async_get_legacy_storage
                    ),
                    "database_status": await self._optional(
                        self.api.async_get_legacy_database
                    ),
                }
                self._legacy_health_checked = now
            result.update(self._legacy_health)
        # Physical call status is useful for standalone/mixed-account phones;
        # a fully UCM-managed phone uses authoritative PBX telephony entities.
        if not slots or not set(slots).issubset(self.managed_slots):
            lines = await self._optional(self.api.async_get_line_status)
            status = await self._optional(self.api.async_get_phone_status)
            states = {
                line.get("state") for line in lines or [] if isinstance(line, dict)
            }
            ordered = (
                ("ringing", "ringing"),
                ("connected", "connected"),
                ("conference", "connected"),
                ("dialing", "dialing"),
                ("calling", "dialing"),
                ("ringback", "dialing"),
                ("onhold", "on_hold"),
            )
            result["call_state"] = next(
                (value for key, value in ordered if key in states),
                "idle"
                if states == {"idle"}
                else {"available": "idle", "ringing": "ringing", "busy": "busy"}.get(
                    status
                ),
            )
        if self.has_wifi:
            wifi = await self._optional(self.api.async_get_wifi_status)
            if wifi and wifi.get("connected") is not False:
                result["wifi_signal"] = int_range(wifi.get("signal"), 0, 4)
        if (
            self.has_battery
            and self.api.login_info
            and self.api.login_info.role == "admin"
        ):
            battery = await self._optional(self.api.async_get_battery_status)
            if battery:
                result["battery"] = int_range(battery.get("capacity"), 0, 100)
                if battery.get("status") in {"Full", "Charging", "Discharging"}:
                    result["on_charger"] = battery["status"] in {"Charging", "Full"}
        return result

    async def _async_update_data(self) -> dict:
        async with self.lock:
            if self.auth_failed:
                raise ConfigEntryAuthFailed("Reauthenticate handset")
            if self.closing or monotonic() < self.backoff:
                raise UpdateFailed("Handset temporarily unavailable; session backoff")
            try:
                return await self._poll()
            except (InvalidAuth, AccountLocked) as err:
                self.auth_failed = True
                raise ConfigEntryAuthFailed(
                    "Handset authentication failed; retries stopped"
                ) from err
            except SessionTakenOver as err:
                self.backoff = monotonic() + 300
                raise UpdateFailed(
                    "Handset session in use; waiting five minutes"
                ) from err
            except GrandstreamError as err:
                raise UpdateFailed(str(err)) from err

    async def write(self, key: str, value: str) -> None:
        async with self.lock:
            if (
                not self.control
                or self.auth_failed
                or self.closing
                or monotonic() < self.backoff
                or not self.last_update_success
                or key not in (self.data or {}).get("settings", {})
                or value not in self.settings[key].values
            ):
                raise HomeAssistantError(
                    "Handset setting unavailable or control not enabled"
                )
            try:
                await self.api.async_set_values({key: value})
            except (InvalidAuth, AccountLocked) as err:
                self.auth_failed = True
                self.entry.async_start_reauth(self.hass)
                raise HomeAssistantError("Handset authentication failed") from err
            except SessionTakenOver as err:
                self.backoff = monotonic() + 300
                raise HomeAssistantError(
                    "Handset session in use; no change made"
                ) from err
            except GrandstreamError as err:
                raise HomeAssistantError(str(err)) from err
        await self.async_request_refresh()

    async def close(self) -> None:
        async with self.lock:
            self.closing = True
            try:
                await self.api.async_logout()
            finally:
                await self.session.close()
                if (
                    self.native_session is not None
                    and self.native_session is not self.session
                ):
                    await self.native_session.close()


async def async_setup_phone(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    session = async_create_clientsession(
        hass,
        cookie_jar=(
            aiohttp.CookieJar(unsafe=True)
            if entry.data[CONF_PRODUCT_MODEL] in GXV_MODELS | WP820_MODELS
            else aiohttp.DummyCookieJar()
        ),
        auto_cleanup=False,
    )
    native_session = (
        async_create_clientsession(
            hass,
            cookie_jar=(
                aiohttp.CookieJar(unsafe=True)
                if entry.data[CONF_PRODUCT_MODEL] in WP820_MODELS
                else aiohttp.DummyCookieJar()
            ),
            auto_cleanup=False,
        )
        if entry.data[CONF_PRODUCT_MODEL] in GXV_MODELS | WP820_MODELS
        else None
    )
    coordinator = PhoneCoordinator(hass, entry, session, native_session)
    try:
        await coordinator.async_config_entry_first_refresh()
        entry.runtime_data = {"phone": coordinator}
        await hass.config_entries.async_forward_entry_setups(entry, PHONE_PLATFORMS)
    except BaseException:
        await coordinator.close()
        raise
    return True


async def async_unload_phone(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if not await hass.config_entries.async_unload_platforms(entry, PHONE_PLATFORMS):
        return False
    await entry.runtime_data["phone"].close()
    return True
