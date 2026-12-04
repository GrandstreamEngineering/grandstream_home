"""Switch platform for Grandstream GWN Switch integration."""

from __future__ import annotations

import logging
from typing import Any

from grandstream_home_api import GWNSwitchAPI
from homeassistant.components.switch import (
    SwitchDeviceClass,
    SwitchEntity,
    SwitchEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_BLOCK_CLIENT, CONF_PRODUCT_MODEL, DEVICE_TYPE_GWN_SWITCH, DOMAIN
from .coordinator import GWNSwitchCoordinator
from .device import GrandstreamDevice

_LOGGER = logging.getLogger(__name__)

PORT_ENABLE_DESCRIPTION = SwitchEntityDescription(
    key="port_enable",
    translation_key="port_enable",
    device_class=SwitchDeviceClass.SWITCH,
)

PORT_POE_DESCRIPTION = SwitchEntityDescription(
    key="port_poe",
    translation_key="port_poe",
    device_class=SwitchDeviceClass.OUTLET,
)

BLOCK_CLIENT_DESCRIPTION = SwitchEntityDescription(
    key="block_client",
    translation_key="block_client",
    device_class=SwitchDeviceClass.SWITCH,
    entity_category=EntityCategory.CONFIG,
)


class GWNSwitchPortEnableEntity(CoordinatorEntity[GWNSwitchCoordinator], SwitchEntity):
    """Switch entity to enable/disable a physical port."""

    entity_description: SwitchEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: GWNSwitchCoordinator,
        device: GrandstreamDevice,
        description: SwitchEntityDescription,
        port_val: str,
        port_name: str,
        port_type: str,
        initial_admin_status: bool = True,
    ) -> None:
        """Initialize port enable switch."""
        super().__init__(coordinator)
        self._device = device
        self.entity_description = description
        self._port_val = port_val
        self._port_name = port_name
        self._port_type = port_type
        # Convert API port name to GE/TE format for portList parameter
        self._ge_name = GWNSwitchAPI.port_name_to_ge(port_name, port_type)
        self._attr_unique_id = f"{device.unique_id}_port_{port_val}_enable"
        self._attr_device_info = device.device_info
        self._attr_translation_placeholders = {"port_name": self._port_name}
        self._admin_status = initial_admin_status

    @property
    def is_on(self) -> bool:
        """Return True if port is enabled.

        Driven by the user's intent (``self._admin_status``), not by the
        coordinator's ``adminStatus``. ``async_request_refresh`` is debounced,
        so a refresh fired right after a toggle can return a snapshot queried
        before the device committed the change and wrongly flip the switch
        back (the same "reset then recover" seen on PoE/block switches). Mirror
        ``GWNBlockClientEntity``: derive state from the action's outcome, and
        let a later poll correct it only if the device genuinely rejected it.
        """
        return self._admin_status

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable the port."""
        _LOGGER.info("Turning ON port %s (ge_name=%s)", self._port_val, self._ge_name)
        await self._set_port_admin_status(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable the port."""
        _LOGGER.info("Turning OFF port %s (ge_name=%s)", self._port_val, self._ge_name)
        await self._set_port_admin_status(False)

    async def _set_port_admin_status(self, admin_status: bool) -> None:
        """Set port admin status via API (optimistic UI update).

        The switch/icon is flipped immediately on the user action, then the
        (slow) device round-trip runs; on failure the state is reverted. This
        avoids the "icon only updates seconds after the API returns" lag.
        """
        api = self._get_api()
        if not api:
            _LOGGER.error("API not available for port %s", self._ge_name)
            return

        _LOGGER.info(
            "Setting port %s admin_status=%s via API (ge_name=%s)",
            self._port_val,
            admin_status,
            self._ge_name,
        )

        # Optimistic update: reflect the user's action right away.
        self._admin_status = admin_status
        self.async_write_ha_state()

        try:
            success = await self.hass.async_add_executor_job(
                api.set_port_admin_status, self._port_name, admin_status
            )
            if success:
                # Fire-and-forget the refresh to sync other data; the state
                # is already correct from the optimistic update above.
                self.hass.async_create_task(self.coordinator.async_request_refresh())
            else:
                self._admin_status = not admin_status
                self.async_write_ha_state()
                _LOGGER.error(
                    "Failed to set port %s admin status to %s",
                    self._ge_name,
                    admin_status,
                )
        except (OSError, ValueError, RuntimeError) as err:
            self._admin_status = not admin_status
            self.async_write_ha_state()
            _LOGGER.error("Error setting port %s admin status: %s", self._ge_name, err)

    def _get_api(self):
        """Get API instance."""
        config_entry = None
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.entry_id == self.coordinator.entry_id:
                config_entry = entry
                break
        api = None
        if (
            config_entry
            and hasattr(config_entry, "runtime_data")
            and config_entry.runtime_data
        ):
            api = config_entry.runtime_data.get("api")
        if not api:
            api = self.hass.data[DOMAIN][self.coordinator.entry_id].get("api")
        return api


