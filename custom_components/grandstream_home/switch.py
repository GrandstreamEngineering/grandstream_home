"""Grandstream handset switch controls."""

from .phone_entities import phone_controls

PARALLEL_UPDATES = 1


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(phone_controls(entry.runtime_data["phone"], "switch"))
