"""Protocol-level tests without network traffic."""

from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from pysnmp.proto.rfc1902 import Integer32, OctetString
from pysnmp.proto.rfc1905 import NoSuchInstance

from custom_components.grandstream_home.ucm_snmp import UCMSNMPClient, UCMSNMPError
from custom_components.grandstream_home.ucm_ws import UCMWebSocket


@pytest.mark.asyncio
async def test_websocket_request_matches_transaction_and_delivers_events():
    api = MagicMock()
    received = []
    ws = MagicMock()
    ws.send_json = AsyncMock()
    ws.receive = AsyncMock()

    def frame(payload):
        item = MagicMock()
        item.type = aiohttp.WSMsgType.TEXT
        item.json.return_value = payload
        return item

    async def receive(**kwargs):
        tx = ws.send_json.call_args.args[0]["message"]["transactionid"]
        return frame(
            {
                "message": [
                    {
                        "action": "notify",
                        "eventname": "ExtensionStatus",
                        "eventbody": [{"extension": "1000", "status": "Ringing"}],
                    },
                    {"type": "response", "transactionid": tx, "status": 0},
                ]
            }
        )

    ws.receive.side_effect = receive
    client = UCMWebSocket(
        api,
        MagicMock(),
        lambda name, body: received.append((name, body)),
        lambda _: None,
    )
    res = await client._request(
        ws, "subscribe", cookie="synthetic-cookie", eventnames=["ExtensionStatus"]
    )
    assert res["status"] == 0
    assert ws.send_json.call_args.args[0]["message"]["action"] == "subscribe"
    assert received[0][0] == "ExtensionStatus"


@pytest.mark.asyncio
async def test_snmp_skip_missing_oid():
    with (
        patch("custom_components.grandstream_home.ucm_snmp.SnmpEngine"),
        patch(
            "custom_components.grandstream_home.ucm_snmp.UdpTransportTarget.create",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.grandstream_home.ucm_snmp.get_cmd",
            new_callable=AsyncMock,
        ) as get,
    ):
        client = UCMSNMPClient(
            "192.0.2.1", 161, "synthetic", "synthetic-auth", "synthetic-priv"
        )
        get.return_value = (
            None,
            0,
            0,
            [
                ("1.3.6.1.4.1.12581.2.2.7.0", OctetString("25%")),
                ("1.3.6.1.4.1.12581.2.2.9.0", Integer32(2)),
                ("1.3.6.1.4.1.12581.2.2.8.0", NoSuchInstance()),
            ],
        )
        assert await client.metrics() == {
            "memory_usage": "25%",
            "concurrent_calls": "2",
        }
        get.return_value = ("failed", 0, 0, [])
        with pytest.raises(UCMSNMPError):
            await client.metrics()


@pytest.mark.asyncio
async def test_snmp_trunk_table_joins_name_and_status():
    with (
        patch("custom_components.grandstream_home.ucm_snmp.SnmpEngine"),
        patch(
            "custom_components.grandstream_home.ucm_snmp.UdpTransportTarget.create",
            new_callable=AsyncMock,
        ),
        patch("custom_components.grandstream_home.ucm_snmp.walk_cmd") as walk,
    ):

        async def names():
            yield (
                None,
                0,
                0,
                [("1.3.6.1.4.1.12581.2.5.1.1.2.0", OctetString("Provider"))],
            )

        async def states():
            yield (
                None,
                0,
                0,
                [("1.3.6.1.4.1.12581.2.5.1.1.4.0", OctetString("Registered"))],
            )

        walk.side_effect = [names(), states()]
        client = UCMSNMPClient(
            "192.0.2.1", 161, "synthetic", "synthetic-auth", "synthetic-priv"
        )
        assert await client.trunk_states() == {"Provider": "Registered"}
