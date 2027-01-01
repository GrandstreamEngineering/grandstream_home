"""Normalize read-only Zero Config inventory; never provision a device."""

from __future__ import annotations

import ipaddress
import re
from typing import Any

from .phone_api import normalize_mac

# Include candidates even if their version of the web API is unverified.
PHONE_MODEL = re.compile(
    r"(?:WP[0-9]{3}|GRP[0-9]{4}[A-Z]*|GXV[0-9]{4}|GXP[0-9]{4}|GHP[0-9]{3}[A-Z]*)"
)
VERIFIED_MODELS = frozenset({"WP826", "GRP2602P", "GRP2612P"})


def phone_ip(value: Any) -> str | None:
    """Require a literal usable private/local address; no URL or hostname injection."""
    try:
        address = ipaddress.ip_address(str(value))
    except ValueError:
        return None
    if (
        address.is_loopback
        or address.is_unspecified
        or address.is_multicast
        or address.is_link_local
    ):
        return None
    return str(address) if address.is_private else None


def normalize_inventory(rows: list[dict]) -> list[dict]:
    """Project only non-secret device metadata, refusing conflicting identities."""
    by_mac: dict[str, dict] = {}
    conflicts = set()
    for row in rows:
        mac = normalize_mac(str(row.get("mac", "")))
        ip = phone_ip(row.get("ip"))
        model = str(row.get("model", "")).strip().upper()
        if not mac or not ip or not PHONE_MODEL.fullmatch(model):
            continue
        item = {"mac": mac, "ip": ip, "model": model}
        for key in ("firmware", "version", "status"):
            if isinstance(value := row.get(key), str):
                item[key] = value[:64]
        if mac in by_mac and by_mac[mac]["ip"] != ip:
            conflicts.add(mac)
        by_mac[mac] = item
    # Multiple identities at one IP are ambiguous. Never offer either.
    ips = {}
    for mac, item in by_mac.items():
        ips.setdefault(item["ip"], []).append(mac)
    conflicts.update(mac for group in ips.values() if len(group) > 1 for mac in group)
    return [item for mac, item in by_mac.items() if mac not in conflicts]


def phone_unique_id(mac: str) -> str:
    return f"phone_{mac.lower()}"


def sip_server_matches(server: Any, host: str) -> bool:
    """Match direct SIP server IP, not loose string prefix or extension alone."""
    if not isinstance(server, str):
        return False
    from urllib.parse import urlsplit

    try:
        parsed = urlsplit("//" + server.strip())
        return (
            parsed.username is None
            and parsed.password is None
            and not parsed.path
            and not parsed.query
            and not parsed.fragment
            and ipaddress.ip_address(parsed.hostname or "")
            == ipaddress.ip_address(host)
        )
    except ValueError:
        return False


def account_ownership(
    accounts: list[dict], pbx_host: str, extensions: set[str]
) -> set[int]:
    """Mark only confirmed account-to-PBX matches, not other SIP providers."""
    return {
        int(a["id"])
        for a in accounts
        if str(a.get("id", "")).isdigit()
        and str(a.get("sip_id", "")) in extensions
        and sip_server_matches(a.get("sip_server"), pbx_host)
    }
