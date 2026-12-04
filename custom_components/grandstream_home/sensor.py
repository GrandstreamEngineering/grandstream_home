"""Sensor platform for Grandstream integration."""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Any

from grandstream_home_api import GWNSwitchAPI
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    UnitOfDataRate,
    UnitOfInformation,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import StateType
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import GrandstreamConfigEntry
from .const import (
    CONF_PRODUCT_MODEL,
    DEVICE_TYPE_GDS,
    DEVICE_TYPE_GNS_NAS,
    DEVICE_TYPE_GWN_SWITCH,
    DOMAIN,
)
from .coordinator import GrandstreamCoordinator, GWNSwitchCoordinator
from .device import GrandstreamDevice

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class GrandstreamSensorEntityDescription(SensorEntityDescription):
    """Describes Grandstream sensor entity."""

    key_path: str | None = None  # For nested data paths like "disks[0].temperature_c"


# Device status sensors
DEVICE_SENSORS: tuple[GrandstreamSensorEntityDescription, ...] = (
    GrandstreamSensorEntityDescription(
        key="phone_status",
        key_path="phone_status",
        translation_key="device_status",
        icon="mdi:account-badge",
    ),
)

# SIP account sensors (multiple accounts supported)
SIP_ACCOUNT_SENSORS: tuple[GrandstreamSensorEntityDescription, ...] = (
    GrandstreamSensorEntityDescription(
        key="sip_registration_status",
        key_path="sip_accounts[{index}].status",
        translation_key="sip_registration_status",
        icon="mdi:phone-check",
    ),
)

# System monitoring sensors
SYSTEM_SENSORS: tuple[GrandstreamSensorEntityDescription, ...] = (
    GrandstreamSensorEntityDescription(
        key="cpu_usage_percent",
        key_path="cpu_usage_percent",
        translation_key="cpu_usage",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:chip",
    ),
    GrandstreamSensorEntityDescription(
        key="memory_used_gb",
        key_path="memory_used_gb",
        translation_key="memory_used_gb",
        native_unit_of_measurement=UnitOfInformation.GIGABYTES,
        device_class=SensorDeviceClass.DATA_SIZE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:memory",
    ),
    GrandstreamSensorEntityDescription(
        key="memory_usage_percent",
        key_path="memory_usage_percent",
        translation_key="memory_usage_percent",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:memory",
    ),
    GrandstreamSensorEntityDescription(
        key="system_temperature_c",
        key_path="system_temperature_c",
        translation_key="system_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    GrandstreamSensorEntityDescription(
        key="cpu_temperature_c",
        key_path="cpu_temperature_c",
        translation_key="cpu_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    GrandstreamSensorEntityDescription(
        key="running_time",
        key_path="running_time",
        translation_key="system_uptime",
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_unit_of_measurement=UnitOfTime.DAYS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:clock",
    ),
    GrandstreamSensorEntityDescription(
        key="network_sent_speed",
        key_path="network_sent_bytes_per_sec",
        translation_key="network_upload_speed",
        native_unit_of_measurement=UnitOfDataRate.BYTES_PER_SECOND,
        suggested_unit_of_measurement=UnitOfDataRate.KILOBYTES_PER_SECOND,
        suggested_display_precision=2,
        device_class=SensorDeviceClass.DATA_RATE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:upload",
    ),
    GrandstreamSensorEntityDescription(
        key="network_received_speed",
        key_path="network_received_bytes_per_sec",
        translation_key="network_download_speed",
        native_unit_of_measurement=UnitOfDataRate.BYTES_PER_SECOND,
        suggested_unit_of_measurement=UnitOfDataRate.KILOBYTES_PER_SECOND,
        suggested_display_precision=2,
        device_class=SensorDeviceClass.DATA_RATE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:download",
    ),
    GrandstreamSensorEntityDescription(
        key="fan_mode",
        key_path="fan_mode",
        translation_key="fan_mode",
        icon="mdi:fan",
    ),
)

