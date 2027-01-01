"""PBX connectivity and extension automation binary sensors."""

from __future__ import annotations

from collections.abc import Callable

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .ucm import UCMCoordinator
from .ucm_events import EXTENSION_STATES


def extension_flag(data: dict, extension: str, flag: str) -> bool | None:
    state = data["accounts"].get(extension, {}).get("status")
    if not isinstance(state, str) or state not in EXTENSION_STATES:
        return None
    if flag == "registered":
        return state != "Unavailable"
    if flag == "ringing":
        return state == "Ringing"
    return state in ("InUse", "Busy", "Ringing")


class UCMBinarySensor(CoordinatorEntity[UCMCoordinator], BinarySensorEntity):
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: UCMCoordinator,
        key: str,
        name: str,
        getter: Callable[[], bool | None],
        *,
        connection: bool = False,
        always: bool = False,
        diagnostic: bool = False,
        extension: str | None = None,
        enabled_default: bool = True,
    ):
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
        self._always = always
        if connection:
            self._attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
        if diagnostic:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def available(self) -> bool:
        return self._always or super().available

    @property
    def is_on(self) -> bool | None:
        return self._getter()


@callback
def async_setup_ucm_binary_sensors(
    coordinator: UCMCoordinator, add: AddConfigEntryEntitiesCallback
) -> None:
    entities = [
        UCMBinarySensor(
            coordinator,
            "api_connected",
            "PBX API connected",
            lambda: coordinator.last_update_success,
            connection=True,
            always=True,
            diagnostic=True,
        )
    ]
    if coordinator.push_enabled:
        entities.append(
            UCMBinarySensor(
                coordinator,
                "push_connected",
                "Live events connected",
                lambda: coordinator.push_connected,
                connection=True,
                always=True,
                diagnostic=True,
            )
        )
    if coordinator.snmp:
        entities.append(
            UCMBinarySensor(
                coordinator,
                "snmp_connected",
                "SNMP health available",
                lambda: bool(
                    coordinator.last_update_success and coordinator.data.get("snmp")
                ),
                connection=True,
                always=True,
                diagnostic=True,
            )
        )
    add(entities)
    seen = set()

    @callback
    def dynamic() -> None:
        seen.difference_update(coordinator.retired_extensions)
        new = []
        for ext in coordinator.data["accounts"]:
            if ext in seen:
                continue
            seen.add(ext)
            for flag in ("registered", "ringing", "in_call"):
                new.append(
                    UCMBinarySensor(
                        coordinator,
                        f"extension_{ext}_{flag}",
                        flag.replace("_", " ").capitalize(),
                        lambda ext=ext, flag=flag: extension_flag(
                            coordinator.data, ext, flag
                        ),
                        connection=flag == "registered",
                        extension=ext,
                        enabled_default=False,
                    )
                )
        if new:
            add(new)

    dynamic()
    coordinator.entry.async_on_unload(coordinator.async_add_listener(dynamic))
