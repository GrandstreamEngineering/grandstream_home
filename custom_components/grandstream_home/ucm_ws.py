"""Opt-in push monitoring for the documented Grandstream IP-PBX WebSocket API."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable
from typing import Any

import aiohttp

from .ucm_api import UCMAuthError, UCMClient, UCMError

_LOGGER = logging.getLogger(__name__)
EVENTS = (
    "ExtensionStatus",
    "VoiceMailStatus",
    "TrunkStatus",
    "ActiveCallStatus",
    "PbxStatus",
    "EquipmentCapacityStatus",
    "InterfaceStatus",
    "HaStatus",
)
KNOWN_EVENTS = {name.lower(): name for name in EVENTS}
HEARTBEAT = 20.0


def messages(payload: Any) -> list[dict[str, Any]]:
    """Handle both documented batched and single-message envelopes."""
    if not isinstance(payload, dict):
        return []
    message = payload.get("message")
    if isinstance(message, dict):
        return [message]
    if isinstance(message, list):
        return [item for item in message if isinstance(item, dict)]
    return []


async def reject_redirect(*args: Any) -> None:
    """Never follow a PBX websocket redirect."""
    raise UCMError("PBX WebSocket redirected")


class UCMWebSocket:
    """Receive PBX notifications using HTTPS API session cookie re-use.

    The vendor documents HTTPS cookie reuse and websocket request envelopes but
    does not show a cookie-login payload. Treat subscriptions as experimental
    until confirmed on firmware, and continue polling if unavailable.
    """

    def __init__(
        self,
        api: UCMClient,
        session: aiohttp.ClientSession,
        on_event: Callable[[str, Any], None],
        on_connection: Callable[[bool], None],
    ) -> None:
        self.api = api
        self.session = session
        self.on_event = on_event
        self.on_connection = on_connection

    async def _send(
        self, ws: aiohttp.ClientWebSocketResponse, action: str, **fields: Any
    ) -> str:
        transaction = uuid.uuid4().hex
        await ws.send_json(
            {
                "type": "request",
                "message": {
                    "transactionid": transaction,
                    "action": action,
                    **fields,
                },
            }
        )
        return transaction

    def _notify(self, message: dict[str, Any]) -> None:
        if message.get("action") != "notify":
            return
        name = KNOWN_EVENTS.get(str(message.get("eventname", "")).lower())
        if name:
            self.on_event(name, message.get("eventbody"))

    async def _receive(
        self, ws: aiohttp.ClientWebSocketResponse, timeout: float
    ) -> list[dict[str, Any]]:
        frame = await ws.receive(timeout=timeout)
        if frame.type != aiohttp.WSMsgType.TEXT:
            if frame.type in (
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.CLOSING,
                aiohttp.WSMsgType.CLOSED,
                aiohttp.WSMsgType.ERROR,
            ):
                raise UCMError("PBX WebSocket closed")
            return []
        try:
            return messages(frame.json())
        except ValueError:
            return []

    async def _request(
        self, ws: aiohttp.ClientWebSocketResponse, action: str, **fields: Any
    ) -> dict:
        transaction = await self._send(ws, action, **fields)
        async with asyncio.timeout(10):
            while True:
                response = None
                for message in await self._receive(ws, 10):
                    if (
                        message.get("transactionid") == transaction
                        and "status" in message
                    ):
                        response = message
                    else:
                        self._notify(message)
                if response is not None:
                    return response

    async def _connect(self) -> None:
        cookie = await self.api.session_cookie()
        # Dedicated HTTP client uses no cookie jar and no redirect following.
        # Never include the credential in the handshake URL or headers.
        async with self.session.ws_connect(
            self.api.ws_url,
            ssl=self.api.verify_ssl,
            origin=str(self.api.url.origin()),
            max_msg_size=1024 * 1024,
            heartbeat=30,
        ) as ws:
            subscribed = 0
            # Subscribe independently; unsupported events on older firmware
            # must not prevent the other subscriptions from working.
            for event in EVENTS:
                response = await self._request(
                    ws, "subscribe", cookie=cookie, eventnames=[event]
                )
                if str(response.get("status")) == "0":
                    subscribed += 1
                elif event == "ActiveCallStatus":
                    # The vendor's example uses ActivityCallStatus, while the
                    # notification field says ActiveCallStatus.
                    alias = await self._request(
                        ws,
                        "subscribe",
                        cookie=cookie,
                        eventnames=["ActivityCallStatus"],
                    )
                    if str(alias.get("status")) == "0":
                        subscribed += 1
            if not subscribed:
                raise UCMError("PBX refused WebSocket subscriptions")
            self.on_connection(True)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + HEARTBEAT
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    response = await self._request(ws, "heartbeat", cookie=cookie)
                    if str(response.get("status")) != "0":
                        raise UCMError("PBX WebSocket heartbeat failed")
                    deadline = loop.time() + HEARTBEAT
                    continue
                try:
                    incoming = await self._receive(ws, remaining)
                except TimeoutError:
                    continue
                for message in incoming:
                    self._notify(message)

    async def run(self) -> None:
        """Reconnect with backoff while polling remains independently active."""
        delay = 15
        while True:
            try:
                await self._connect()
            except UCMAuthError:
                _LOGGER.debug("PBX push monitoring stopped; credentials rejected")
                return
            except (UCMError, aiohttp.ClientError, TimeoutError, ValueError):
                _LOGGER.debug("PBX push unavailable; continuing to poll")
            finally:
                self.on_connection(False)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 300)