# Fan sensors
FAN_SENSORS: tuple[GrandstreamSensorEntityDescription, ...] = (
    GrandstreamSensorEntityDescription(
        key="fan_status",
        key_path="fans[{index}]",
        translation_key="fan_status",
        icon="mdi:fan",
    ),
)

# Disk sensors
DISK_SENSORS: tuple[GrandstreamSensorEntityDescription, ...] = (
    GrandstreamSensorEntityDescription(
        key="disk_temperature",
        key_path="disks[{index}].temperature_c",
        translation_key="disk_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:thermometer",
    ),
    GrandstreamSensorEntityDescription(
        key="disk_status",
        key_path="disks[{index}].status",
        translation_key="disk_status",
        icon="mdi:harddisk",
    ),
    GrandstreamSensorEntityDescription(
        key="disk_size",
        key_path="disks[{index}].size_gb",
        translation_key="disk_size",
        native_unit_of_measurement=UnitOfInformation.GIGABYTES,
        device_class=SensorDeviceClass.DATA_SIZE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:harddisk",
    ),
)

# Pool sensors
POOL_SENSORS: tuple[GrandstreamSensorEntityDescription, ...] = (
    GrandstreamSensorEntityDescription(
        key="pool_size",
        key_path="pools[{index}].size_gb",
        translation_key="pool_size",
        native_unit_of_measurement=UnitOfInformation.GIGABYTES,
        device_class=SensorDeviceClass.DATA_SIZE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:database",
    ),
    GrandstreamSensorEntityDescription(
        key="pool_usage",
        key_path="pools[{index}].usage_percent",
        translation_key="pool_usage",
        native_unit_of_measurement=PERCENTAGE,
        icon="mdi:database",
    ),
    GrandstreamSensorEntityDescription(
        key="pool_status",
        key_path="pools[{index}].status",
        translation_key="pool_status",
        icon="mdi:database",
    ),
)


