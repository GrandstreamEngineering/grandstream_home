"""Decode allowlisted PBX push telemetry without retaining call identities."""

from __future__ import annotations

import re
from typing import Any

EXTENSION = re.compile(r"[0-9]{1,16}\Z")
EXTENSION_STATES = frozenset({"Idle", "InUse", "Busy", "Unavailable", "Ringing"})
TRUNK_STATES = frozenset(
    {
        "Unknown",
        "Unmonitored",
        "Reachable",
        "Unreachable",
        "Registered",
        "Unregistered",
        "Lagged",
        "Failed",
        "Request Sent",
        "Rejected",
        "Timeout",
        "No Authentication",
    }
)
PBX_COUNT_FIELDS = frozenset(
    {
        "calls_num",
        "extension_register",
        "meetroom_inuse",
        "videoconfroom_inuse",
        "parking_inuse",
        "extension_count",
        "meetroom_count",
        "queue_count",
        "parking_count",
        "available_trunk_number",
        "unavailable_trunk_number",
        "busy_trunk_number",
        "unmonitored_trunk_number",
    }
)
PBX_FLAG_FIELDS = frozenset(
    {
        "dynamic_defense",
        "auto_sync",
        "auto_clean",
        "regular_backup",
        "fail2ban",
    }
)
NETWORK_FIELDS = frozenset({"LAN", "WAN", "LAN1", "LAN2", "HBT", "NetHDLC1"})
DISK_FIELDS = frozenset({"disk-total", "disk-avail", "disk-usage"})


def nonnegative(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(str(value))
    except (ValueError, TypeError):
        return None
    return number if 0 <= number <= 2**63 - 1 else None


def rows(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict):
        return [value]
    return (
        [row for row in value if isinstance(row, dict)]
        if isinstance(value, list)
        else []
    )


def decode(
    name: str, body: Any
) -> tuple[dict[str, dict], dict[str, str], dict[str, Any], list[dict]]:
    """Return extension patches, trunk states, diagnostics and sanitized call events."""
    accounts: dict[str, dict] = {}
    trunks: dict[str, str] = {}
    metrics: dict[str, Any] = {}
    calls: list[dict] = []
    if name in {"ExtensionStatus", "VoiceMailStatus"}:
        for row in rows(body):
            ext = str(row.get("extension", row.get("extensions", "")))
            if not EXTENSION.fullmatch(ext):
                continue
            patch = {}
            if (
                name == "ExtensionStatus"
                and isinstance(row.get("status"), str)
                and row["status"] in EXTENSION_STATES
            ):
                patch["status"] = row["status"]
            elif name == "VoiceMailStatus":
                for key, aliases in {
                    "urgmsg": ("urgemsg", "urgmsg"),
                    "newmsg": ("newmsg",),
                    "oldmsg": ("oldmsg",),
                }.items():
                    value = nonnegative(
                        next((row[k] for k in aliases if k in row), None)
                    )
                    if value is not None:
                        patch[key] = value
            if patch:
                accounts.setdefault(ext, {}).update(patch)
    elif name == "TrunkStatus":
        for row in rows(body):
            idx = nonnegative(row.get("trunk_index"))
            if (
                idx is not None
                and isinstance(row.get("status"), str)
                and row["status"] in TRUNK_STATES
            ):
                trunks[str(idx)] = row["status"]
    elif name == "PbxStatus" and isinstance(body, dict):
        for key in PBX_COUNT_FIELDS & body.keys():
            value = nonnegative(body[key])
            if value is not None:
                metrics[key] = value
        for key in PBX_FLAG_FIELDS & body.keys():
            if body[key] in ("yes", "no"):
                metrics[key] = body[key]
    elif name == "EquipmentCapacityStatus" and isinstance(body, dict):
        for key in DISK_FIELDS & body.keys():
            for row in rows(body[key]):
                disk = str(row.get("diskname", ""))
                value = nonnegative(row.get("value"))
                if re.fullmatch(r"[a-zA-Z0-9_.-]{1,32}", disk) and value is not None:
                    # The documentation does not specify units for capacity.
                    metrics[f"storage_{disk}_{key}"] = value
    elif name == "InterfaceStatus" and isinstance(body, dict):
        network = body.get("interface-network")
        if isinstance(network, dict):
            for key in NETWORK_FIELDS & network.keys():
                if network[key] in ("linked", "unlink", "unlinked"):
                    metrics[f"network_{key.lower()}"] = network[key]
        for key in ("power-port1", "power-port2"):
            if body.get(key) in ("Work", "Disconnected", "Abnormal", "Unknown"):
                metrics[key] = body[key]
        if body.get("power-poe") in (0, 1, "0", "1"):
            metrics["power-poe"] = int(body["power-poe"])
        for key in ("interface-fxo", "interface-fxs"):
            for row in rows(body.get(key)):
                chan = nonnegative(row.get("chan"))
                if chan and row.get("status") in ("Idle", "InUse"):
                    metrics[f"{key}_{chan}"] = row["status"]
        for key in ("interface-usbdisk", "interface-sdcard"):
            item = body.get(key)
            if isinstance(item, dict) and str(item.get("status")).lower() in (
                "true",
                "false",
            ):
                metrics[key] = str(item["status"]).lower()
                if metrics[key] == "false":
                    # Disk names are sdaX for USB and mmcblk1pX for SD.
                    prefix = (
                        "storage_sda"
                        if key == "interface-usbdisk"
                        else "storage_mmcblk1p"
                    )
                    # Consumer removes cached storage values for the removed hardware.
                    metrics[f"clear_{prefix}"] = True
    elif name == "HaStatus" and isinstance(body, dict):
        for key in ("HO", "haOL", "haERR", "bkp4web", "schedule"):
            value = nonnegative(body.get(key))
            if value is not None:
                metrics[f"ha_{key}"] = value
    elif name == "ActiveCallStatus":
        for row in rows(body):
            action = row.get("action")
            if action not in ("add", "update", "delete"):
                continue
            call = {"action": action}
            state = row.get("state")
            if state in (
                "Up",
                "Ring",
                "Ringing",
                "Down",
                "Busy",
                "Dialing",
                "Congestion",
            ):
                call["state"] = state
            if row.get("chantype") in ("bridge", "unbridge"):
                call["channel_type"] = row["chantype"]
            calls.append(call)
    return accounts, trunks, metrics, calls
