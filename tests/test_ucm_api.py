"""Tests for the UCM HTTPS protocol with synthetic responses."""

import hashlib
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from custom_components.grandstream_home.ucm_api import (
    UCMAuthError,
    UCMClient,
    UCMError,
    UCMStatusError,
)


def client_with_responses(*responses):
    session = MagicMock()
    payloads = []

    def post(url, **kwargs):
        payloads.append(kwargs)
        response = MagicMock()
        response.status = 200
        response.json = AsyncMock(return_value=responses[len(payloads) - 1])
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response)
        context.__aexit__ = AsyncMock(return_value=False)
        return context

    session.post.side_effect = post
    return UCMClient(session, "192.0.2.1", 8089, "ha", "test-password"), payloads


def reply(data=None, status=0):
    return {"status": status, "response": data or {}}


def auth():
    return [reply({"challenge": "test-challenge"}), reply({"cookie": "test-session"})]


@pytest.mark.asyncio
async def test_auth_and_paginated_extension_list():
    client, payloads = client_with_responses(
        *auth(),
        reply(
            {
                "account": [
                    {"extension": "1000", "status": "Idle", "secret": "private"}
                ],
                "total_page": 2,
            }
        ),
        reply(
            {"account": [{"extension": "1001", "status": "Ringing"}], "total_page": 2}
        ),
    )
    rows = await client.accounts()
    assert rows == [
        {"extension": "1000", "status": "Idle"},
        {"extension": "1001", "status": "Ringing"},
    ]
    params = [p["json"]["request"] for p in payloads]
    assert (
        params[1]["token"]
        == hashlib.md5(
            b"test-challengetest-password", usedforsecurity=False
        ).hexdigest()
    )
    assert params[2]["cookie"] == "test-session"
    assert params[3]["page"] == "2"
    assert all(p["ssl"] and p["allow_redirects"] is False for p in payloads)


@pytest.mark.asyncio
async def test_expired_query_session_reauthenticates_once():
    client, payloads = client_with_responses(
        *auth(), reply(status=-8), *auth(), reply({"up-time": "01:00:00"})
    )
    assert await client.health() == {"up-time": "01:00:00"}
    assert [p["json"]["request"]["action"] for p in payloads] == [
        "challenge",
        "login",
        "getSystemStatus",
        "challenge",
        "login",
        "getSystemStatus",
    ]


@pytest.mark.asyncio
async def test_call_control_does_not_retry():
    client, payloads = client_with_responses(*auth(), reply(status=-8))
    with pytest.raises(UCMStatusError):
        await client.dial_extension("1000", "1001")
    assert len(payloads) == 3
    assert payloads[-1]["json"]["request"]["callee"] == "1001"


@pytest.mark.asyncio
async def test_invalid_auth_and_malformed_response():
    client, _ = client_with_responses(reply(status=-37))
    with pytest.raises(UCMAuthError):
        await client.health()
    client, _ = client_with_responses(*auth(), {"status": "invalid"})
    with pytest.raises(UCMError):
        await client.health()


@pytest.mark.asyncio
async def test_logout_keeps_shared_session():
    client, payloads = client_with_responses(
        *auth(), reply({"up-time": "01:00:00"}), reply()
    )
    await client.health()
    await client.close()
    assert payloads[-1]["json"]["request"]["action"] == "logout"
    client.session.close.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "key"),
    [
        (-37, "ucm_invalid_auth"),
        (-71, "ucm_invalid_auth"),
        (-68, "ucm_login_restricted"),
        (-70, "ucm_login_restricted"),
        (-47, "ucm_permission_denied"),
        (-19, "ucm_unsupported_action"),
        (-57, "ucm_busy"),
        (-123, "ucm_api_error"),
    ],
)
async def test_api_status_is_specific_and_does_not_expose_response(status, key):
    client, payloads = client_with_responses(
        reply({"secret": "do-not-log"}, status=status)
    )
    with pytest.raises(UCMError) as exc:
        await client.health()
    assert exc.value.error_key == key
    assert str(status) in str(exc.value)
    assert "do-not-log" not in str(exc.value)
    assert len(payloads) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "key"),
    [
        (TimeoutError("secret timeout data"), "ucm_timeout"),
        (aiohttp.ClientConnectionError("secret socket data"), "ucm_network_error"),
        (aiohttp.ClientSSLError(None, OSError("secret cert data")), "ucm_tls_error"),
        (ValueError("secret JSON body"), "ucm_invalid_response"),
    ],
)
async def test_transport_failures_are_safe(failure, key):
    session = MagicMock()
    session.post.side_effect = failure
    client = UCMClient(session, "192.0.2.1", 8089, "ha", "private-password")
    with pytest.raises(UCMError) as exc:
        await client.health()
    assert exc.value.error_key == key
    assert "secret" not in str(exc.value)
    assert "private-password" not in str(exc.value)
    assert "challenge" in str(exc.value)