class GWNSwitchPoeEntity(CoordinatorEntity[GWNSwitchCoordinator], SwitchEntity):
    """Switch entity to control PoE on a port (on/off)."""

    entity_description: SwitchEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: GWNSwitchCoordinator,
        device: GrandstreamDevice,
        description: SwitchEntityDescription,
        port_val: str,
        port_name: str,
        port_type: str,
        initial_mode: str = "Automatic",
    ) -> None:
        """Initialize PoE port switch."""
        super().__init__(coordinator)
        self._device = device
        self.entity_description = description
        self._port_val = port_val
        self._port_name = port_name
        self._port_type = port_type
        self._ge_name = GWNSwitchAPI.port_name_to_ge(port_name, port_type)
        self._attr_unique_id = f"{device.unique_id}_port_{port_val}_poe"
        self._attr_device_info = device.device_info
        self._attr_translation_placeholders = {"port_name": self._port_name}
        self._mode = initial_mode

    def _find_port_info(self) -> dict[str, Any] | None:
        """Find port info entry for this port."""
        ports = self.coordinator.data.get("ports", [])
        for port in ports:
            if isinstance(port, dict) and str(port.get("val", "")) == self._port_val:
                return port
        return None

    @property
    def is_on(self) -> bool:
        """Return True if PoE is enabled on this port.

        Driven by the user's intent (``self._mode``), not by the coordinator's
        ``mode``. Right after ``async_turn_on`` the API call succeeds but the
        coordinator snapshot still holds the old ``mode``, so reading it would
        make the immediate ``async_write_ha_state()`` render the old state and
        the icon would only flip once the (possibly debounced/slow) refresh
        brings the new mode — i.e. a visible lag. Mirror
        ``GWNBlockClientEntity`` / port-enable: derive state from the action
        outcome; the periodic poll corrects it only if the device rejects.
        """
        return self._mode in ("Automatic", "Forcepowe")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return PoE mode and live power state as extra state attributes."""
        attrs: dict[str, Any] = {"poe_mode": self._mode}
        port_info = self._find_port_info()
        if port_info and port_info.get("powerflag"):
            attrs["poe_powerflag"] = port_info["powerflag"]
        return attrs

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable PoE on this port."""
        _LOGGER.info(
            "Turning ON PoE port %s (ge_name=%s)", self._port_val, self._ge_name
        )
        await self._set_poe_mode("Automatic")

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable PoE on this port."""
        _LOGGER.info(
            "Turning OFF PoE port %s (ge_name=%s)", self._port_val, self._ge_name
        )
        await self._set_poe_mode("Shutdown")

    async def _set_poe_mode(self, mode: str) -> None:
        """Set PoE mode via API (optimistic UI update).

        The switch/icon is flipped immediately on the user action, then the
        (slow) device round-trip runs; on failure the state is reverted. This
        avoids the "icon only updates seconds after the API returns" lag.
        """
        api = self._get_api()
        if not api:
            _LOGGER.error("API not available for PoE port %s", self._ge_name)
            return

        # Optimistic update: reflect the user's action right away.
        self._mode = mode
        self.async_write_ha_state()

        try:
            success = await self.hass.async_add_executor_job(
                api.set_poe_port_mode, self._ge_name, mode
            )
            if success:
                # Fire-and-forget the refresh to sync other data; the state
                # is already correct from the optimistic update above.
                self.hass.async_create_task(self.coordinator.async_request_refresh())
            else:
                self._mode = "Shutdown" if mode == "Automatic" else "Automatic"
                self.async_write_ha_state()
                _LOGGER.error(
                    "Failed to set PoE port %s mode to %s", self._ge_name, mode
                )
        except (OSError, ValueError, RuntimeError) as err:
            self._mode = "Shutdown" if mode == "Automatic" else "Automatic"
            self.async_write_ha_state()
            _LOGGER.error("Error setting PoE port %s mode: %s", self._ge_name, err)

    def _get_api(self):
        """Get API instance."""
        config_entry = None
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.entry_id == self.coordinator.entry_id:
                config_entry = entry
                break
        api = None
        if (
            config_entry
            and hasattr(config_entry, "runtime_data")
            and config_entry.runtime_data
        ):
            api = config_entry.runtime_data.get("api")
        if not api:
            api = self.hass.data[DOMAIN][self.coordinator.entry_id].get("api")
        return api


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up GWN Switch switch entities."""
    device_type = config_entry.data.get("device_type")
    if device_type != DEVICE_TYPE_GWN_SWITCH:
        return

    coordinator: GWNSwitchCoordinator = hass.data[DOMAIN][config_entry.entry_id][
        "coordinator"
    ]
    device: GrandstreamDevice = hass.data[DOMAIN][config_entry.entry_id]["device"]

    entities: list[SwitchEntity] = []
    ports = coordinator.data.get("ports", [])
    # PoE is only exposed on models ending in "P" (e.g. GWN7802P); non-PoE
    # models (GWN7801, GWN7803, ...) have no PoE functionality at all.
    has_poe = GWNSwitchAPI.model_supports_poe(config_entry.data.get(CONF_PRODUCT_MODEL))

    for port in ports:
        if not isinstance(port, dict):
            continue
        port_val = str(port.get("val", ""))
        port_name = port.get("name", port_val)
        port_type = port.get("type", port.get("typeDescp", "coper"))

        # Port enable/disable switch
        admin_status = GWNSwitchAPI.parse_admin_status(port.get("adminStatus", True))
        entities.append(
            GWNSwitchPortEnableEntity(
                coordinator,
                device,
                PORT_ENABLE_DESCRIPTION,
                port_val,
                port_name,
                port_type,
                initial_admin_status=admin_status,
            )
        )

        # PoE control switch (only for PoE-capable models and ports)
        if has_poe:
            powerflag = port.get("powerflag")
            if powerflag is not None:
                # Prefer the configured mode (from poe_portStatus merge); fall
                # back to deriving it from powerflag. Do NOT pass powerflag
                # directly as initial_mode — is_on judges by mode values
                # (Automatic/Forcepowe), not the on/off powerflag string.
                poe_mode = port.get("mode")
                if not poe_mode:
                    poe_mode = "Automatic" if powerflag == "on" else "Shutdown"
                entities.append(
                    GWNSwitchPoeEntity(
                        coordinator,
                        device,
                        PORT_POE_DESCRIPTION,
                        port_val,
                        port_name,
                        port_type,
                        initial_mode=poe_mode,
                    )
                )

    async_add_entities(entities)

    # Block client switches (only for selected clients in options)
    block_clients = config_entry.options.get(CONF_BLOCK_CLIENT, [])
    if block_clients:
        # Build MAC → key lookup from current data.
        # Normalize MAC to uppercase to match the options selection (which is
        # uppercased in the Options Flow).
        mac_entries = coordinator.data.get("mac_entries", [])
        mac_key_map: dict[str, str] = {}
        for entry in mac_entries:
            if isinstance(entry, dict):
                mac = entry.get("macAddr", "")
                if mac:
                    mac_key_map[mac.upper()] = entry.get("key", "")

        # Blocked state comes from the MAC filter (block) list, which is the
        # authoritative source — a client may already be blocked at startup.
        blocked_macs = coordinator.data.get("blocked_macs", set()) or set()

        block_entities: list[SwitchEntity] = []
        for mac in block_clients:
            entry_key = mac_key_map.get(mac, "")
            block_entities.append(
                GWNBlockClientEntity(
                    coordinator,
                    device,
                    BLOCK_CLIENT_DESCRIPTION,
                    mac_address=mac,
                    entry_key=entry_key,
                    blocked=mac.upper() in blocked_macs,
                )
            )
        async_add_entities(block_entities)