# GWN Switch sensors
GWN_SWITCH_SENSORS: tuple[GrandstreamSensorEntityDescription, ...] = (
    GrandstreamSensorEntityDescription(
        key="gwn_cpu_usage_percent",
        key_path="cpu_usage_percent",
        translation_key="cpu_usage",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:chip",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    GrandstreamSensorEntityDescription(
        key="gwn_memory_usage_percent",
        key_path="memory_usage_percent",
        translation_key="memory_usage_percent",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:memory",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    GrandstreamSensorEntityDescription(
        key="gwn_cpu_temperature_c",
        key_path="cpu_temperature_c",
        translation_key="cpu_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    GrandstreamSensorEntityDescription(
        key="gwn_system_temperature_c",
        key_path="system_temperature_c",
        translation_key="system_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    GrandstreamSensorEntityDescription(
        key="gwn_uptime_seconds",
        key_path="uptime_seconds",
        translation_key="system_uptime",
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_unit_of_measurement=UnitOfTime.DAYS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:clock",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    GrandstreamSensorEntityDescription(
        key="gwn_connect_status",
        key_path="connect_status",
        translation_key="device_status",
        icon="mdi:switch",
    ),
    GrandstreamSensorEntityDescription(
        key="gwn_total_power_w",
        key_path="total_power_w",
        translation_key="total_power",
        native_unit_of_measurement="W",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        icon="mdi:flash",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    GrandstreamSensorEntityDescription(
        key="gwn_remaining_power_w",
        key_path="remaining_power_w",
        translation_key="remaining_power",
        native_unit_of_measurement="W",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        icon="mdi:flash-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)

# GWN Switch per-port sensors (all from merged port_portInformation data)
GWN_PORT_SENSORS: tuple[GrandstreamSensorEntityDescription, ...] = (
    GrandstreamSensorEntityDescription(
        key="gwn_port_receive_rate",
        key_path="inRate",
        translation_key="port_receive_rate",
        native_unit_of_measurement=UnitOfDataRate.BITS_PER_SECOND,
        suggested_unit_of_measurement=UnitOfDataRate.MEGABITS_PER_SECOND,
        suggested_display_precision=2,
        device_class=SensorDeviceClass.DATA_RATE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:download",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    GrandstreamSensorEntityDescription(
        key="gwn_port_transmit_rate",
        key_path="outRate",
        translation_key="port_transmit_rate",
        native_unit_of_measurement=UnitOfDataRate.BITS_PER_SECOND,
        suggested_unit_of_measurement=UnitOfDataRate.MEGABITS_PER_SECOND,
        suggested_display_precision=2,
        device_class=SensorDeviceClass.DATA_RATE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:upload",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    GrandstreamSensorEntityDescription(
        key="gwn_port_speed",
        key_path="operSpeed",
        translation_key="port_link_speed",
        icon="mdi:ethernet",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)


class GrandstreamSensor(CoordinatorEntity[GrandstreamCoordinator], SensorEntity):
    """Base class for Grandstream sensors."""

    entity_description: GrandstreamSensorEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: GrandstreamCoordinator,
        device: GrandstreamDevice,
        description: GrandstreamSensorEntityDescription,
        index: int | None = None,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._device = device
        self.entity_description = description
        self._index = index

        # Set unique ID
        unique_id = f"{device.unique_id}_{description.key}"
        if index is not None:
            unique_id = f"{unique_id}_{index}"
        self._attr_unique_id = unique_id

        # Set device info
        self._attr_device_info = device.device_info

        # Set name based on device name and translation key
        # Note: We're using _attr_has_entity_name = True, so only the translation key will be used

        # Set translation placeholders for indexed entities
        if index is not None:
            self._attr_translation_placeholders = {"index": str(index + 1)}

    @staticmethod
    def _get_by_path(data: dict[str, Any], path: str, index: int | None = None):
        """Resolve nested value by path like 'disks[0].temperature_c' or 'fans[0]'."""
        if index is not None and "{index}" in path:
            path = path.replace("{index}", str(index))

        cur = data
        parts = path.split(".")
        for part in parts:
            # Handle list index like key[0]
            while "[" in part and "]" in part:
                base = part[: part.index("[")]
                idx_str = part[part.index("[") + 1 : part.index("]")]
                if base:
                    if isinstance(cur, dict):
                        temp = cur.get(base)
                        if temp is None:
                            return None
                        cur = temp
                    else:
                        return None
                try:
                    idx = int(idx_str)
                except ValueError:
                    return None
                if isinstance(cur, list) and 0 <= idx < len(cur):
                    cur = cur[idx]
                else:
                    return None
                # fully processed this bracketed segment
                if part.endswith("]"):
                    part = ""
                else:
                    part = part[part.index("]") + 1 :]
            if part:
                if isinstance(cur, dict):
                    temp = cur.get(part)
                    if temp is None:
                        return None
                    cur = temp
                else:
                    return None
        return cur


class GrandstreamSystemSensor(GrandstreamSensor):
    """Representation of a Grandstream system sensor."""

    @property
    def native_value(self) -> StateType:
        """Return the state of the sensor."""
        if not self.entity_description.key_path:
            return None

        return self._get_by_path(
            self.coordinator.data, self.entity_description.key_path
        )


class GrandstreamDeviceSensor(GrandstreamSensor):
    """Representation of a Grandstream device sensor."""

    def _get_api_instance(self):
        """Get API instance from hass.data."""

        if DOMAIN in self.hass.data and hasattr(self._device, "config_entry_id"):
            entry_data = self.hass.data[DOMAIN].get(self._device.config_entry_id)
            if entry_data and "api" in entry_data:
                return entry_data["api"]
        return None

    @property
    def native_value(self) -> StateType:
        """Return the state of the sensor."""
        # For phone_status sensor, check connection state first
        if self.entity_description.key == "phone_status":
            api = self._get_api_instance()
            if api:
                # Return connection status key if there's any issue
                # Translation keys: ha_control_disabled, offline, account_locked, auth_failed
                if (
                    hasattr(api, "is_ha_control_enabled")
                    and not api.is_ha_control_enabled
                ):
                    return "ha_control_disabled"
                if hasattr(api, "is_online") and not api.is_online:
                    return "offline"
                if hasattr(api, "is_account_locked") and api.is_account_locked:
                    return "account_locked"
                if hasattr(api, "is_authenticated") and not api.is_authenticated:
                    return "auth_failed"

        if self.entity_description.key_path and self._index is not None:
            value = self._get_by_path(
                self.coordinator.data, self.entity_description.key_path, self._index
            )
        elif self.entity_description.key_path:
            value = self._get_by_path(
                self.coordinator.data, self.entity_description.key_path
            )
        else:
            return None

        return value


class GrandstreamSipAccountSensor(GrandstreamSensor):
    """Representation of a Grandstream SIP account sensor."""

    def __init__(
        self,
        coordinator: GrandstreamCoordinator,
        device: GrandstreamDevice,
        description: GrandstreamSensorEntityDescription,
        account_id: str,
    ) -> None:
        """Initialize the SIP account sensor."""
        # Call parent init with index=None (will be determined dynamically)
        super().__init__(coordinator, device, description, index=None)

        # Store account_id for dynamic lookup
        self._account_id = account_id

        # Override unique ID to use account_id instead of index
        self._attr_unique_id = f"{device.unique_id}_{description.key}_{account_id}"

        # Set translation placeholders for account ID
        self._attr_translation_placeholders = {"account_id": account_id}

    def _find_account_index(self) -> int | None:
        """Find the current index of this account in the accounts list."""
        sip_accounts = self.coordinator.data.get("sip_accounts", [])
        for idx, account in enumerate(sip_accounts):
            if isinstance(account, dict) and account.get("id") == self._account_id:
                return idx
        return None

    @property
    def available(self) -> bool:
        """Return True if entity is available."""
        # Check if coordinator is available
        if not self.coordinator.last_update_success:
            return False

        # Check if this account still exists by ID
        return self._find_account_index() is not None

    @property
    def native_value(self) -> StateType:
        """Return the state of the sensor."""
        if not self.entity_description.key_path:
            return None

        # Find current index of this account
        current_index = self._find_account_index()
        if current_index is None:
            return None

        return self._get_by_path(
            self.coordinator.data, self.entity_description.key_path, current_index
        )


class GWNSwitchSensor(CoordinatorEntity[GWNSwitchCoordinator], SensorEntity):
    """GWN Switch sensor entity (device-level)."""

    entity_description: GrandstreamSensorEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: GWNSwitchCoordinator,
        device: GrandstreamDevice,
        description: GrandstreamSensorEntityDescription,
    ) -> None:
        """Initialize the GWN Switch sensor."""
        super().__init__(coordinator)
        self._device = device
        self.entity_description = description
        self._attr_unique_id = f"{device.unique_id}_{description.key}"
        self._attr_device_info = device.device_info

    @property
    def native_value(self) -> StateType:
        """Return the state of the sensor."""
        if not self.entity_description.key_path or not self.coordinator.data:
            return None
        return GrandstreamSensor._get_by_path(
            self.coordinator.data, self.entity_description.key_path
        )


class GWNSwitchPortSensor(CoordinatorEntity[GWNSwitchCoordinator], SensorEntity):
    """GWN Switch per-port sensor (from merged port_portInformation data)."""

    entity_description: GrandstreamSensorEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: GWNSwitchCoordinator,
        device: GrandstreamDevice,
        description: GrandstreamSensorEntityDescription,
        port_val: str,
        port_name: str,
    ) -> None:
        """Initialize the GWN Switch port sensor."""
        super().__init__(coordinator)
        self._device = device
        self.entity_description = description
        self._port_val = port_val
        self._port_name = port_name
        self._attr_unique_id = f"{device.unique_id}_port_{port_val}_{description.key}"
        self._attr_device_info = device.device_info
        self._attr_translation_placeholders = {"port_name": port_name}

    def _find_port_info(self) -> dict[str, Any] | None:
        """Find port info entry for this port."""
        ports = self.coordinator.data.get("ports", [])
        for port in ports:
            if isinstance(port, dict) and str(port.get("val", "")) == self._port_val:
                return port
        return None

    @property
    def available(self) -> bool:
        """Return True if entity is available."""
        if not self.coordinator.last_update_success:
            return False
        port_info = self._find_port_info()
        if port_info is None:
            return False
        # A disabled (admin-down) port is not usable. Some switches keep the
        # last negotiated speed/rate after admin-down, so check adminStatus.
        if not GWNSwitchAPI.parse_admin_status(port_info.get("adminStatus", True)):
            return False
        # All per-port diagnostics (link speed, rx/tx rate) share one rule:
        # without a link (operSpeed absent) there is no speed or traffic, even
        # though the device still reports the stale inRate/outRate. So an
        # unplugged port must show unavailable, matching the link speed sensor.
        return port_info.get("operSpeed") is not None

    @property
    def native_value(self) -> StateType:
        """Return the state of the sensor."""
        port_info = self._find_port_info()
        if not port_info or not self.entity_description.key_path:
            return None
        # A disabled port has no usable link/speed/rate.
        if not GWNSwitchAPI.parse_admin_status(port_info.get("adminStatus", True)):
            return None
        # No link means no speed/traffic; avoid showing a stale value.
        if port_info.get("operSpeed") is None:
            return None
        value = port_info.get(self.entity_description.key_path)
        # operSpeed is a string like "1000" — convert to int
        if self.entity_description.key == "gwn_port_speed" and value is not None:
            try:
                return int(str(value))
            except ValueError, TypeError:
                return None
        return value


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: GrandstreamConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up sensors from a config entry."""
    coordinator = hass.data[DOMAIN][config_entry.entry_id]["coordinator"]
    device = hass.data[DOMAIN][config_entry.entry_id]["device"]
    device_type = config_entry.data.get("device_type", DEVICE_TYPE_GDS)

    entities: list[SensorEntity] = []

    if device_type == DEVICE_TYPE_GWN_SWITCH:
        has_poe = GWNSwitchAPI.model_supports_poe(
            config_entry.data.get(CONF_PRODUCT_MODEL)
        )
        created_port_ids: set[str] = set()
        _setup_gwn_switch_sensors(
            coordinator, device, entities, has_poe, created_port_ids
        )

        # Dynamically add port sensors for ports that appear after setup (e.g. a
        # port disconnected at startup that is plugged in later, or any port not
        # present in the first poll). The sensor's available/native_value handle
        # the down/up transition, so newly created entities show correctly.
        @callback
        def _async_add_gwn_port_sensors() -> None:
            """Add sensor entities for ports newly seen in coordinator data."""
            ports = coordinator.data.get("ports", []) if coordinator.data else []
            new_entities: list[GWNSwitchPortSensor] = []
            for port in ports:
                if not isinstance(port, dict):
                    continue
                port_val = str(port.get("val", ""))
                port_name = port.get("name", port_val)
                for description in GWN_PORT_SENSORS:
                    uid = f"{device.unique_id}_port_{port_val}_{description.key}"
                    if uid not in created_port_ids:
                        created_port_ids.add(uid)
                        new_entities.append(
                            GWNSwitchPortSensor(
                                coordinator, device, description, port_val, port_name
                            )
                        )
            if new_entities:
                async_add_entities(new_entities)

        config_entry.async_on_unload(
            coordinator.async_add_listener(_async_add_gwn_port_sensors)
        )
    elif getattr(device, "device_type", None) == DEVICE_TYPE_GNS_NAS:
        # Add system sensors
        entities.extend(
            GrandstreamSystemSensor(coordinator, device, description)
            for description in SYSTEM_SENSORS
        )

        # Add fan sensors (multiple)
        fan_count = max(len(coordinator.data.get("fans", [])), 1)
        entities.extend(
            GrandstreamDeviceSensor(coordinator, device, description, idx)
            for idx in range(fan_count)
            for description in FAN_SENSORS
        )

        # Add disk sensors (multiple)
        disk_count = max(len(coordinator.data.get("disks", [])), 1)
        entities.extend(
            GrandstreamDeviceSensor(coordinator, device, description, idx)
            for idx in range(disk_count)
            for description in DISK_SENSORS
        )

        # Add pool sensors (multiple)
        pool_count = max(len(coordinator.data.get("pools", [])), 1)
        entities.extend(
            GrandstreamDeviceSensor(coordinator, device, description, idx)
            for idx in range(pool_count)
            for description in POOL_SENSORS
        )
    else:
        # GDS device sensors
        # Track created SIP account sensors by account ID
        created_sip_sensors: set[str] = set()

        # Add phone device sensors
        entities.extend(
            GrandstreamDeviceSensor(coordinator, device, description)
            for description in DEVICE_SENSORS
        )

        # Add SIP account sensors (only if accounts exist)
        sip_accounts = coordinator.data.get("sip_accounts", [])
        for account in sip_accounts:
            if isinstance(account, dict):
                account_id = account.get("id", "")
                if account_id:
                    entities.extend(
                        GrandstreamSipAccountSensor(
                            coordinator, device, description, account_id
                        )
                        for description in SIP_ACCOUNT_SENSORS
                    )
                    created_sip_sensors.add(account_id)

        # Add listener to dynamically add new SIP account sensors
        @callback
        def _async_add_sip_sensors() -> None:
            """Add new SIP account sensors when accounts are added."""
            sip_accounts = coordinator.data.get("sip_accounts", [])
            new_entities: list[GrandstreamSipAccountSensor] = []

            for account in sip_accounts:
                if isinstance(account, dict):
                    account_id = account.get("id", "")
                    if account_id and account_id not in created_sip_sensors:
                        new_entities.extend(
                            GrandstreamSipAccountSensor(
                                coordinator, device, description, account_id
                            )
                            for description in SIP_ACCOUNT_SENSORS
                        )
                        created_sip_sensors.add(account_id)

            if new_entities:
                async_add_entities(new_entities)

        # Register listener
        config_entry.async_on_unload(
            coordinator.async_add_listener(_async_add_sip_sensors)
        )

    async_add_entities(entities)


def _setup_gwn_switch_sensors(
    coordinator: GWNSwitchCoordinator,
    device: GrandstreamDevice,
    entities: list[SensorEntity],
    has_poe: bool = True,
    created_port_ids: set[str] | None = None,
) -> None:
    """Set up GWN Switch sensor entities.

    Args:
        has_poe: Whether the device supports PoE. When False, the total /
            remaining PoE power sensors are skipped (non-PoE models such as
            GWN7801 / GWN7803 have no PoE power budget).
        created_port_ids: Optional set collecting the unique ids of the port
            sensors created here, so a later listener can skip already-created
            ports when adding sensors dynamically.
    """
    # Device-level sensors (skip PoE power sensors on non-PoE models)
    entities.extend(
        GWNSwitchSensor(coordinator, device, description)
        for description in GWN_SWITCH_SENSORS
        if has_poe
        or description.key not in ("gwn_total_power_w", "gwn_remaining_power_w")
    )

    # Per-port sensors from merged port data (port_portInformation + inRate/outRate).
    # Create one entity per physical port regardless of link state: the sensor's
    # available/native_value already report unavailable/None for down ports, so a
    # port that is disconnected at startup flips to available on link-up without
    # needing dynamic entity creation.
    ports = coordinator.data.get("ports", [])
    for port in ports:
        if not isinstance(port, dict):
            continue
        port_val = str(port.get("val", ""))
        port_name = port.get("name", port_val)
        for description in GWN_PORT_SENSORS:
            entities.append(
                GWNSwitchPortSensor(
                    coordinator, device, description, port_val, port_name
                )
            )
            if created_port_ids is not None:
                created_port_ids.add(
                    f"{device.unique_id}_port_{port_val}_{description.key}"
                )
