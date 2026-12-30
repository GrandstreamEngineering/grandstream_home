"""Optional read-only UCM630x SNMPv3 resource and call counters.

Vendor OIDs: https://documentation.grandstream.com/knowledge-base/ip-pbx-snmp-guide/
No community-based or unencrypted fallback. CPU is documented as load average,
so only label it as percent when the device explicitly returns a percent value.
"""

from __future__ import annotations

import asyncio
import ipaddress
from typing import Any

from pysnmp.hlapi.v3arch.asyncio import (
    ContextData,
    ObjectIdentity,
    ObjectType,
    SnmpEngine,
    Udp6TransportTarget,
    UdpTransportTarget,
    UsmUserData,
    get_cmd,
    usmAesCfb128Protocol,
    usmHMACSHAAuthProtocol,
    walk_cmd,
)
from pysnmp.proto import errind
from pysnmp.proto.rfc1905 import EndOfMibView, NoSuchInstance, NoSuchObject
from pysnmp.smi import view

OID_ROOT = "1.3.6.1.4.1.12581.2"
OIDS = {
    "calls_total": "1.1.0",
    "calls_internal": "1.2.0",
    "calls_outbound": "1.3.0",
    "calls_inbound": "1.4.0",
    "calls_answered": "1.5.0",
    "calls_failed": "1.6.0",
    "calls_busy": "1.7.0",
    "calls_unanswered": "1.8.0",
    "hardware_version": "2.2.0",
    "disk_usage": "2.6.0",
    "memory_usage": "2.7.0",
    "cpu_load": "2.8.0",
    "concurrent_calls": "2.9.0",
    "lan_status": "3.1.0",
    "wan_status": "3.8.0",
}


class UCMSNMPError(Exception):
    """A sanitized, actionable SNMP failure."""

    def __init__(self, error_key: str):
        self.error_key = error_key
        super().__init__(error_key)


def _check_response(error: Any, status: Any) -> None:
    if error in (errind.requestTimedOut, errind.emptyResponse):
        raise UCMSNMPError("snmp_timeout")
    if error in (
        errind.unknownUserName,
        errind.unknownSecurityName,
        errind.wrongDigest,
        errind.authenticationFailure,
        errind.authenticationError,
        errind.decryptionError,
        errind.unsupportedSecurityLevel,
    ):
        raise UCMSNMPError("snmp_auth")
    if error in (errind.noAccessEntry, errind.notInView, errind.noSuchView):
        raise UCMSNMPError("snmp_access")
    if error:
        raise UCMSNMPError("snmp_request")
    if status:
        if int(status) in (6, 16):
            raise UCMSNMPError("snmp_access")
        raise UCMSNMPError("snmp_request")


def _prepare_engine() -> SnmpEngine:
    """Load local PySNMP MIBs outside Home Assistant's event loop."""
    engine = SnmpEngine()
    mib_view = view.MibViewController(
        engine.message_dispatcher.mib_instrum_controller.get_mib_builder()
    )
    engine.cache["mibViewController"] = mib_view
    mib_view.mibBuilder.load_modules()
    return engine


class UCMSNMPClient:
    """Read the UCM vendor MIB using SHA-1 authentication and AES-128 privacy."""

    def __init__(
        self, host: str, port: int, username: str, auth_key: str, priv_key: str
    ):
        self.host = host
        self.port = port
        self.engine: SnmpEngine | None = None
        self.auth = UsmUserData(
            username,
            authKey=auth_key,
            privKey=priv_key,
            authProtocol=usmHMACSHAAuthProtocol,
            privProtocol=usmAesCfb128Protocol,
        )

    async def _get_engine(self) -> SnmpEngine:
        if self.engine is None:
            self.engine = await asyncio.to_thread(_prepare_engine)
        return self.engine

    async def metrics(self) -> dict[str, Any]:
        """Read only documented metrics; never expose private SNMP values or errors."""
        transport = (
            Udp6TransportTarget
            if ipaddress.ip_address(self.host).version == 6
            else UdpTransportTarget
        )
        try:
            target = await transport.create(
                (self.host, self.port), timeout=3, retries=1
            )
            error, status, _, bindings = await get_cmd(
                await self._get_engine(),
                self.auth,
                target,
                ContextData(),
                *(
                    ObjectType(ObjectIdentity(f"{OID_ROOT}.{oid}"))
                    for oid in OIDS.values()
                ),
                lookupMib=False,
            )
        except Exception:  # noqa: BLE001 - never expose raw library errors
            raise UCMSNMPError("snmp_client") from None
        _check_response(error, status)
        reverse = {f"{OID_ROOT}.{oid}": key for key, oid in OIDS.items()}
        result = {}
        for oid, value in bindings:
            if isinstance(value, (NoSuchObject, NoSuchInstance, EndOfMibView)):
                continue
            key = reverse.get(str(oid))
            if key:
                result[key] = value.prettyPrint()
        return result

    async def trunk_states(self) -> dict[str, str]:
        """Walk documented name/status columns; join by SNMP row index.

        Row index is not assumed to equal HTTP trunk_index. A consumer must
        match the unique trunk display name to the HTTP inventory.
        """
        transport = (
            Udp6TransportTarget
            if ipaddress.ip_address(self.host).version == 6
            else UdpTransportTarget
        )
        try:
            target = await transport.create(
                (self.host, self.port), timeout=3, retries=1
            )
            columns = []
            async with asyncio.timeout(10):
                for suffix in ("5.1.1.2", "5.1.1.4"):
                    prefix = f"{OID_ROOT}.{suffix}"
                    values = {}
                    async for error, status, _, bindings in walk_cmd(
                        self.engine,
                        self.auth,
                        target,
                        ContextData(),
                        ObjectType(ObjectIdentity(prefix)),
                        lookupMib=False,
                        lexicographicMode=False,
                        maxRows=256,
                        maxCalls=256,
                    ):
                        _check_response(error, status)
                        for oid, value in bindings:
                            oid_text = str(oid)
                            if not oid_text.startswith(prefix + ".") or isinstance(
                                value, (NoSuchObject, NoSuchInstance, EndOfMibView)
                            ):
                                continue
                            values[oid_text[len(prefix) + 1 :]] = value.prettyPrint()
                    columns.append(values)
        except UCMSNMPError:
            raise
        except TimeoutError:
            raise UCMSNMPError("snmp_timeout") from None
        except Exception:  # noqa: BLE001 - an SNMP error must not break HTTP polling
            raise UCMSNMPError("snmp_client") from None
        names, states = columns
        result = {}
        for idx, name in names.items():
            if idx in states and sum(other == name for other in names.values()) == 1:
                result[name] = states[idx]
        return result

    def close(self) -> None:
        if self.engine is not None:
            self.engine.close_dispatcher()
            self.engine = None
