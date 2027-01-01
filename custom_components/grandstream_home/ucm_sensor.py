"""UCM entities, separate from the GDS/GNS device metrics."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTime
from homeassistant.core import callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .ucm import UCMCoordinator
from .ucm_binary_sensor import extension_flag
from .ucm_events import (
    EXTENSION_STATES,
    NETWORK_FIELDS,
    PBX_COUNT_FIELDS,
    PBX_FLAG_FIELDS,
)
from .ucm_snmp import OIDS


def count(data: Any) -> int | None:
    return len(data) if isinstance(data, (dict, list)) else None


def integer(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def resource_percentage(value: Any, *, allow_bare: bool = False) -> float | None:
    """Parse explicit percentages, or bare numbers on validated firmware."""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if raw.endswith("%"):
        raw = raw[:-1].strip()
    elif not allow_bare:
        return None
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", raw):
        return None
    parsed = float(raw)
    return parsed if 0 <= parsed <= 100 else None


def bare_resource_percentages(info: dict) -> bool:
    """Scope the bare percentage format to the hardware tested so far."""
    return (
        str(info.get("product-model", "")).split(" ")[0].upper() == "UCM6301"
        and info.get("prog-version") == "1.0.35.20"
    )


def uptime(value: Any) -> int | None:
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"(?:(\d+)\s+)?(\d+):(\d{2}):(\d{2})", value.strip())
    if match is None:
        return None
    days, hours, minutes, seconds = match.groups()
    hours, minutes, seconds = int(hours), int(minutes), int(seconds)
    if (
        (days is not None and hours >= 24)
        or not 0 <= minutes < 60
        or not 0 <= seconds < 60
    ):
        return None
    return (int(days or 0) * 24 + hours) * 3600 + minutes * 60 + seconds


def registered_count(accounts: dict[str, dict]) -> int | None:
    states = [row.get("status") for row in accounts.values()]
    if any(
        not isinstance(state, str) or state not in EXTENSION_STATES for state in states
    ):
        return None
    return sum(state != "Unavailable" for state in states)


def trunk_status(data: dict, idx: str, inventory_key: str = "trunks") -> str | None:
    inventory = data.get(inventory_key)
    if inventory is None:
        return None
    row = next((row for row in inventory if str(row.get("trunk_index")) == idx), None)
    if row is None:
        return None
    if row.get("out_of_service") in ("yes", "1", 1, True):
        return "Disabled"
    event = data.get("trunk_events", {}).get(idx)
    if event:
        return event
    name = row.get("trunk_name")
    if name and sum(item.get("trunk_name") == name for item in inventory) == 1:
        snmp = (data.get("snmp_trunks") or {}).get(name)
        if snmp:
            return snmp[:255]
    value = row.get("status")
    return value if isinstance(value, str) else None


class UCMSensor(CoordinatorEntity[UCMCoordinator], SensorEntity):
    """Base sensor with a stable PBX-based entity identity."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: UCMCoordinator,
        key: str,
        name: str,
        getter: Callable[[dict[str, Any]], Any],
        *,
        diagnostic: bool = False,
        duration: bool = False,
        percentage: bool = False,
        measurement: bool = False,
        extension: str | None = None,
        enabled_default: bool = True,
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry.unique_id}_{key}"
        self._attr_name = name
        self._attr_device_info = (
            coordinator.extension_device_info(extension)
            if extension is not None
            else coordinator.device_info
        )
        self._attr_entity_registry_enabled_default = enabled_default
        self._getter = getter
        if diagnostic:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        if measurement or percentage:
            self._attr_state_class = SensorStateClass.MEASUREMENT
        if percentage:
            self._attr_native_unit_of_measurement = PERCENTAGE
            self._attr_suggested_display_precision = 1
        if duration:
            self._attr_device_class = SensorDeviceClass.DURATION
            self._attr_native_unit_of_measurement = UnitOfTime.SECONDS

    @property
    def native_value(self) -> Any:
        return self._getter(self.coordinator.data)


def voicemail_count(row: dict, field: str) -> int | None:
    """Accept both documented and observed firmware spellings."""
    if field == "urgmsg":
        raw = row.get("urgmsg", row.get("urgemsg"))
    elif field == "newmsg":
        raw = row.get("newmsg", row.get("newms"))
    else:
        raw = row.get(field)
    return integer(raw)