class GWNBlockClientEntity(CoordinatorEntity[GWNSwitchCoordinator], SwitchEntity):
    """Switch entity to block/unblock a network client.

    Semantics are inverted like UniFi: ON = client has network access (not blocked),
    OFF = client is blocked (no network access).
    """

    entity_description: SwitchEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: GWNSwitchCoordinator,
        device: GrandstreamDevice,
        description: SwitchEntityDescription,
        mac_address: str,
        entry_key: str,
        blocked: bool = False,
    ) -> None:
        """Initialize block client switch."""
        super().__init__(coordinator)
        self._device = device
        self.entity_description = description
        # Normalize MAC to uppercase to match the Options Flow selection
        self._mac = mac_address.upper()
        self._entry_key = entry_key
        self._blocked = blocked
        self._last_error: str | None = None
        self._attr_unique_id = f"{device.unique_id}_block_{self._mac}"
        self._attr_device_info = device.device_info
        self._attr_translation_placeholders = {"mac_address": self._mac}

    @property
    def is_on(self) -> bool:
        """Return True if client has network access (not blocked)."""
        return not self._blocked

    @property
    def icon(self) -> str:
        """Return icon based on blocked state.

        The switch is labelled "Blocked <mac>" (UniFi style, ON = not blocked).
        Use the same network-style icons as UniFi: ethernet-off when the client
        is blocked, ethernet when it has network access.
        """
        if self._blocked:
            return "mdi:ethernet-off"
        return "mdi:ethernet"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose client presence and last error for troubleshooting."""
        return {
            "mac_address": self._mac,
            "client_present": self._client_present(),
            "last_error": self._last_error,
        }

    def _client_present(self) -> bool:
        """Return True if the client MAC is currently in the dynamic MAC table.

        Blocking requires the dynamic-table entry key, so a client that has
        gone offline (dropped from the table) cannot be blocked until it
        reconnects.
        """
        mac_entries = self.coordinator.data.get("mac_entries", [])
        return any(
            isinstance(entry, dict) and entry.get("macAddr", "").upper() == self._mac
            for entry in mac_entries
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Unblock client (restore network access)."""
        api = self._get_api()
        if not api:
            _LOGGER.error("API not available for unblocking client %s", self._mac)
            return

        # Compute the key synchronously (reads coordinator data) before any
        # state change — without it we must not flip the optimistic state.
        key = self._get_unblock_key()
        if not key:
            _LOGGER.error(
                "Cannot unblock client %s: no filter key available", self._mac
            )
            return

        # Optimistic update: reflect the action before the slow API round-trip
        # so the icon flips the instant the user toggles it. The debounced
        # refresh may return a snapshot from before the device commits the
        # change, so self._blocked carries the intent, not the poll result.
        self._last_error = None
        self._blocked = False
        self.async_write_ha_state()

        _LOGGER.info("Unblocking client %s", self._mac)
        try:
            success = await self.hass.async_add_executor_job(api.mac_filter_delete, key)
            if success:
                self.hass.async_create_task(self.coordinator.async_request_refresh())
            else:
                self._blocked = True
                self._last_error = "unblock_failed"
                self.async_write_ha_state()
                _LOGGER.error("Failed to unblock client %s", self._mac)
        except (OSError, ValueError, RuntimeError) as err:
            self._blocked = True
            self._last_error = "unblock_error"
            self.async_write_ha_state()
            _LOGGER.error("Error unblocking client %s: %s", self._mac, err)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Block client (deny network access)."""
        api = self._get_api()
        if not api:
            _LOGGER.error("API not available for blocking client %s", self._mac)
            return

        # Compute the key synchronously (reads coordinator data) before any
        # state change — without it we must not flip the optimistic state.
        key = self._get_block_key()
        if not key:
            msg = (
                f"Cannot block client {self._mac}: no FDB key available. "
                f"The client must appear in the MAC table at least once (online) "
                f"so its port/key can be learned; the learned key is then reused "
                f"even when the client is offline."
            )
            _LOGGER.warning(msg)
            self._last_error = "no_fdb_key"
            self.async_write_ha_state()
            await self._notify("Cannot block client", msg)
            return

        # Optimistic update: reflect the action before the slow API round-trip
        # so the icon flips the instant the user toggles it. The debounced
        # refresh may return a snapshot from before the device commits the
        # change, so self._blocked carries the intent, not the poll result.
        self._last_error = None
        self._blocked = True
        self.async_write_ha_state()

        _LOGGER.info("Blocking client %s with key=%s", self._mac, key)
        try:
            success = await self.hass.async_add_executor_job(
                api.mac_filter_batch_add, [key]
            )
            if success:
                self.hass.async_create_task(self.coordinator.async_request_refresh())
            else:
                self._blocked = False
                self._last_error = "block_failed"
                self.async_write_ha_state()
                _LOGGER.error("Failed to block client %s", self._mac)
        except (OSError, ValueError, RuntimeError) as err:
            self._blocked = False
            self._last_error = "block_error"
            self.async_write_ha_state()
            _LOGGER.error("Error blocking client %s: %s", self._mac, err)

    def _get_block_key(self) -> str:
        """Get key for blocking (format: 000B82105321_1_15).

        Prefer the current dynamic MAC table entry; if the client is offline
        (dropped from that table) fall back to the last-seen FDB key cached by
        the coordinator, so an offline client can still be blocked.
        """
        mac_entries = self.coordinator.data.get("mac_entries", [])
        for entry in mac_entries:
            if (
                isinstance(entry, dict)
                and entry.get("macAddr", "").upper() == self._mac
            ):
                # Log the full raw entry (key field is masked in API logs by
                # mask_sensitive_data, so log it explicitly here unmasked)
                _LOGGER.info(
                    "Block key for %s: raw_entry=%s, stored_entry_key=%s",
                    self._mac,
                    entry,
                    self._entry_key,
                )
                return entry.get("key", self._entry_key)
        # Client not in the current dynamic table — use last-seen cached key
        fdb_cache = self.coordinator.data.get("mac_fdb_cache", {}) or {}
        cached = fdb_cache.get(self._mac)
        if cached:
            _LOGGER.info(
                "Block key for %s: not in current mac_entries, using cached FDB key=%s",
                self._mac,
                cached,
            )
            return cached
        if self._entry_key:
            _LOGGER.info(
                "Block key for %s: not in mac_entries and no cache, using setup entry_key=%s",
                self._mac,
                self._entry_key,
            )
            return self._entry_key
        # No FDB key can be built: the client was never seen in the MAC table,
        # so its port/key was never learned. Blocking requires the FDB key
        # (format MACNOCOLON_VLAN_PORT); the vlan_mac format only works for
        # deletion. A client must appear online at least once to be blockable.
        _LOGGER.warning(
            "Block key for %s: no FDB key available (client never seen in MAC table)",
            self._mac,
        )
        return ""

    def _get_unblock_key(self) -> str:
        """Get key for unblocking.

        Prefer the real filter entry key from the MAC filter (block) list,
        which is the authoritative identifier, e.g. "1_00:0B:82:10:53:21".
        The stored key uses raw colons; it is equivalent to the URL-encoded
        form (the server decodes "%3A" → ":") used by the web UI. Fall back to
        reconstructing "vlan_macUrlEncoded" only if the entry isn't in the list.
        """
        filter_key_map = self.coordinator.data.get("filter_key_map", {}) or {}
        stored_key = filter_key_map.get(self._mac)
        if stored_key:
            return stored_key
        # Fallback: rebuild from vlan + raw (colon) MAC. The server accepts the
        # colon form directly — requests form-encodes ":" -> "%3A" on send and
        # the device decodes "%3A" -> ":". Do NOT pre-encode here, or the key
        # would be double-encoded ("1_00%253A0B...") and unmatchable, causing
        # "Delete: FAILED." even though the entry is present.
        vlan = 1
        mac_entries = self.coordinator.data.get("mac_entries", [])
        for entry in mac_entries:
            if (
                isinstance(entry, dict)
                and entry.get("macAddr", "").upper() == self._mac
            ):
                vlan = entry.get("vlan", 1)
                break
        return f"{vlan}_{self._mac}"

    def _get_api(self):
        """Get API instance."""
        config_entry = None
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.entry_id == self.coordinator.entry_id:
                config_entry = entry
                break
        api = None
        if (
            config_entry
            and hasattr(config_entry, "runtime_data")
            and config_entry.runtime_data
        ):
            api = config_entry.runtime_data.get("api")
        if not api:
            api = self.hass.data[DOMAIN][self.coordinator.entry_id].get("api")
        return api

    async def _notify(self, title: str, message: str) -> None:
        """Create a persistent notification so the user understands failures."""
        try:
            await self.hass.services.async_call(
                "persistent_notification",
                "create",
                {
                    "title": title,
                    "message": message,
                    "notification_id": f"gwn_block_{self._mac}",
                },
                blocking=False,
            )
        except (OSError, RuntimeError) as err:
            _LOGGER.debug("Failed to create notification for %s: %s", self._mac, err)
