"""Update platform for Grandstream GWN Switch integration."""

from __future__ import annotations

import functools
import logging
from typing import Any

from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DEVICE_TYPE_GWN_SWITCH, DOMAIN
from .coordinator import GWNSwitchCoordinator
from .device import GrandstreamDevice

_LOGGER = logging.getLogger(__name__)


class GwnSwitchFirmwareUpdateEntity(CoordinatorEntity[GWNSwitchCoordinator], UpdateEntity):
    """GWN Switch firmware update entity.

    Mirrors the UniFi update entity: supports install and live progress,
    derives ``installed_version``/``latest_version`` from coordinator data,
    and raises ``HomeAssistantError`` on failure for proper UI feedback.
    """

    _attr_has_entity_name = True
    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_supported_features = UpdateEntityFeature.INSTALL | UpdateEntityFeature.PROGRESS
    _attr_translation_key = "firmware_update"

    def __init__(
        self,
        coordinator: GWNSwitchCoordinator,
        device: GrandstreamDevice,
    ) -> None:
        """Initialize the firmware update entity."""
        super().__init__(coordinator)
        self._device = device
        self._progress = 0
        self._attr_unique_id = f"{device.unique_id}_firmware_update"
        self._attr_device_info = device.device_info

    def _get_api(self):
        """Get API instance."""
        config_entry = None
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.entry_id == self.coordinator.entry_id:
                config_entry = entry
                break
        api = None
        if config_entry and hasattr(config_entry, "runtime_data") and config_entry.runtime_data:
            api = config_entry.runtime_data.get("api")
        if not api:
            api = self.hass.data[DOMAIN][self.coordinator.entry_id].get("api")
        return api

    @property
    def installed_version(self) -> str | None:
        """Return the installed firmware version."""
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("firmware_version")

    @property
    def latest_version(self) -> str | None:
        """Return the latest available firmware version.

        Falls back to the installed version when no update is known, so the
        entity reads as up to date until the throttled firmware check reports
        a newer version (mirrors UniFi's ``upgrade_to_firmware or version``).
        """
        if not self.coordinator.data:
            return None
        latest = self.coordinator.data.get("latest_firmware_version")
        if latest:
            return latest
        return self.installed_version

    def version_is_newer(self, latest_version: str, installed_version: str) -> bool:
        """Treat any version divergence as installable.

        Home Assistant's default only flags an update when the available
        version is newer than the installed one, which hides the install
        button when the local firmware is newer than what the server offers.
        Grandstream switches can be (re)flashed or downgraded regardless, so we
        expose the install action whenever the two versions differ.
        """
        if latest_version is None or installed_version is None:
            return False
        return latest_version != installed_version

    @property
    def in_progress(self) -> bool:
        """Return True while a firmware upgrade is ongoing.

        Driven by the coordinator's ``firmware_upgrading`` flag (read live, not
        from ``coordinator.data``) so the state shows "installing" immediately
        on click and stays that way across the device reboot that follows an
        upgrade, rather than flipping back to "update available" when the SSE
        stream ends.
        """
        return bool(self.coordinator._firmware_upgrading)

    @property
    def update_progress(self) -> int | None:
        """Return the live upgrade progress percentage, if known."""
        if not self.in_progress:
            return None
        return self._progress

    def _report_progress(self, progress: int) -> None:
        """Push upgrade progress from the executor thread to HA state."""
        self._progress = progress
        self.hass.loop.call_soon_threadsafe(self.async_write_ha_state)

    async def async_install(self, version: str | None, backup: bool, **kwargs: Any) -> None:
        """Install firmware update."""
        api = self._get_api()
        if not api:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="firmware_install_no_api",
            )

        # Mark upgrading now and keep it set until the coordinator confirms the
        # installed version matches the available version (post-reboot).
        self.coordinator._firmware_upgrading = True
        self._progress = 0
        self.async_write_ha_state()
        try:
            success = await self.hass.async_add_executor_job(
                functools.partial(
                    api.firmware_install, progress_callback=self._report_progress
                )
            )
        except (OSError, ValueError, RuntimeError) as err:
            self.coordinator._firmware_upgrading = False
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="firmware_install_failed",
            ) from err

        if not success:
            self.coordinator._firmware_upgrading = False
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="firmware_install_failed",
            )

        _LOGGER.info("Firmware install initiated for GWN Switch: %s", self._device.name)
        # Refresh so the new installed version is picked up once the device is
        # back online; the coordinator clears ``firmware_upgrading`` when the
        # installed version matches the available version.
        await self.coordinator.async_request_refresh()
        self.async_write_ha_state()


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up GWN Switch update entities."""
    device_type = config_entry.data.get("device_type")
    if device_type != DEVICE_TYPE_GWN_SWITCH:
        return

    coordinator: GWNSwitchCoordinator = hass.data[DOMAIN][config_entry.entry_id]["coordinator"]
    device: GrandstreamDevice = hass.data[DOMAIN][config_entry.entry_id]["device"]

    entities = [GwnSwitchFirmwareUpdateEntity(coordinator, device)]
    async_add_entities(entities)