class UCMExtensionStatus(UCMSensor):
    """Primary extension status and the complete read-only extension telemetry."""

    def __init__(self, coordinator: UCMCoordinator, extension: str) -> None:
        self._extension = extension
        super().__init__(
            coordinator,
            f"extension_{extension}_status",
            "Status",
            lambda data: self._state(data),
            extension=extension,
        )

    def _state(self, data: dict) -> str | None:
        value = data["accounts"].get(self._extension, {}).get("status")
        return value if isinstance(value, str) and value in EXTENSION_STATES else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data
        ext = self._extension
        row = data["accounts"].get(ext, {})
        return {
            "extension": ext,
            "account_type": row.get("account_type"),
            "registered": extension_flag(data, ext, "registered"),
            "ringing": extension_flag(data, ext, "ringing"),
            "in_call": extension_flag(data, ext, "in_call"),
            "new_voicemail": voicemail_count(row, "newmsg"),
            "urgent_voicemail": voicemail_count(row, "urgmsg"),
            "old_voicemail": voicemail_count(row, "oldmsg"),
        }


class UCMTrunkStatus(UCMSensor):
    """A trunk's status with safe inventory metadata."""

    def __init__(
        self, coordinator: UCMCoordinator, idx: str, inventory_key: str
    ) -> None:
        self._idx = idx
        self._inventory_key = inventory_key
        row = self._row(coordinator.data)
        kind = "Analog trunk" if inventory_key == "analog_trunks" else "VoIP trunk"
        name = row.get("trunk_name")
        label = f"{kind} {name} ({idx})" if name else f"{kind} {idx}"
        super().__init__(
            coordinator,
            f"{inventory_key}_{idx}_status",
            f"{label} status",
            lambda data: trunk_status(data, idx, inventory_key),
        )

    def _row(self, data: dict) -> dict:
        return next(
            (
                row
                for row in data.get(self._inventory_key) or []
                if str(row.get("trunk_index")) == self._idx
            ),
            {},
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        row = self._row(self.coordinator.data)
        fields = {
            "trunk_index": self._idx,
            "trunk_name": row.get("trunk_name"),
            "trunk_type": row.get("trunk_type")
            if self._inventory_key == "trunks"
            else "analog",
            "out_of_service": row.get("out_of_service"),
        }
        for key in (
            "description",
            "trunk_description",
            "technology",
            "chans",
            "trunkmode",
        ):
            if row.get(key) is not None:
                fields["description" if key == "trunk_description" else key] = row[key]
        return fields


class UCMPhoneInventory(UCMSensor):
    """Zero Config inventory is not a claim of registration or reachability."""

    def __init__(self, coordinator):
        super().__init__(coordinator,"phone_inventory","Zero Config phones",
                         lambda d: count(d.get("phone_inventory")),diagnostic=True)

    @property
    def extra_state_attributes(self):
        rows = self.coordinator.data.get("phone_inventory")
        return {"phones": rows} if rows is not None else {}


@callback
def async_setup_ucm_sensors(
    coordinator: UCMCoordinator, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Set up system and dynamically discovered extension/trunk sensors."""
    sensors = [
        UCMSensor(
            coordinator,
            "uptime",
            "Uptime",
            lambda d: uptime(d["health"].get("up-time")),
            diagnostic=True,
            duration=True,
        ),
        UCMSensor(
            coordinator, "extensions", "Extensions", lambda d: count(d["accounts"])
        ),
        UCMSensor(
            coordinator,
            "registered_extensions",
            "Registered extensions",
            lambda d: registered_count(d["accounts"]),
        ),
        UCMSensor(
            coordinator,
            "bridged_calls",
            "Connected calls",
            lambda d: count(d["bridged"]),
        ),
        UCMSensor(
            coordinator,
            "unbridged_channels",
            "Unbridged channels",
            lambda d: count(d["unbridged"]),
        ),
        UCMSensor(coordinator, "trunks", "VoIP trunks", lambda d: count(d["trunks"])),
        UCMSensor(
            coordinator,
            "analog_trunks",
            "Analog trunks",
            lambda d: count(d.get("analog_trunks")),
        ),
    ]
    for key in (
        "base-version",
        "boot-version",
        "core-version",
        "rcvr-version",
        "lang-version",
        "gswave-version",
    ):
        if key in coordinator.info:
            sensors.append(
                UCMSensor(
                    coordinator,
                    key,
                    key.replace("-", " ").capitalize(),
                    lambda _data, key=key: coordinator.info.get(key),
                    diagnostic=True,
                )
            )
    if coordinator.snmp:
        bare_percentages = bare_resource_percentages(coordinator.info)
        for key in OIDS:

            def metric(d, key=key):
                raw = (d.get("snmp") or {}).get(key)
                if key.startswith("calls_") or key == "concurrent_calls":
                    return integer(raw)
                if key in ("disk_usage", "memory_usage", "cpu_load"):
                    explicit = resource_percentage(raw)
                    if explicit is not None:
                        return f"{explicit:.1f}%"
                return raw if raw != "" else None

            sensors.append(
                UCMSensor(
                    coordinator,
                    f"snmp_{key}",
                    key.replace("_", " ").capitalize(),
                    metric,
                    diagnostic=True,
                    enabled_default=not (
                        key == "disk_usage"
                        or (bare_percentages and key in ("memory_usage", "cpu_load"))
                    ),
                )
            )
        for key in ("disk_usage", "memory_usage", "cpu_load"):

            def percent(d, key=key):
                raw = (d.get("snmp") or {}).get(key)
                return resource_percentage(
                    raw,
                    allow_bare=bare_percentages and key in ("memory_usage", "cpu_load"),
                )

            sensors.append(
                UCMSensor(
                    coordinator,
                    f"snmp_{key}_percent",
                    "CPU usage (%)"
                    if key == "cpu_load"
                    else key.replace("_", " ").capitalize() + " (%)",
                    percent,
                    diagnostic=True,
                    percentage=True,
                )
            )
    if coordinator.push_enabled:
        keys = (
            PBX_COUNT_FIELDS
            | PBX_FLAG_FIELDS
            | {f"network_{key.lower()}" for key in NETWORK_FIELDS}
            | {
                "power-port1",
                "power-port2",
                "power-poe",
                "interface-usbdisk",
                "interface-sdcard",
                "ha_HO",
                "ha_haOL",
                "ha_haERR",
                "ha_bkp4web",
                "ha_schedule",
            }
        )
        for key in sorted(keys):
            sensors.append(
                UCMSensor(
                    coordinator,
                    f"push_{key}",
                    key.replace("_", " ").replace("-", " ").capitalize(),
                    lambda data, key=key: data.get("push_metrics", {}).get(key),
                    diagnostic=True,
                    measurement=key in PBX_COUNT_FIELDS,
                )
            )
    if "phone_inventory" in coordinator.data:
        sensors.append(UCMPhoneInventory(coordinator))
    async_add_entities(sensors)
    seen: set[str] = set()
    seen_trunks: set[tuple[str, str]] = set()
    seen_metrics: set[str] = set()

    @callback
    def add_dynamic() -> None:
        seen.difference_update(coordinator.retired_extensions)
        entities = []
        for ext in coordinator.data["accounts"]:
            if ext in seen:
                continue
            seen.add(ext)
            entities.append(UCMExtensionStatus(coordinator, ext))
            # Preserve unique IDs and existing entity registry choices for
            # beta upgrades. New installations default to only the status
            # sensor with all voicemail attributes.
            for field, label in (
                ("newmsg", "New voicemail"),
                ("urgmsg", "Urgent voicemail"),
                ("oldmsg", "Old voicemail"),
            ):
                entities.append(
                    UCMSensor(
                        coordinator,
                        f"extension_{ext}_{field}",
                        label,
                        lambda data, ext=ext, field=field: voicemail_count(
                            data["accounts"].get(ext, {}), field
                        ),
                        extension=ext,
                        enabled_default=False,
                    )
                )
        for inventory_key in ("trunks", "analog_trunks"):
            for trunk in coordinator.data.get(inventory_key) or []:
                idx = str(trunk.get("trunk_index", ""))
                if not idx.isdecimal() or (inventory_key, idx) in seen_trunks:
                    continue
                seen_trunks.add((inventory_key, idx))
                entities.append(UCMTrunkStatus(coordinator, idx, inventory_key))
        for key in coordinator.data.get("push_metrics", {}):
            if (
                not key.startswith(("storage_", "interface-fxs_", "interface-fxo_"))
                or key in seen_metrics
            ):
                continue
            seen_metrics.add(key)
            entities.append(
                UCMSensor(
                    coordinator,
                    f"push_{key}",
                    key.replace("_", " ").replace("-", " ").capitalize(),
                    lambda data, key=key: data.get("push_metrics", {}).get(key),
                    diagnostic=True,
                )
            )
        if entities:
            async_add_entities(entities)

    add_dynamic()
    coordinator.entry.async_on_unload(coordinator.async_add_listener(add_dynamic))
