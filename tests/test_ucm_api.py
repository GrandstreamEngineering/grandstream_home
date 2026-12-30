"""Tests for the UCM HTTPS protocol with synthetic responses."""

import hashlib
from unittest.mock import AsyncMock, MagicMock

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
