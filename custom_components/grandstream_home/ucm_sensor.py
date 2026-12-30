"""UCM entities, separate from the GDS/GNS device metrics."""

from __future__ import annotations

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


def uptime(value: Any) -> int | None:
    if not isinstance(value, str):
        return None
    try:
        hours, minutes, seconds = map(int, value.split(":"))
    except ValueError:
        return None
    if hours < 0 or not 0 <= minutes < 60 or not 0 <= seconds < 60:
        return None
    return 3600 * hours + 60 * minutes + seconds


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
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry.unique_id}_{key}"
        self._attr_name = name
        self._attr_device_info = coordinator.device_info
        self._getter = getter
        if diagnostic:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        if measurement or percentage:
            self._attr_state_class = SensorStateClass.MEASUREMENT
        if percentage:
            self._attr_native_unit_of_measurement = PERCENTAGE
        if duration:
            self._attr_device_class = SensorDeviceClass.DURATION
            self._attr_native_unit_of_measurement = UnitOfTime.SECONDS

    @property
    def native_value(self) -> Any:
        return self._getter(self.coordinator.data)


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
        for key in OIDS:

            def metric(d, key=key):
                raw = (d.get("snmp") or {}).get(key)
                if key.startswith("calls_") or key == "concurrent_calls":
                    return integer(raw)
                return raw

            sensors.append(
                UCMSensor(
                    coordinator,
                    f"snmp_{key}",
                    key.replace("_", " ").capitalize(),
                    metric,
                    diagnostic=True,
                )
            )
        for key in ("disk_usage", "memory_usage", "cpu_load"):

            def percent(d, key=key):
                raw = (d.get("snmp") or {}).get(key)
                if not isinstance(raw, str) or not raw.strip().endswith("%"):
                    return None
                try:
                    parsed = float(raw.strip()[:-1])
                except ValueError:
                    return None
                return parsed if 0 <= parsed <= 100 else None

            sensors.append(
                UCMSensor(
                    coordinator,
                    f"snmp_{key}_percent",
                    key.replace("_", " ").capitalize() + " (%)",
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
    async_add_entities(sensors)
    seen: set[str] = set()
    seen_trunks: set[tuple[str, str]] = set()
    seen_metrics: set[str] = set()

    @callback
    def add_dynamic() -> None:
        entities = []
        for ext in coordinator.data["accounts"]:
            if ext in seen:
                continue
            seen.add(ext)
            # Do not publish subscriber names, addresses or dialed numbers.
            for field, label in (
                ("status", "Status"),
                ("newmsg", "New voicemail"),
                ("urgmsg", "Urgent voicemail"),
                ("oldmsg", "Old voicemail"),
            ):

                def get_value(d: dict, ext=ext, field=field):
                    row = d["accounts"].get(ext, {})
                    raw = row.get(field)
                    if field == "urgmsg":
                        raw = row.get("urgmsg", row.get("urgemsg"))
                    elif field == "newmsg":
                        raw = row.get("newmsg", row.get("newms"))
                    return raw if field == "status" else integer(raw)

                entities.append(
                    UCMSensor(
                        coordinator,
                        f"extension_{ext}_{field}",
                        f"Extension {ext} {label}",
                        get_value,
                    )
                )
        for inventory_key in ("trunks", "analog_trunks"):
            for trunk in coordinator.data.get(inventory_key) or []:
                idx = str(trunk.get("trunk_index", ""))
                if not idx.isdecimal() or (inventory_key, idx) in seen_trunks:
                    continue
                seen_trunks.add((inventory_key, idx))
                entities.append(
                    UCMSensor(
                        coordinator,
                        f"{inventory_key}_{idx}_status",
                        f"{inventory_key.replace('_', ' ').capitalize()} {idx} status",
                        lambda data, idx=idx, inventory_key=inventory_key: trunk_status(
                            data, idx, inventory_key
                        ),
                    )
                )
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