@pytest.mark.asyncio
async def test_http_error_status():
    session = MagicMock()
    response = MagicMock(status=403)
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=response)
    context.__aexit__ = AsyncMock(return_value=False)
    session.post.return_value = context
    client = UCMClient(session, "192.0.2.1", 8089, "ha", "private-password")
    with pytest.raises(UCMError) as exc:
        await client.health()
    assert exc.value.error_key == "ucm_access_denied"
    assert "403" in str(exc.value)


@pytest.mark.asyncio
async def test_live_firmware_list_account_no_options_and_allowlist():
    # Synthetic values matching the observed UCM6301 1.0.35.20 field names.
    client, payloads = client_with_responses(
        *auth(),
        reply(
            {
                "account": [
                    {
                        "extension": "1000",
                        "account_type": "SIP",
                        "fullname": "  Test Office ",
                        "status": "Idle",
                        "out_of_service": "no",
                        "newmsg": "2",
                        "urgemsg": "1",
                        "oldmsg": 3,
                        "addr": "private",
                        "department_name": "private",
                        "secret": "private",
                    },
                    {
                        "extension": "1001",
                        "fullname": None,
                        "status": "Unavailable",
                        "newms": 0,
                        "urgmsg": 0,
                        "oldmsg": 0,
                    },
                    {"extension": "invalid", "status": "Idle"},
                ],
                "total_page": 1,
            }
        ),
    )
    assert await client.accounts() == [
        {
            "extension": "1000",
            "account_type": "SIP",
            "fullname": "Test Office",
            "status": "Idle",
            "out_of_service": "no",
            "newmsg": "2",
            "urgmsg": "1",
            "oldmsg": 3,
        },
        {
            "extension": "1001",
            "fullname": None,
            "status": "Unavailable",
            "newmsg": 0,
            "urgmsg": 0,
            "oldmsg": 0,
        },
    ]
    assert payloads[2]["json"]["request"] == {
        "action": "listAccount",
        "cookie": "test-session",
    }


@pytest.mark.asyncio
async def test_trunk_labels_and_descriptions_without_credentials():
    client, payloads = client_with_responses(
        *auth(),
        reply(
            {
                "voip_trunk": [
                    {
                        "trunk_index": 2,
                        "trunk_name": "Provider",
                        "trunk_type": "register",
                        "description": "Test line",
                        "host": "private",
                        "username": "private",
                        "secret": "private",
                    }
                ]
            }
        ),
        reply(
            {
                "analogtrunk": [
                    {
                        "trunk_index": 1,
                        "trunk_name": "Analog",
                        "trunkmode": "normal",
                        "chans": "1",
                        "status": "Idle",
                        "out_of_service": "no",
                        "trunk_description": "Test analog",
                        "host": "private",
                    }
                ]
            }
        ),
    )
    assert await client.trunks() == [
        {
            "trunk_index": 2,
            "trunk_name": "Provider",
            "trunk_type": "register",
            "description": "Test line",
        }
    ]
    assert await client.analog_trunks() == [
        {
            "trunk_index": 1,
            "trunk_name": "Analog",
            "trunkmode": "normal",
            "chans": "1",
            "status": "Idle",
            "out_of_service": "no",
            "trunk_description": "Test analog",
        }
    ]
    assert "options" not in payloads[2]["json"]["request"]


@pytest.mark.asyncio
async def test_incomplete_account_inventory_disallows_pruning():
    client, _ = client_with_responses(
        *auth(),
        reply(
            {
                "account": [{"extension": "1000"}, {"extension": "invalid"}],
                "total_page": 1,
            }
        ),
    )
    assert len(await client.accounts()) == 1
    assert client.accounts_inventory_complete is False
    client, _ = client_with_responses(*auth(), reply({"account": [], "total_page": 2}))
    with pytest.raises(UCMError):
        await client.accounts()
    assert client.accounts_inventory_complete is False
