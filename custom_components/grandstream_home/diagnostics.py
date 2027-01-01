"""Privacy-preserving config entry diagnostics."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF_DEVICE_TYPE, DEVICE_TYPE_PHONE, DEVICE_TYPE_UCM


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict:
    """Return only capability and health flags, never raw device data."""
    device_type = entry.data.get(CONF_DEVICE_TYPE)
    if device_type == DEVICE_TYPE_PHONE:
        coordinator = (getattr(entry, "runtime_data", None) or {}).get("phone")
        if coordinator is None:
            return {"device_type": device_type, "loaded": False}
        return {"device_type": device_type, "loaded": True,
                "model": coordinator.model,
                "api_available": coordinator.last_update_success,
                "controls_enabled": coordinator.control,
                "managed_account_count": len(coordinator.managed_slots),
                "firmware": coordinator.api.login_info.firmware if coordinator.api.login_info else None}
    if device_type != DEVICE_TYPE_UCM:
        # Do not invoke the GDS/GNS API or expose stored credentials, webhooks,
        # or camera configuration merely to export diagnostics.
        return {"device_type": device_type}
    coordinator = (getattr(entry, "runtime_data", None) or {}).get("ucm")
    if coordinator is None:
        return {"device_type": device_type, "loaded": False}
    data = coordinator.data or {}
    return {
        "device_type": device_type,
        "loaded": True,
        "model": coordinator.info.get("product-model"),
        "firmware": coordinator.info.get("prog-version"),
        "http_available": coordinator.last_update_success,
        "extensions_available": "accounts" in data and coordinator.last_update_success,
        "trunk_inventory_available": data.get("trunks") is not None
        and coordinator.last_update_success,
        "phone_inventory_available": data.get("phone_inventory") is not None,
        "push_enabled": coordinator.push_enabled,
        "push_connected": coordinator.push_connected,
        "snmp_enabled": coordinator.snmp is not None,
        "snmp_available": bool(data.get("snmp")) and coordinator.last_update_success,
    }
