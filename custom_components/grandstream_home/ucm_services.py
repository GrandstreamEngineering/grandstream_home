"""Explicit, opt-in and PBX-local call actions."""

from __future__ import annotations

import re

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.service import async_register_admin_service

from .const import CONF_DEVICE_TYPE, CONF_UCM_CALL_CONTROL, DEVICE_TYPE_UCM, DOMAIN
from .ucm_api import UCMError
from .utils import get_config_entry_ids_compat

EXTENSION = vol.All(cv.string, vol.Match(r"^[0-9]{1,16}$"))
SERVICE_DIAL = "ucm_dial_extension"
SERVICE_TRANSFER = "ucm_transfer_call"
SERVICE_PAGE = "ucm_multicast_page"
BASE = {vol.Required("device_id"): cv.string}
SCHEMAS = {
    SERVICE_DIAL: vol.Schema(
        {**BASE, vol.Required("caller"): EXTENSION, vol.Required("callee"): EXTENSION}
    ),
    SERVICE_TRANSFER: vol.Schema(
        {
            **BASE,
            vol.Required("source_extension"): EXTENSION,
            vol.Required("destination_extension"): EXTENSION,
        }
    ),
    SERVICE_PAGE: vol.Schema(
        {
            **BASE,
            vol.Required("caller"): EXTENSION,
            vol.Required("paging_group"): EXTENSION,
        }
    ),
}


def active_local_channel(rows: list[dict], extension: str) -> str | None:
    """Select exactly one connected channel for a local extension.

    Never select by caller ID, trunk information, or arbitrary user-provided
    channel. Multiple matches are ambiguous; refuse rather than guessing.
    """
    pattern = re.compile(rf"(?:PJSIP|SIP|IAX2)/{re.escape(extension)}-[A-Fa-f0-9]+\Z")
    matches = {
        value
        for row in rows
        for key in ("channel1", "channel2")
        if isinstance(value := row.get(key), str) and pattern.fullmatch(value)
    }
    return next(iter(matches)) if len(matches) == 1 else None


def registered_extension(accounts: dict, number: str) -> bool:
    row = accounts.get(number, {})
    return row.get("status") in ("Idle", "InUse", "Busy", "Ringing") and row.get(
        "out_of_service"
    ) not in ("yes", "1", 1, True)


@callback
def async_register_ucm_services(hass: HomeAssistant) -> None:
    """Register once; every invocation revalidates target config entry and PBX."""

    async def handle(call: ServiceCall) -> None:
        device = dr.async_get(hass).async_get(call.data["device_id"])
        if not device:
            raise HomeAssistantError("Select a loaded Grandstream UCM device")
        entries = [
            entry
            for entry_id in get_config_entry_ids_compat(device)
            if (entry := hass.config_entries.async_get_entry(entry_id))
            and entry.domain == DOMAIN
            and entry.data.get(CONF_DEVICE_TYPE) == DEVICE_TYPE_UCM
            and (DOMAIN, entry.unique_id) in device.identifiers
            and entry.data.get(CONF_UCM_CALL_CONTROL, False)
            and entry.state is ConfigEntryState.LOADED
            and (getattr(entry, "runtime_data", None) or {}).get("ucm") is not None
        ]
        if len(entries) != 1:
            raise HomeAssistantError("Local call services are not enabled for this UCM")
        entry = entries[0]
        coordinator = entry.runtime_data["ucm"]
        api = coordinator.api
        async with coordinator.call_lock:
            if coordinator.closing:
                raise HomeAssistantError("UCM is unloading")
            try:
                health = await api.health()
                if (
                    entry.unique_id
                    != f"ucm_{str(health.get('serial-number', '')).strip().lower()}"
                ):
                    raise HomeAssistantError(
                        "PBX identity differs from configured device"
                    )
                accounts = {
                    str(row["extension"]): row
                    for row in await api.accounts()
                    if row.get("extension")
                }
                if call.service == SERVICE_DIAL:
                    caller, callee = call.data["caller"], call.data["callee"]
                    if caller == callee or not all(
                        registered_extension(accounts, n) for n in (caller, callee)
                    ):
                        raise HomeAssistantError(
                            "Choose two distinct registered local extensions"
                        )
                    await api.dial_extension(caller, callee)
                elif call.service == SERVICE_TRANSFER:
                    source, dest = (
                        call.data["source_extension"],
                        call.data["destination_extension"],
                    )
                    if source == dest or not all(
                        registered_extension(accounts, n) for n in (source, dest)
                    ):
                        raise HomeAssistantError(
                            "Choose two distinct registered local extensions"
                        )
                    channel = active_local_channel(await api.bridged_calls(), source)
                    if not channel:
                        raise HomeAssistantError(
                            "Source extension needs exactly one connected local channel"
                        )
                    await api.transfer(channel, dest)
                elif call.service == SERVICE_PAGE:
                    caller, group = call.data["caller"], call.data["paging_group"]
                    if not registered_extension(accounts, caller):
                        raise HomeAssistantError("Choose a registered local extension")
                    groups = await api.paging_groups()
                    if not any(
                        str(g.get("extension")) == group
                        and g.get("paginggroup_type") == "3way"
                        for g in groups
                    ):
                        raise HomeAssistantError(
                            "Choose an existing multicast paging group"
                        )
                    await api.multicast_page(caller, group)
            except UCMError:
                # Do not expose the PBX response or retry uncertain call actions.
                raise HomeAssistantError(
                    "PBX call action failed; check the phone before retrying"
                ) from None

    for name, schema in SCHEMAS.items():
        if not hass.services.has_service(DOMAIN, name):
            async_register_admin_service(hass, DOMAIN, name, handle, schema=schema)
