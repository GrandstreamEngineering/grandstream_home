"""Handset entities share physical device identity, not logical extensions."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.components.switch import SwitchEntity
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfTime,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .phone import PhoneCoordinator, Setting

SELECT_LABELS = {
    "1413": {
        "0": "Never",
        "15": "15 seconds",
        "30": "30 seconds",
        "60": "1 minute",
        "120": "2 minutes",
        "300": "5 minutes",
        "600": "10 minutes",
        "1200": "20 minutes",
        "1800": "30 minutes",
    },
    "22234": {"0": "Off", "1": "On", "2": "Automatic"},
    "351": {"0": "Always on", "1": "Follow timeout", "2": "Dim"},
    "82311": {"0": "Off", "1": "On", "2": "On without fade-in"},
    "1439": {"0": "Headset only", "1": "Headset and speaker", "2": "Speaker only"},
}


class PhoneEntity(CoordinatorEntity[PhoneCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, coordinator: PhoneCoordinator, key: str, name: str):
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry.unique_id}_{key}"
        self._attr_name = name
        self._attr_device_info = coordinator.device_info


class PhoneMetric(PhoneEntity, SensorEntity):
    def __init__(
        self,
        coordinator,
        key,
        name,
        *,
        slot=None,
        device_class=None,
        unit=None,
        diagnostic=False,
    ):
        super().__init__(coordinator, f"{key}_{slot}" if slot else key, name)
        self.key, self.slot = key, slot
        self._attr_device_class = device_class
        self._attr_native_unit_of_measurement = unit
        if diagnostic:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        if key in {"uptime", "api_response_ms", "user_space_used", "wifi_rssi"}:
            self._attr_suggested_display_precision = 0
        if key in {
            "battery",
            "wifi_signal",
            "api_response_ms",
            "user_space_used",
            "wifi_rssi",
        }:
            self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def extra_state_attributes(self):
        if self.key == "uptime" and self.coordinator.legacy_status:
            return {
                "reported_precision": (self.coordinator.data or {}).get(
                    "uptime_precision"
                )
            }
        if self.key == "wifi_rssi":
            return (self.coordinator.data or {}).get("wifi_details", {})
        return None

    @property
    def native_value(self):
        data = self.coordinator.data or {}
        if self.slot:
            return data.get("accounts", {}).get(self.slot, {}).get(self.key)
        return data.get(self.key)


class PhoneBinary(PhoneEntity, BinarySensorEntity):
    def __init__(
        self, coordinator, key, name, *, slot=None, device_class=None, diagnostic=False
    ):
        super().__init__(coordinator, f"{key}_{slot}" if slot else key, name)
        self.key, self.slot = key, slot
        self._attr_device_class = device_class
        if diagnostic:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def is_on(self):
        data = self.coordinator.data or {}
        if self.key == "connected":
            return self.coordinator.last_update_success
        if self.slot:
            return data.get("accounts", {}).get(self.slot, {}).get(self.key)
        if self.key in {"ringing", "in_use"}:
            state = data.get("call_state")
            if state is None:
                return None
            return (
                state == "ringing"
                if self.key == "ringing"
                else state in {"connected", "on_hold", "dialing", "busy"}
            )
        return data.get(self.key)

    @property
    def available(self):
        return True if self.key == "connected" else super().available


class PhoneSetting(PhoneEntity):
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: PhoneCoordinator, setting: Setting):
        # Use semantic names rather than firmware P-values for stable IDs.
        key = setting.label.lower().replace(" ", "_")
        super().__init__(coordinator, key, setting.label)
        self.setting = setting

    @property
    def raw(self):
        return (self.coordinator.data or {}).get("settings", {}).get(self.setting.key)

    @property
    def available(self):
        return super().available and self.raw is not None

    async def set(self, value: str):
        await self.coordinator.write(self.setting.key, value)


class PhoneNumber(PhoneSetting, NumberEntity):
    _attr_mode = NumberMode.SLIDER

    def __init__(self, coordinator, setting):
        super().__init__(coordinator, setting)
        vals = [int(x) * setting.scale for x in setting.values]
        self._attr_native_min_value = vals[0]
        self._attr_native_max_value = vals[-1]
        self._attr_native_step = vals[1] - vals[0]
        if setting.key == "334":
            self._attr_native_unit_of_measurement = PERCENTAGE

    @property
    def native_value(self):
        return int(self.raw) * self.setting.scale if self.raw is not None else None

    async def async_set_native_value(self, value):
        # Reject out of range values even for direct Python/service calls.
        if not self.native_min_value <= value <= self.native_max_value:
            raise HomeAssistantError("Setting outside supported range")
        closest = min(
            self.setting.values, key=lambda v: abs(int(v) * self.setting.scale - value)
        )
        await self.set(closest)


class PhoneSelect(PhoneSetting, SelectEntity):
    def __init__(self, coordinator, setting):
        super().__init__(coordinator, setting)
        self.labels = SELECT_LABELS[setting.key]
        self._attr_options = list(self.labels.values())

    @property
    def current_option(self):
        return self.labels.get(self.raw)

    async def async_select_option(self, option):
        value = next(
            (key for key, label in self.labels.items() if label == option), None
        )
        if value is None:
            raise HomeAssistantError("Unsupported setting")
        await self.set(value)


class PhoneSwitch(PhoneSetting, SwitchEntity):
    @property
    def is_on(self):
        return (
            None
            if self.raw is None
            else self.raw == ("0" if self.setting.kind == "inverted_switch" else "1")
        )

    async def async_turn_on(self, **kwargs):
        await self.set("0" if self.setting.kind == "inverted_switch" else "1")

    async def async_turn_off(self, **kwargs):
        await self.set("1" if self.setting.kind == "inverted_switch" else "0")


def local_slots(coordinator):
    return [
        a["id"]
        for a in coordinator.accounts
        if a["id"] not in coordinator.managed_slots
    ]


def phone_sensors(coordinator):
    result = [
        PhoneMetric(
            coordinator,
            "api_response_ms",
            "API response time",
            device_class=SensorDeviceClass.DURATION,
            unit=UnitOfTime.MILLISECONDS,
            diagnostic=True,
        )
    ]
    if coordinator.gxv or coordinator.legacy_status:
        result.append(
            PhoneMetric(
                coordinator,
                "uptime",
                "Uptime",
                device_class=SensorDeviceClass.DURATION,
                unit=UnitOfTime.SECONDS,
                diagnostic=True,
            )
        )
    if coordinator.legacy_status:
        result.extend(
            [
                PhoneMetric(
                    coordinator,
                    "user_space_used",
                    "User storage used",
                    unit=PERCENTAGE,
                    diagnostic=True,
                ),
                PhoneMetric(
                    coordinator, "database_status", "Database status", diagnostic=True
                ),
            ]
        )
    if coordinator.gxv:
        for key, name in (
            ("android_version", "Android version"),
            ("cpe_version", "CPE version"),
            ("boot_version", "Boot version"),
            ("kernel_version", "Kernel version"),
            ("recovery_version", "Recovery version"),
            ("security_version", "Security version"),
            ("network_connection", "Network connection"),
        ):
            if (coordinator.data or {}).get(key) is not None:
                result.append(PhoneMetric(coordinator, key, name, diagnostic=True))
        if (coordinator.data or {}).get("wifi_rssi") is not None:
            result.append(
                PhoneMetric(
                    coordinator,
                    "wifi_rssi",
                    "Wi-Fi signal",
                    device_class=SensorDeviceClass.SIGNAL_STRENGTH,
                    unit=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
                    diagnostic=True,
                )
            )
    if (
        coordinator.wp820
        and (coordinator.data or {}).get("user_space_used") is not None
    ):
        result.append(
            PhoneMetric(
                coordinator,
                "user_space_used",
                "User storage used",
                unit=PERCENTAGE,
                diagnostic=True,
            )
        )
    if coordinator.has_wifi:
        result.append(
            PhoneMetric(coordinator, "wifi_signal", "Wi-Fi signal", diagnostic=True)
        )
    if (
        coordinator.has_battery
        and coordinator.api.login_info
        and coordinator.api.login_info.role == "admin"
    ):
        result.append(
            PhoneMetric(
                coordinator,
                "battery",
                "Battery",
                device_class=SensorDeviceClass.BATTERY,
                unit=PERCENTAGE,
                diagnostic=True,
            )
        )
    if local_slots(coordinator) or not coordinator.accounts:
        result.append(PhoneMetric(coordinator, "call_state", "Call state"))
    for slot in local_slots(coordinator) if coordinator.has_voicemail else []:
        result.append(
            PhoneMetric(
                coordinator, "voicemail", f"Account {slot} unread voicemail", slot=slot
            )
        )
    return result


def phone_binary_sensors(coordinator):
    result = [
        PhoneBinary(
            coordinator,
            "connected",
            "Handset API",
            device_class=BinarySensorDeviceClass.CONNECTIVITY,
            diagnostic=True,
        )
    ]
    if local_slots(coordinator) or not coordinator.accounts:
        result.extend(
            [
                PhoneBinary(coordinator, "ringing", "Ringing"),
                PhoneBinary(coordinator, "in_use", "In use"),
            ]
        )
    for slot in local_slots(coordinator):
        result.append(
            PhoneBinary(
                coordinator,
                "registered",
                f"Account {slot} SIP registered",
                slot=slot,
                device_class=BinarySensorDeviceClass.CONNECTIVITY,
                diagnostic=True,
            )
        )
    if (
        coordinator.has_battery
        and coordinator.api.login_info
        and coordinator.api.login_info.role == "admin"
    ):
        result.append(
            PhoneBinary(
                coordinator,
                "on_charger",
                "On charger",
                device_class=BinarySensorDeviceClass.PLUG,
                diagnostic=True,
            )
        )
    return result


def phone_controls(coordinator, kind):
    if not coordinator.control:
        return []
    cls = {"number": PhoneNumber, "select": PhoneSelect, "switch": PhoneSwitch}[kind]
    return [
        cls(coordinator, setting)
        for key, setting in coordinator.settings.items()
        if (
            setting.kind == kind
            or kind == "switch"
            and setting.kind == "inverted_switch"
        )
        and key in coordinator.data.get("settings", {})
    ]
