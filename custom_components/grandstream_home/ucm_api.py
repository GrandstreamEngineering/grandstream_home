"""Asynchronous client for the Grandstream IPPBX HTTPS API.

Protocol reference: https://documentation.grandstream.com/knowledge-base/https-api/
Only explicitly supported actions are exposed. Never include raw payloads or
credentials in exceptions, logs, entity attributes or diagnostics.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from typing import Any

import aiohttp
from yarl import URL


class UCMError(Exception):
    """A PBX API request failed; messages contain only safe protocol details."""

    error_key = "ucm_invalid_response"


class UCMConnectionError(UCMError):
    """The HTTPS request could not reach the PBX."""

    error_key = "ucm_network_error"


class UCMTimeoutError(UCMConnectionError):
    """The HTTPS request exceeded its timeout."""

    error_key = "ucm_timeout"


class UCMTLSError(UCMConnectionError):
    """The TLS handshake or certificate validation failed."""

    error_key = "ucm_tls_error"


class UCMHTTPError(UCMError):
    """HTTP response did not indicate success."""

    def __init__(self, action: str, status: int) -> None:
        self.error_key = (
            "ucm_access_denied" if status in (401, 403) else "ucm_http_error"
        )
        super().__init__(f"{action} returned HTTP {status}")


class UCMAuthError(UCMError):
    """The PBX rejected credentials."""

    error_key = "ucm_invalid_auth"


class UCMStatusError(UCMError):
    """The PBX returned an unsuccessful API status."""

    def __init__(self, action: str, status: int) -> None:
        self.status = status
        self.error_key = {
            -47: "ucm_permission_denied",
            -68: "ucm_login_restricted",
            -70: "ucm_login_restricted",
            -19: "ucm_unsupported_action",
            -45: "ucm_busy",
            -46: "ucm_busy",
            -57: "ucm_busy",
        }.get(status, "ucm_api_error")
        super().__init__(f"{action} returned API status {status}")


class UCMClient:
    """Manage a dedicated HTTPS API session per PBX."""

    _EXPIRED = frozenset({-5, -6, -7, -8})
    _INVALID_AUTH = frozenset({-37, -71})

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
        self.accounts_inventory_complete = False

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
                    raise UCMHTTPError(action, response.status)
                result = await response.json(content_type=None)
        except aiohttp.ClientSSLError:
            raise UCMTLSError(f"{action}: TLS handshake failed") from None
        except TimeoutError:
            raise UCMTimeoutError(f"{action}: HTTPS request timed out") from None
        except aiohttp.ClientError:
            raise UCMConnectionError(f"{action}: HTTPS connection failed") from None
        except ValueError:
            raise UCMError(f"{action} returned invalid JSON") from None
        if not isinstance(result, dict):
            raise UCMError(f"{action} returned an unexpected response")
        try:
            status = int(result["status"])
        except (KeyError, TypeError, ValueError):
            raise UCMError(f"{action} returned an invalid status") from None
        if status:
            if action in {"challenge", "login"} and status in self._INVALID_AUTH:
                raise UCMAuthError(
                    f"{action}: PBX rejected credentials (API status {status})"
                )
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

    async def _list(
        self, action: str, key: str, *, omit_initial_page: bool = False, **fields: Any
    ) -> list[dict[str, Any]]:
        """Read all rows; honor pagination when the PBX reports it."""
        items: list[dict[str, Any]] = []
        page = 1
        while page <= 100:
            request_fields = dict(fields)
            if page > 1 or not omit_initial_page:
                request_fields["page"] = str(page)
            response = await self._query(action, **request_fields)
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
            if not 0 <= total_pages <= 100 or (page < total_pages and not rows):
                raise UCMError(f"{action} returned incomplete pagination")
            if page >= total_pages:
                return items
            page += 1
        raise UCMError(f"{action} exceeded pagination limit")

    async def zero_config_phones(self) -> list[dict[str, Any]]:
        """Read the Zero Config inventory (available on tested UCM firmware)."""
        from .phone_inventory import normalize_inventory

        items = []
        for page in range(1, 101):
            fields = {} if page == 1 else {"page": str(page)}
            response = await self._query("listZeroConfig", **fields)
            if not isinstance(response, dict):
                raise UCMError("Zero Config returned an invalid response")
            lists = [value for value in response.values() if isinstance(value, list)]
            if len(lists) != 1 or not all(isinstance(row, dict) for row in lists[0]):
                raise UCMError("Zero Config returned an unrecognized inventory")
            items.extend(lists[0])
            try:
                pages = int(response.get("total_page", 1))
            except (TypeError, ValueError):
                raise UCMError("Zero Config returned invalid pagination") from None
            if not 0 <= pages <= 100:
                raise UCMError("Zero Config returned invalid pagination")
            if page >= pages:
                return normalize_inventory(items)
            if not lists[0]:
                raise UCMError("Zero Config returned incomplete pagination")
        raise UCMError("Zero Config exceeded pagination limit")

    async def accounts(self) -> list[dict[str, Any]]:
        """Read only allowlisted extension fields from the account inventory.

        UCM 1.0.35.20 silently omits status and voicemail when unsupported
        options are mixed with live fields. Its unfiltered listAccount reply
        returns both. Do not request getSIPAccount (which includes secrets).
        """
        self.accounts_inventory_complete = False
        rows = await self._list("listAccount", "account", omit_initial_page=True)
        complete = True
        seen = set()
        keys = ("extension", "account_type", "out_of_service", "status")
        result = []
        for row in rows:
            ext = str(row.get("extension", ""))
            if not re.fullmatch(r"[0-9]{1,16}", ext) or ext in seen:
                complete = False
                continue
            seen.add(ext)
            safe = {k: row[k] for k in keys if k in row}
            name = row.get("fullname")
            if isinstance(name, str):
                safe["fullname"] = " ".join(name.split())[:100]
            elif "fullname" in row:
                safe["fullname"] = None
            # Normalize firmware-specific voicemail aliases before WebSocket
            # patches merge into the same fields. Never retain addresses,
            # department details, account identifiers or other response data.
            for key, aliases in {
                "newmsg": ("newmsg", "newms"),
                "urgmsg": ("urgmsg", "urgemsg"),
                "oldmsg": ("oldmsg",),
            }.items():
                for alias in aliases:
                    if row.get(alias) is not None:
                        safe[key] = row[alias]
                        break
            result.append(safe)
        self.accounts_inventory_complete = complete
        return result

    @staticmethod
    def _safe_trunks(rows: list[dict], fields: tuple[str, ...]) -> list[dict]:
        """Keep trunk labels and health only; never host, username or secret."""
        result = []
        for row in rows:
            if not str(row.get("trunk_index", "")).isdecimal():
                continue
            safe = {k: row[k] for k in fields if k in row}
            for key in ("trunk_name", "description", "trunk_description"):
                if isinstance(value := row.get(key), str):
                    safe[key] = " ".join(value.split())[:255]
            result.append(safe)
        return result

    async def trunks(self) -> list[dict[str, Any]]:
        """Read trunk inventory; status may only be available in WSS/SNMP."""
        rows = await self._list("listVoIPTrunk", "voip_trunk", omit_initial_page=True)
        return self._safe_trunks(
            rows,
            ("trunk_index", "trunk_type", "out_of_service", "status", "technology"),
        )

    async def analog_trunks(self) -> list[dict[str, Any]]:
        """Read analog trunk inventory including physical port assignment."""
        rows = await self._list(
            "listAnalogTrunk", "analogtrunk", omit_initial_page=True
        )
        return self._safe_trunks(
            rows, ("trunk_index", "chans", "out_of_service", "trunkmode", "status")
        )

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
