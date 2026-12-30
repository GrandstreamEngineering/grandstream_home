"""Asynchronous client for the Grandstream IPPBX HTTPS API.

Protocol reference: https://documentation.grandstream.com/knowledge-base/https-api/
Only explicitly supported actions are exposed. Never include raw payloads or
credentials in exceptions, logs, entity attributes or diagnostics.
"""

from __future__ import annotations

import asyncio
import hashlib
from typing import Any

import aiohttp
from yarl import URL


class UCMError(Exception):
    """A PBX API request failed."""


class UCMAuthError(UCMError):
    """The PBX rejected credentials."""


class UCMStatusError(UCMError):
    """The PBX returned an unsuccessful API status."""

    def __init__(self, action: str, status: int) -> None:
        self.status = status
        super().__init__(f"{action} returned API status {status}")


class UCMClient:
    """Manage a dedicated HTTPS API session per PBX."""

    _EXPIRED = frozenset({-5, -6, -7, -8})
    _INVALID_AUTH = frozenset({-37, -70, -71})

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        port: int,
        username: str,
        password: str,
        *,
        verify_ssl: bool = True,
    ) -> None:
        self.session = session
        self.url = URL.build(scheme="https", host=host, port=port, path="/api")
        self.ws_url = self.url.with_scheme("wss").with_path("/websockify")
        self.username = username
        self._password = password
        self.verify_ssl = verify_ssl
        self._cookie: str | None = None
        self._lock = asyncio.Lock()

    async def _post(self, action: str, **fields: Any) -> Any:
        """Send a request without redirecting or leaking response contents."""
        try:
            async with self.session.post(
                self.url,
                json={"request": {"action": action, **fields}},
                ssl=self.verify_ssl,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as response:
                if response.status != 200:
                    raise UCMError(f"{action} returned HTTP {response.status}")
                result = await response.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise UCMError(f"{action} failed to communicate with PBX") from None
        if not isinstance(result, dict):
            raise UCMError(f"{action} returned an unexpected response")
        try:
            status = int(result["status"])
        except (KeyError, TypeError, ValueError):
            raise UCMError(f"{action} returned an invalid status") from None
        if status:
            if action in {"challenge", "login"} and status in self._INVALID_AUTH:
                raise UCMAuthError("PBX rejected API credentials")
            raise UCMStatusError(action, status)
        return result.get("response", {})

    async def _login(self) -> None:
        reply = await self._post("challenge", user=self.username, version="1.0")
        if not isinstance(reply, dict) or not isinstance(reply.get("challenge"), str):
            raise UCMError("PBX returned an invalid challenge")
        # MD5 is required by the Grandstream challenge-response protocol;
        # HTTPS is still required to protect all traffic.
        token = hashlib.md5(
            (reply["challenge"] + self._password).encode(), usedforsecurity=False
        ).hexdigest()
        result = await self._post("login", user=self.username, token=token)
        if not isinstance(result, dict) or not isinstance(result.get("cookie"), str):
            raise UCMError("PBX returned an invalid session")
        self._cookie = result["cookie"]

    async def _query(self, action: str, *, retry: bool = True, **fields: Any) -> Any:
        async with self._lock:
            if self._cookie is None:
                await self._login()
            try:
                return await self._post(action, cookie=self._cookie, **fields)
            except UCMStatusError as err:
                if err.status not in self._EXPIRED:
                    raise
                self._cookie = None
                # Do not replay state-changing commands, even when the
                # session is believed to have expired.
                if not retry:
                    raise
                await self._login()
                return await self._post(action, cookie=self._cookie, **fields)

    async def session_cookie(self) -> str:
        """Return the current authenticated cookie for documented WSS reuse."""
        async with self._lock:
            if self._cookie is None:
                await self._login()
            assert self._cookie is not None
            return self._cookie

    async def close(self) -> None:
        """Release only this PBX session (the HA HTTP session is shared)."""
        async with self._lock:
            if self._cookie:
                try:
                    await self._post("logout", cookie=self._cookie)
                except UCMError:
                    pass
                finally:
                    self._cookie = None

    async def system(self) -> dict[str, Any]:
        """Identify the PBX and retrieve its firmware version."""
        result = await self._query("getSystemGeneralStatus")
        if not isinstance(result, dict):
            raise UCMError("Invalid system information")
        return {
            k: result[k]
            for k in (
                "product-model",
                "prog-version",
                "base-version",
                "boot-version",
                "core-version",
                "rcvr-version",
                "lang-version",
                "gswave-version",
            )
            if k in result
        }

    async def health(self) -> dict[str, Any]:
        """Read non-secret system status."""
        result = await self._query("getSystemStatus")
        if not isinstance(result, dict):
            raise UCMError("Invalid system status")
        return {
            k: result[k]
            for k in (
                "serial-number",
                "up-time",
                "idle-time",
                "system-time",
                "part-number",
            )
            if k in result
        }

    async def _list(self, action: str, key: str, **fields: Any) -> list[dict[str, Any]]:
        """Read all rows; honor pagination when the PBX reports it."""
        items: list[dict[str, Any]] = []
        page = 1
        while page <= 100:
            response = await self._query(action, page=str(page), **fields)
            if not isinstance(response, dict) or not isinstance(
                response.get(key), list
            ):
                raise UCMError(f"{action} returned an invalid list")
            rows = response[key]
            if not all(isinstance(row, dict) for row in rows):
                raise UCMError(f"{action} returned invalid rows")
            items.extend(rows)
            try:
                total_pages = int(response.get("total_page", 1))
            except (ValueError, TypeError):
                raise UCMError(f"{action} returned invalid pagination") from None
            if page >= total_pages:
                return items
            page += 1
        raise UCMError(f"{action} exceeded pagination limit")

    async def accounts(self) -> list[dict[str, Any]]:
        """Read extension states and message counts without SIP passwords."""
        keys = (
            "extension",
            "account_type",
            "out_of_service",
            "status",
            "urgmsg",
            "urgemsg",
            "newmsg",
            "newms",
            "oldmsg",
        )
        try:
            rows = await self._list(
                "listAccount",
                "account",
                options="extension,account_type,out_of_service,status,urgmsg,newmsg,oldmsg",
            )
        except UCMStatusError as err:
            if err.status not in (-1, -15, -19):
                raise
            # The API documentation uses both spellings for voicemail counts.
            # Older firmware may reject optional fields. Retain basic status.
            rows = await self._list(
                "listAccount",
                "account",
                options="extension,account_type,out_of_service,status",
            )
        return [{k: row[k] for k in keys if k in row} for row in rows]

    async def trunks(self) -> list[dict[str, Any]]:
        """Read trunk inventory; status may only be available in WSS events."""
        keys = ("trunk_index", "trunk_name", "trunk_type", "out_of_service")
        rows = await self._list(
            "listVoIPTrunk",
            "voip_trunk",
            options="trunk_index,trunk_name,trunk_type,trunks.out_of_service",
        )
        return [{k: row[k] for k in (*keys, "status") if k in row} for row in rows]

    async def analog_trunks(self) -> list[dict[str, Any]]:
        """Read analog trunk inventory including physical port assignment."""
        keys = ("trunk_name", "trunk_index", "chans", "out_of_service", "trunkmode")
        rows = await self._list(
            "listAnalogTrunk", "analogtrunk", options=",".join(keys)
        )
        return [{key: row[key] for key in keys if key in row} for row in rows]

    async def paging_groups(self) -> list[dict[str, Any]]:
        keys = ("extension", "paginggroup_type", "enable")
        rows = await self._list(
            "listPaginggroup", "paginggroup", options=",".join(keys)
        )
        return [{key: row[key] for key in keys if key in row} for row in rows]

    async def multicast_page(self, caller: str, pagingnum: str) -> None:
        """Initiate a preconfigured local multicast page."""
        await self._query(
            "MulticastPaging", retry=False, caller=caller, pagingnum=pagingnum
        )

    async def bridged_calls(self) -> list[dict[str, Any]]:
        """Read live channels, excluding caller names and numbers."""
        rows = await self._list("listBridgedChannels", "channel")
        return [
            {k: row[k] for k in ("channel1", "channel2", "bridge_id") if k in row}
            for row in rows
        ]

    async def unbridged_calls(self) -> list[dict[str, Any]]:
        """Read unbridged channel names and states."""
        rows = await self._list("listUnBridgedChannels", "channel")
        return [{k: row[k] for k in ("channel", "state") if k in row} for row in rows]

    async def dial_extension(self, caller: str, callee: str) -> None:
        """Initiate a PBX-local call (validate targets in HA service)."""
        await self._query("dialExtension", retry=False, caller=caller, callee=callee)

    async def transfer(self, channel: str, extension: str) -> None:
        """Transfer a currently active channel to a local extension."""
        await self._query(
            "callTransfer", retry=False, channel=channel, extension=extension
        )
