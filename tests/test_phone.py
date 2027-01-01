"""Synthetic handset tests; no household data or network requests."""

import hashlib
import json
import ssl
from http.cookies import SimpleCookie
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import frame
from pytest_homeassistant.common import MockConfigEntry, async_test_home_assistant

from custom_components.grandstream_home.config_flow import GrandstreamConfigFlow
from custom_components.grandstream_home.const import DOMAIN
from custom_components.grandstream_home.phone import (
    CONF_MANAGED_ACCOUNTS,
    PhoneCoordinator,
    find_pbx,
    safe_accounts,
    settings_for,
)
from custom_components.grandstream_home.phone_api import (
    CannotConnect,
    GrandstreamClient,
    HandsetCertificateError,
    HandsetFingerprintMismatch,
    HandsetTLSError,
    InvalidAuth,
    LoginInfo,
    PermissionDenied,
    WriteRejected,
    legacy_storage_percent,
    legacy_uptime,
)
from custom_components.grandstream_home.phone_entities import (
    phone_binary_sensors,
    phone_controls,
    phone_sensors,
)
from custom_components.grandstream_home.phone_gxv import (
    GXVClient,
    gxv_secret,
    native_network_metrics,
    native_system_metrics,
    uptime_seconds,
)
from custom_components.grandstream_home.phone_inventory import (
    account_ownership,
    normalize_inventory,
    phone_ip,
    phone_unique_id,
)
from custom_components.grandstream_home.ucm_api import UCMClient, UCMError
from custom_components.grandstream_home.utils import encrypt_password

MAC = "000B82123456"
PHONE = "192.0.2.9"
PBX = "192.0.2.6"
UID = phone_unique_id(MAC)
ROW = {
    "mac": "00:0B:82:12:34:56",
    "ip": PHONE,
    "model": "WP826",
    "firmware": "1.0.3.40",
}
ACCOUNTS = [
    {"id": 1, "sip_id": "1005", "sip_server": PBX, "reg": 1},
    {"id": 2, "sip_id": "21", "sip_server": "192.0.2.8", "reg": 0},
]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("20 day(s)", (1728000, "day")),
        (" 4:48", (17280, "minute")),
        ("0:00", (0, "minute")),
        ("24:00", None),
        ("4:60", None),
        ("invalid", None),
        (None, None),
    ],
)
def test_legacy_uptime_physical_formats(raw, expected):
    assert legacy_uptime(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1%", 1),
        ("0%", 0),
        ("100%", 100),
        ("101%", None),
        ("0.01", None),
        (1, None),
        ("1 GB", None),
        (None, None),
    ],
)
def test_legacy_storage_physical_format(raw, expected):
    assert legacy_storage_percent(raw) == expected


@pytest.mark.asyncio
async def test_legacy_health_routes_only_and_shape():
    session, calls = session_responses(
        *auth_response(),
        {"date": "fixture", "time": "fixture", "uptime": "4:48"},
        {"response": "success", "result": "1%"},
        {"result": "normal"},
        cookies_by_index={1: {"session-role": "role", "session-identity": "identity"}},
    )
    client = GrandstreamClient(session, PHONE, "user", "dummy", legacy_status=True)
    await client.async_login()
    assert await client.async_get_legacy_uptime() == (17280, "minute")
    assert await client.async_get_legacy_storage() == 1
    assert await client.async_get_legacy_database() == "normal"
    assert [c[0] for c in calls[2:]] == [
        ("GET", f"https://{PHONE}/cgi-bin/api-get_time"),
        ("GET", f"https://{PHONE}/cgi-bin/api-get_user_space_info"),
        ("GET", f"https://{PHONE}/cgi-bin/api-get_database_status"),
    ]


def test_inventory_is_projected_and_conflicts_rejected():
    assert normalize_inventory([{**ROW, "password": "secret"}]) == [{**ROW, "mac": MAC}]
    assert normalize_inventory([ROW, {**ROW, "ip": "192.0.2.10"}]) == []
    assert normalize_inventory([ROW, {**ROW, "mac": "000B82123457"}]) == []
    assert (
        normalize_inventory(
            [{**ROW, "model": "GDS3710"}, {**ROW, "ip": "https://evil.example"}]
        )
        == []
    )
    assert phone_ip("127.0.0.1") is None
    assert phone_ip("8.8.8.8") is None


@pytest.mark.asyncio
async def test_ip_inventory_paged_no_write():
    client = UCMClient(MagicMock(), PBX, 8089, "tester", "fake")
    client._query = AsyncMock(
        side_effect=[
            {"zero_config": [ROW], "total_page": 2},
            {
                "zero_config": [
                    {"mac": "000B82123457", "ip": "192.0.2.10", "model": "GXV3470"}
                ],
                "total_page": 2,
            },
        ]
    )
    rows = await client.zero_config_phones()
    assert [r["model"] for r in rows] == ["WP826", "GXV3470"]
    assert client._query.await_args_list[0].args == ("listZeroConfig",)
    assert client._query.await_args_list[0].kwargs == {}
    assert client._query.await_args_list[1].kwargs == {"page": "2"}
    client._query = AsyncMock(return_value={"unrelated": "x"})
    with pytest.raises(UCMError):
        await client.zero_config_phones()


def test_accounts_ownership_exact_server_and_extension():
    assert account_ownership(ACCOUNTS, PBX, {"1005", "21"}) == {1}
    assert account_ownership(
        [{"id": 1, "sip_id": "1005", "sip_server": PBX + ":5060"}], PBX, {"1005"}
    ) == {1}
    assert (
        account_ownership(
            [{"id": 1, "sip_id": "1005", "sip_server": PBX + "/other"}], PBX, {"1005"}
        )
        == set()
    )
    assert safe_accounts(
        [*ACCOUNTS, {"id": 3, "sip_id": "", "password": "private"}]
    ) == [
        {"id": 1, "sip_id": "1005", "sip_server": PBX, "reg": True},
        {"id": 2, "sip_id": "21", "sip_server": "192.0.2.8", "reg": False},
    ]


def session_responses(*data, cookies_by_index=None):
    session = MagicMock()
    calls = []

    def request(*args, **kw):
        calls.append((args, kw))
        response = MagicMock()
        row = data[len(calls) - 1]
        response.status = row[0] if isinstance(row, tuple) else 200
        response.json = AsyncMock(
            return_value=row[1] if isinstance(row, tuple) else row
        )
        response.read = AsyncMock(return_value=b"ok")
        response.cookies = SimpleCookie(
            (cookies_by_index or {}).get(len(calls) - 1, {})
        )
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=response)
        ctx.__aexit__ = AsyncMock(return_value=False)
        return ctx

    session.request.side_effect = request
    session.get.side_effect = request
    return session, calls


def auth_response(mac=MAC):
    return (
        {"response": "success", "body": "nonce"},
        {
            "response": "success",
            "body": {
                "sid": "synthetic",
                "mac": mac,
                "ver": "1.0.3.40",
                "role": "user",
                "defaultAuth": False,
            },
        },
    )


@pytest.mark.asyncio
async def test_web_api_verified_transport_and_no_wrong_mac_retries():
    session, calls = session_responses(*auth_response("000B82123457"))
    client = GrandstreamClient(session, PHONE, "user", "dummy", expected_mac=MAC)
    with pytest.raises(InvalidAuth):
        await client.async_login()
    assert len(calls) == 2
    assert all(c[1]["ssl"] is True and c[1]["allow_redirects"] is False for c in calls)
    assert calls[1][1]["data"]["password"] == hashlib.sha256(b"dummynonce").hexdigest()


@pytest.mark.asyncio
async def test_wp825_legacy_form_account_read_and_no_settings():
    session, calls = session_responses(
        *auth_response(),
        {"response": "success", "body": ACCOUNTS},
        {"response": "success", "body": "available"},
        {"response": "success", "body": "ok"},
        cookies_by_index={
            1: {
                "session-role": "role-token",
                "session-identity": "identity-token",
                "unrelated": "ignored",
            }
        },
    )
    client = GrandstreamClient(
        session, PHONE, "user", "dummy", expected_mac=MAC, legacy_status=True
    )
    await client.async_login()
    assert await client.async_get_accounts() == ACCOUNTS
    assert calls[2][0] == ("POST", f"https://{PHONE}/cgi-bin/api-get_accounts")
    assert calls[2][1]["data"] == {"registered": "true", "sid": "synthetic"}
    assert calls[2][1]["headers"]["Cookie"] == (
        "session-role=role-token; session-identity=identity-token; sid=synthetic"
    )
    assert "Cookie" not in calls[0][1]["headers"]
    assert "Cookie" not in calls[1][1]["headers"]
    assert await client.async_get_phone_status() == "available"
    with pytest.raises(CannotConnect):
        await client.async_get_values(["334"])
    with pytest.raises(PermissionDenied):
        await client.async_set_values({"334": "40"})
    assert len(calls) == 4
    await client.async_logout()
    assert calls[4][1]["data"] == {"sid": "synthetic"}
    assert not client._legacy_cookies


@pytest.mark.asyncio
async def test_wp825_missing_session_cookies_fails_before_reads():
    session, calls = session_responses(
        *auth_response(), cookies_by_index={1: {"session-role": "role-token"}}
    )
    client = GrandstreamClient(session, PHONE, "user", "dummy", legacy_status=True)
    with pytest.raises(CannotConnect, match="both session cookies"):
        await client.async_login()
    assert len(calls) == 2
    assert not client._legacy_cookies


@pytest.mark.asyncio
async def test_wp825_relogin_replaces_cookies_and_never_sends_old_to_challenge():
    session, calls = session_responses(
        *auth_response(),
        (401, {}),
        *auth_response(),
        {"response": "success", "body": ACCOUNTS},
        cookies_by_index={
            1: {"session-role": "old-role", "session-identity": "old-ID"},
            4: {"session-role": "new-role", "session-identity": "new-ID"},
        },
    )
    client = GrandstreamClient(session, PHONE, "admin", "dummy", legacy_status=True)
    await client.async_login()
    assert await client.async_get_accounts() == ACCOUNTS
    assert "old-ID" in calls[2][1]["headers"]["Cookie"]
    assert "Cookie" not in calls[3][1]["headers"]
    assert "Cookie" not in calls[4][1]["headers"]
    assert "new-ID" in calls[5][1]["headers"]["Cookie"]
    assert "old-ID" not in calls[5][1]["headers"]["Cookie"]


@pytest.mark.asyncio
async def test_wp826_account_read_remains_get():
    session, calls = session_responses(
        *auth_response(), {"response": "success", "body": ACCOUNTS}
    )
    client = GrandstreamClient(session, PHONE, "user", "dummy")
    await client.async_login()
    assert await client.async_get_accounts() == ACCOUNTS
    assert calls[2][0] == ("GET", f"https://{PHONE}/cgi-bin/api-get_accounts")
    assert "data" not in calls[2][1]


@pytest.mark.asyncio
async def test_write_readback_and_no_replay():
    session, calls = session_responses(
        *auth_response(),
        {"response": "success"},
        {"configs": [{"pvalue": "334", "value": "40", "alias": "brightness"}]},
    )
    client = GrandstreamClient(session, PHONE, "user", "dummy", expected_mac=MAC)
    await client.async_login()
    with pytest.raises(WriteRejected):
        await client.async_set_values({"334": "50"})
    assert len([c for c in calls if c[0][0] == "PUT"]) == 1
    session, calls = session_responses(*auth_response(), (401, {}))
    client = GrandstreamClient(session, PHONE, "user", "dummy", expected_mac=MAC)
    await client.async_login()
    with pytest.raises(CannotConnect):
        await client.async_set_values({"334": "50"})
    assert len(calls) == 3


def test_gxv_network_metrics_use_real_dbm_and_redact_identifiers():
    assert native_network_metrics(
        {
            "ethstatus": "0",
            "wifistatus": "1",
            "mac": "00:00:00:00:00:01",
            "wifi": {
                "sq": "-61",
                "bandwidth": "80",
                "frequency": "5745",
                "channel": "149",
                "ssid": "private",
                "bssid": "00:00:00:00:00:02",
            },
        }
    ) == {
        "network_connection": "Wi-Fi",
        "wifi_rssi": -61,
        "wifi_details": {
            "channel": 149,
            "frequency_mhz": 5745,
            "channel_width_mhz": 80,
        },
    }
    assert native_network_metrics(
        {"ethstatus": "1", "wifistatus": "0", "wifi": {"sq": "-61"}}
    ) == {"network_connection": "Ethernet"}
    assert native_network_metrics(
        {"ethstatus": "0", "wifistatus": "1", "wifi": {"sq": "0"}}
    ) == {"network_connection": "Wi-Fi"}
    assert native_network_metrics({"wifi": {"sq": "-61"}}) == {}
    assert native_network_metrics(None) == {}
    assert native_system_metrics(
        {
            "boot_rev": "1.0.5.33",
            "kernel_rev": "1.0.5.47",
            "security_version": "GS007.001.007",
            "dev_sn": "private",
        }
    ) == {
        "boot_version": "1.0.5.33",
        "kernel_version": "1.0.5.47",
        "security_version": "GS007.001.007",
    }


@pytest.mark.asyncio
async def test_gxv_native_login_exact_payload_and_token_reuse():
    basic = {
        "statusCode": 200,
        "data": {"product": "GXV3470", "mac": "00:0B:82:12:34:56"},
    }
    nonce = {"statusCode": 200, "data": {"nonce": "0" * 32, "rand": "1234567890abcdef"}}
    login = (
        201,
        {
            "statusCode": 200,
            "data": {"token": "synthetic.jwt.token.fixture", "needChange": 0},
        },
    )
    network = {
        "statusCode": 200,
        "data": {"ethstatus": "0", "wifistatus": "1", "wifi": {"sq": "-61"}},
    }
    system = {"statusCode": 200, "data": {"boot_rev": "1.0.5.33"}}
    native, calls = session_responses(
        basic, nonce, login, network, system, network, system, (401, {})
    )
    external, external_calls = session_responses()
    client = GXVClient(
        external,
        PHONE,
        "gmiadmin",
        "dummy",
        verify_ssl=True,
        expected_mac=MAC,
        native_session=native,
    )
    client.authenticated = True
    assert await client.async_get_native_health() == {
        "network_connection": "Wi-Fi",
        "wifi_rssi": -61,
        "wifi_details": {},
        "boot_version": "1.0.5.33",
    }
    assert len(calls) == 5
    data = json.loads(calls[2][1]["data"])
    assert type(data["isWakeup"]) is int and data["isWakeup"] == 0
    assert len(calls[2][1]["data"]) == 111
    assert data["password"] == gxv_secret(
        "admin",
        "dummy",
        nonce["data"]["nonce"],
        nonce["data"]["rand"],
        basic["data"]["mac"],
    )
    assert all(c[1]["allow_redirects"] is False and c[1]["ssl"] is True for c in calls)
    assert "Authorization" not in calls[2][1]["headers"]
    assert (
        calls[3][1]["headers"]["Authorization"] == "Bearer synthetic.jwt.token.fixture"
    )
    await client.async_get_native_health()
    assert len(calls) == 7
    assert await client.async_get_native_health() == {}
    assert await client.async_get_native_health() == {}
    assert len(calls) == 8
    assert not external_calls and client.authenticated
    with pytest.raises(ValueError):
        await client._native_request("POST", "/api/wifi/switch")


@pytest.mark.asyncio
async def test_gxv_native_rejected_login_never_retried_or_external_affected():
    native, calls = session_responses(
        {"statusCode": 200, "data": {"product": "GXV3470", "mac": "00:0B:82:12:34:56"}},
        {"statusCode": 200, "data": {"nonce": "0" * 32, "rand": "1234567890abcdef"}},
        (400, {}),
    )
    client = GXVClient(
        MagicMock(),
        PHONE,
        "gmiadmin",
        "dummy",
        verify_ssl=True,
        expected_mac=MAC,
        native_session=native,
    )
    client.authenticated = True
    assert await client.async_get_native_health() == {}
    assert await client.async_get_native_health() == {}
    assert len(calls) == 3 and client.authenticated


@pytest.mark.asyncio
async def test_gxv_native_identity_mismatch_or_restricted_role_no_login():
    native, calls = session_responses(
        {"statusCode": 200, "data": {"product": "GXV3470", "mac": "00:0B:82:12:34:57"}}
    )
    client = GXVClient(
        MagicMock(),
        PHONE,
        "gmiadmin",
        "dummy",
        verify_ssl=True,
        expected_mac=MAC,
        native_session=native,
    )
    client.authenticated = True
    assert await client.async_get_native_health() == {}
    assert len(calls) == 1
    client = GXVClient(
        MagicMock(),
        PHONE,
        "user",
        "dummy",
        verify_ssl=True,
        expected_mac=MAC,
        native_session=native,
    )
    client.authenticated = True
    assert await client.async_get_native_health() == {}
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_gxv_documented_api_no_provisioning():
    challenge = {"mac": "00:0B:82:12:34:56", "realm": "fixture", "rand": "00112233"}
    session, calls = session_responses(
        challenge,
        {},
        {
            "response": "success",
            "body": {"68": "1.0.5.47", "vendor_name": "Grandstream"},
        },
        {"result": "success", "body": ACCOUNTS},
        {"uptime": "0 day, 4 hours, 51 minutes, 6 seconds"},
    )
    client = GXVClient(
        session, PHONE, "gmiadmin", "dummy", verify_ssl=True, expected_mac=MAC
    )
    info = await client.async_login()
    assert info.firmware == "1.0.5.47"
    assert await client.async_get_uptime() == 17466
    expected = gxv_secret(
        "gmiadmin", "dummy", challenge["realm"], challenge["rand"], challenge["mac"]
    )
    assert calls[1][1]["params"] == {"Username": "gmiadmin", "Secret": expected}
    assert all(c[1]["allow_redirects"] is False for c in calls)
    assert uptime_seconds("1 day, 25 hours, 0 minutes, 0 seconds") is None
    with pytest.raises(ValueError):
        await client._get("api-sys_operation")
    session, calls = session_responses({**challenge, "mac": "00:0B:82:12:34:57"})
    client = GXVClient(
        session, PHONE, "gmiadmin", "dummy", verify_ssl=True, expected_mac=MAC
    )
    with pytest.raises(InvalidAuth):
        await client.async_login()
    assert len(calls) == 1


@pytest.fixture
async def local_hass(tmp_path):
    async with async_test_home_assistant(config_dir=str(tmp_path)) as hass:
        frame.async_setup(hass)
        yield hass


def mock_pbx(hass):
    e = MockConfigEntry(
        domain=DOMAIN,
        title="Test PBX",
        unique_id="ucm_test",
        data={"device_type": "UCM", "host": PBX},
    )
    e.add_to_hass(hass)
    e.runtime_data = {
        "ucm": SimpleNamespace(
            last_update_success=True,
            data={
                "accounts": {"1005": {}, "21": {}},
                "phone_inventory": normalize_inventory([ROW]),
            },
        )
    }
    return e


def phone_entry(hass, *, control=True, pbx=None, model="WP826"):
    data = {
        "device_type": "PHONE",
        "host": PHONE,
        "phone_mac": MAC,
        "product_model": model,
        "username": "user",
        "password": encrypt_password("dummy", UID),
        "phone_control": control,
    }
    if pbx:
        data["phone_pbx_id"] = pbx.entry_id
        data[CONF_MANAGED_ACCOUNTS] = [
            {"id": 1, "sip_id": "1005", "sip_server": PBX, "pbx_host": PBX}
        ]
    e = MockConfigEntry(
        domain=DOMAIN, title="Synthetic handset", unique_id=UID, data=data
    )
    e.add_to_hass(hass)
    return e


def fake_handset():
    api = AsyncMock()
    api.host = PHONE
    api.login_info = LoginInfo(MAC, "1.0.3.40", "user", False)
    api.async_login.return_value = api.login_info
    api.async_get_accounts.return_value = ACCOUNTS
    api.async_get_values.return_value = {"334": "40", "8352": "5", ":unread_vm_2": "2"}
    api.async_get_line_status.return_value = [{"state": "idle", "number": "private"}]
    api.async_get_phone_status.return_value = "available"
    api.async_get_legacy_uptime.return_value = (1728000, "day")
    api.async_get_legacy_storage.return_value = 1
    api.async_get_legacy_database.return_value = "normal"
    api.health_info = {
        "hardware_revision": "V1.2A",
        "android_version": "14",
        "cpe_version": "1.0.5.27",
    }
    api.async_get_native_health.return_value = {
        "network_connection": "Wi-Fi",
        "wifi_rssi": -61,
        "wifi_details": {"channel": 149},
        "boot_version": "1.0.5.33",
    }
    api.async_get_wifi_status.return_value = {
        "signal": 3,
        "connected": True,
        "ssid": "private",
    }
    return api


@pytest.mark.asyncio
async def test_handset_diagnostics_no_redundant_connection_label(local_hass):
    entry = phone_entry(local_hass, model="GXV3470")
    api = fake_handset()
    with patch("custom_components.grandstream_home.phone.GXVClient", return_value=api):
        coordinator = PhoneCoordinator(local_hass, entry, AsyncMock())
        connected = next(
            e for e in phone_binary_sensors(coordinator) if e.key == "connected"
        )
        uptime = next(e for e in phone_sensors(coordinator) if e.key == "uptime")
        assert connected.name == "Handset API"
        assert connected.unique_id == f"{entry.unique_id}_connected"
        assert uptime.suggested_display_precision == 0
        assert uptime.unique_id == f"{entry.unique_id}_uptime"
        assert not any(e.key == "wifi_rssi" for e in phone_sensors(coordinator))
        coordinator.data = native_network_metrics(
            {
                "ethstatus": "0",
                "wifistatus": "1",
                "wifi": {
                    "sq": "-61",
                    "channel": "149",
                    "frequency": "5745",
                    "bandwidth": "80",
                },
            }
        )
        metrics = {e.key: e for e in phone_sensors(coordinator)}
        assert metrics["wifi_rssi"].native_value == -61
        assert metrics["wifi_rssi"].native_unit_of_measurement == "dBm"
        assert metrics["wifi_rssi"].extra_state_attributes == {
            "channel": 149,
            "frequency_mhz": 5745,
            "channel_width_mhz": 80,
        }
        assert metrics["network_connection"].native_value == "Wi-Fi"
        assert not any(e.key == "battery" for e in metrics.values())


@pytest.mark.asyncio
async def test_mixed_pbx_enrollment_preserves_non_pbx_entities(
    local_hass: HomeAssistant,
):
    pbx = mock_pbx(local_hass)
    assert find_pbx(local_hass, MAC, PHONE, safe_accounts(ACCOUNTS)) == (
        pbx.entry_id,
        {1},
    )
    entry = phone_entry(local_hass, pbx=pbx)
    session = AsyncMock()
    api = fake_handset()
    with (
        patch(
            "custom_components.grandstream_home.phone.GrandstreamClient",
            return_value=api,
        ),
        patch(
            "custom_components.grandstream_home.phone.async_get_model_info",
            return_value={"model": "WP826"},
        ),
    ):
        coordinator = PhoneCoordinator(local_hass, entry, session)
        await coordinator._async_setup()
        coordinator.data = await coordinator._async_update_data()
        assert coordinator.managed_slots == {1}
        names = [
            e.name
            for e in phone_sensors(coordinator) + phone_binary_sensors(coordinator)
        ]
        assert (
            "Account 1 unread voicemail" not in names
            and "Account 1 SIP registered" not in names
        )
        assert (
            "Account 2 unread voicemail" in names
            and "Account 2 SIP registered" in names
        )
        assert "Wi-Fi signal" in names and "Call state" in names
        assert "private" not in repr(coordinator.data)
        assert len(phone_controls(coordinator, "number")) == 2
        await coordinator.write("334", "50")
        api.async_set_values.assert_awaited_once_with({"334": "50"})
        with pytest.raises(HomeAssistantError):
            await coordinator.write("2", "bad")
        await coordinator.close()
        session.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_unknown_model_poll_only_and_auth_stop(local_hass):
    entry = phone_entry(local_hass, model="WP825")
    api = fake_handset()
    session = AsyncMock()
    with (
        patch(
            "custom_components.grandstream_home.phone.GrandstreamClient",
            return_value=api,
        ),
        patch(
            "custom_components.grandstream_home.phone.async_get_model_info",
            return_value={"model": "WP825"},
        ),
    ):
        coordinator = PhoneCoordinator(local_hass, entry, session)
        await coordinator._async_setup()
        coordinator.data = await coordinator._async_update_data()
        assert settings_for("WP825") == {} and not coordinator.control
        assert not phone_controls(coordinator, "number")
        assert coordinator.legacy_status
        api.async_get_values.assert_not_called()
        api.async_get_wifi_status.assert_not_called()
        api.async_get_battery_status.assert_not_called()
        assert not any("voicemail" in e.name for e in phone_sensors(coordinator))
        sensors = {e.key: e for e in phone_sensors(coordinator)}
        assert sensors["uptime"].native_value == 1728000
        assert sensors["uptime"].extra_state_attributes == {"reported_precision": "day"}
        assert sensors["user_space_used"].native_value == 1
        assert sensors["database_status"].native_value == "normal"
        assert sensors["api_response_ms"].native_value >= 0
        await coordinator._async_update_data()
        api.async_get_legacy_uptime.assert_awaited_once()
        api.async_get_legacy_storage.assert_awaited_once()
        api.async_get_legacy_database.assert_awaited_once()
        api.async_get_accounts.side_effect = InvalidAuth("denied")
        with pytest.raises(ConfigEntryAuthFailed):
            await coordinator._async_update_data()
        n = api.async_get_accounts.await_count
        with pytest.raises(ConfigEntryAuthFailed):
            await coordinator._async_update_data()
        assert api.async_get_accounts.await_count == n
        await coordinator.close()


@pytest.mark.asyncio
async def test_discovery_flow_does_not_contact_phones(local_hass):
    flow = GrandstreamConfigFlow()
    flow.hass = local_hass
    flow.context = {"source": "integration_discovery"}
    with patch(
        "custom_components.grandstream_home.phone_config.async_create_clientsession"
    ) as session:
        result = await flow.async_step_integration_discovery({**ROW, "mac": MAC})
        assert (
            result["type"] == FlowResultType.FORM and result["step_id"] == "phone_auth"
        )
        assert flow.unique_id == UID
        session.assert_not_called()


@pytest.mark.asyncio
async def test_manual_phone_flow_enrolls_safe_credentials_and_control(local_hass):
    flow = GrandstreamConfigFlow()
    flow.hass = local_hass
    flow.context = {"source": "user"}
    result = await flow.async_step_user(
        {"host": PHONE, "device_type": "PHONE", "name": "Test handset"}
    )
    assert result["step_id"] == "phone_auth"
    from homeassistant.helpers.selector import BooleanSelector

    fields = {str(key): val for key, val in result["data_schema"].schema.items()}
    assert isinstance(fields["verify_ssl"], BooleanSelector)
    assert isinstance(fields["phone_control"], BooleanSelector)
    api = fake_handset()
    session = AsyncMock()
    with (
        patch(
            "custom_components.grandstream_home.phone_config.async_create_clientsession",
            return_value=session,
        ),
        patch(
            "custom_components.grandstream_home.phone_config.GrandstreamClient",
            return_value=api,
        ),
        patch(
            "custom_components.grandstream_home.phone_config.async_get_model_info",
            return_value={"model": "WP826", "vendor_name": "Grandstream"},
        ),
    ):
        result = await flow.async_step_phone_auth(
            {
                "host": PHONE,
                "username": "user",
                "password": "dummy",
                "verify_ssl": True,
                "phone_control": True,
            }
        )
        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert result["data"]["phone_mac"] == MAC and result["data"]["phone_control"]
        assert result["data"]["password"] != "dummy"
        assert not api.async_set_values.called
        session.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model_definition", "discovered_model", "login_mac", "enable_control", "error"),
    [
        ({"model": "WP825", "defines": {}}, "WP825", MAC, False, None),
        (
            {"model": "WP825", "defines": {}},
            "WP825",
            "000B82123457",
            False,
            "phone_wrong_device",
        ),
        (
            {"model": "WP825", "defines": {}},
            "WP825",
            MAC,
            True,
            "phone_unverified_control",
        ),
        (
            {"model": "WP825", "vendor_name": "Other vendor"},
            "WP825",
            MAC,
            False,
            "phone_unsupported",
        ),
        ({"model": "WP825", "defines": {}}, "WP826", MAC, False, "phone_unsupported"),
        ({"model": "WP825", "defines": {}}, None, MAC, False, "phone_unsupported"),
        ({"model": "WP826", "defines": {}}, "WP826", MAC, False, "phone_unsupported"),
    ],
)
async def test_wp825_missing_vendor_requires_discovered_identity(
    local_hass, model_definition, discovered_model, login_mac, enable_control, error
):
    """A known WP825 may omit vendor_name but must authenticate the exact MAC."""
    flow = GrandstreamConfigFlow()
    flow.hass = local_hass
    if discovered_model:
        flow.context = {"source": "integration_discovery"}
        result = await flow.async_step_integration_discovery(
            {**ROW, "model": discovered_model}
        )
    else:
        flow.context = {"source": "user"}
        result = await flow.async_step_user(
            {"host": PHONE, "device_type": "PHONE", "name": "Test handset"}
        )
    assert result["step_id"] == "phone_auth"
    api, session = fake_handset(), AsyncMock()
    api.async_login.return_value = LoginInfo(login_mac, "1.0.3.40", "user", False)
    with (
        patch(
            "custom_components.grandstream_home.phone_config.async_create_clientsession",
            return_value=session,
        ),
        patch(
            "custom_components.grandstream_home.phone_config.GrandstreamClient",
            return_value=api,
        ),
        patch(
            "custom_components.grandstream_home.phone_config.async_get_model_info",
            return_value=model_definition,
        ),
    ):
        result = await flow.async_step_phone_auth(
            {
                "host": PHONE,
                "username": "user",
                "password": "dummy",
                "verify_ssl": True,
                "phone_control": enable_control,
            }
        )
        if error:
            assert result["type"] == FlowResultType.FORM
            assert result["errors"]["base"] == error
            if error == "phone_wrong_device":
                api.async_login.assert_awaited_once()
            else:
                api.async_login.assert_not_awaited()
        else:
            assert result["type"] == FlowResultType.CREATE_ENTRY
            assert result["data"]["phone_mac"] == MAC
            assert not result["data"]["phone_control"]
            assert result["data"]["username"] == "user"
            api.async_login.assert_awaited_once()
            api.async_get_values.assert_not_called()
        api.async_set_values.assert_not_called()
        session.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_gxv_discovered_flow_enrolls_only_readonly(local_hass):
    from custom_components.grandstream_home.phone_gxv import GXV_MODELS

    flow = GrandstreamConfigFlow()
    flow.hass = local_hass
    flow.context = {"source": "integration_discovery"}
    assert "GXV3470" in GXV_MODELS
    result = await flow.async_step_integration_discovery({**ROW, "model": "GXV3470"})
    assert result["step_id"] == "phone_auth"
    from homeassistant.helpers.selector import BooleanSelector

    fields = {str(key): val for key, val in result["data_schema"].schema.items()}
    assert isinstance(fields["verify_ssl"], BooleanSelector)
    assert "phone_control" not in fields
    api = fake_handset()
    api.async_get_uptime.return_value = 234
    session = AsyncMock()
    with (
        patch(
            "custom_components.grandstream_home.phone_config.async_create_clientsession",
            return_value=session,
        ),
        patch(
            "custom_components.grandstream_home.phone_config.GXVClient",
            return_value=api,
        ),
    ):
        result = await flow.async_step_phone_auth(
            {
                "host": PHONE,
                "username": "gmiadmin",
                "password": "dummy",
                "verify_ssl": True,
                "phone_control": True,
            }
        )
        assert result["errors"]["base"] == "phone_unverified_control"
        api.async_login.assert_not_awaited()
        result = await flow.async_step_phone_auth(
            {
                "host": PHONE,
                "username": "gmiadmin",
                "password": "dummy",
                "verify_ssl": True,
                "phone_control": False,
            }
        )
        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert (
            result["data"]["product_model"] == "GXV3470"
            and not result["data"]["phone_control"]
        )
        api.async_get_uptime.assert_awaited_once()
        assert not api.async_set_values.called


@pytest.mark.asyncio
async def test_gxv_restricted_api_rejection_does_not_escalate(local_hass):
    flow = GrandstreamConfigFlow()
    flow.hass = local_hass
    flow.context = {"source": "integration_discovery"}
    await flow.async_step_integration_discovery({**ROW, "model": "GXV3470"})
    api = fake_handset()
    api.async_login.side_effect = InvalidAuth("Rejected by API")
    session = AsyncMock()
    with (
        patch(
            "custom_components.grandstream_home.phone_config.async_create_clientsession",
            return_value=session,
        ),
        patch(
            "custom_components.grandstream_home.phone_config.GXVClient",
            return_value=api,
        ) as client,
    ):
        result = await flow.async_step_phone_auth(
            {
                "host": PHONE,
                "username": "user",
                "password": "dummy",
                "verify_ssl": True,
            }
        )
        assert result["errors"]["base"] == "phone_gxv_invalid_auth"
        client.assert_called_once()
        assert client.call_args.args[2] == "user"
        api.async_login.assert_awaited_once()
        fields = {str(key): key for key in result["data_schema"].schema}
        assert fields["username"].default() == "user"
        assert not api.async_set_values.called


TLS_ERRORS = [
    (
        aiohttp.ClientConnectorCertificateError(
            None, ssl.SSLCertVerificationError("untrusted certificate")
        ),
        HandsetCertificateError,
        "phone_certificate_untrusted",
    ),
    (
        aiohttp.ServerFingerprintMismatch(b"a" * 32, b"b" * 32, PHONE, 443),
        HandsetFingerprintMismatch,
        "phone_certificate_mismatch",
    ),
    (
        aiohttp.ClientSSLError(None, ssl.SSLError("handshake failed")),
        HandsetTLSError,
        "phone_tls_handshake",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("transport_error,expected,error_key", TLS_ERRORS)
@pytest.mark.parametrize("model", ["GXV3470", "WP825"])
async def test_tls_failure_has_specific_form_error(
    local_hass, transport_error, expected, error_key, model
):
    flow = GrandstreamConfigFlow()
    flow.hass = local_hass
    flow.context = {"source": "integration_discovery"}
    await flow.async_step_integration_discovery({**ROW, "model": model})
    session = MagicMock()
    session.close = AsyncMock()
    session.get.side_effect = transport_error
    with patch(
        "custom_components.grandstream_home.phone_config.async_create_clientsession",
        return_value=session,
    ):
        result = await flow.async_step_phone_auth(
            {
                "host": PHONE,
                "username": "gmiadmin" if model == "GXV3470" else "user",
                "password": "dummy",
                "verify_ssl": True,
                "phone_fingerprint": "61" * 32
                if expected is HandsetFingerprintMismatch
                else "",
            }
        )
    assert result["errors"]["base"] == error_key
    session.get.assert_called_once()
    policy = session.get.call_args.kwargs["ssl"]
    if expected is HandsetFingerprintMismatch:
        assert isinstance(policy, aiohttp.Fingerprint)
        assert policy.fingerprint == b"a" * 32
    else:
        assert policy is True
    session.request.assert_not_called()
    session.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("transport_error,expected,error_key", TLS_ERRORS)
async def test_wp_login_tls_failure_stops_without_downgrade(
    transport_error, expected, error_key
):
    session = MagicMock()
    session.request.side_effect = transport_error
    client = GrandstreamClient(session, PHONE, "user", "dummy", verify_ssl=True)
    with pytest.raises(expected):
        await client.async_login()
    session.request.assert_called_once()
    assert session.request.call_args.kwargs["ssl"] is True


@pytest.mark.asyncio
async def test_full_handset_lifecycle_no_gds_path(local_hass):
    from homeassistant.config_entries import ConfigEntryState

    from custom_components.grandstream_home import (
        async_setup_entry,
        async_unload_entry,
        binary_sensor,
        number,
        select,
        sensor,
        switch,
    )

    entry = phone_entry(local_hass)
    entry.mock_state(local_hass, ConfigEntryState.SETUP_IN_PROGRESS)
    api = fake_handset()
    session = AsyncMock()
    with (
        patch(
            "custom_components.grandstream_home.phone.GrandstreamClient",
            return_value=api,
        ),
        patch(
            "custom_components.grandstream_home.phone.async_get_model_info",
            return_value={"model": "WP826"},
        ),
        patch(
            "custom_components.grandstream_home.phone.async_create_clientsession",
            return_value=session,
        ),
        patch.object(
            local_hass.config_entries,
            "async_forward_entry_setups",
            new_callable=AsyncMock,
        ) as forward,
        patch.object(
            local_hass.config_entries,
            "async_unload_platforms",
            new_callable=AsyncMock,
            return_value=True,
        ),
    ):
        assert await async_setup_entry(local_hass, entry)
        assert forward.await_count == 1
        entities = []
        for component in (sensor, binary_sensor, number, select, switch):
            await component.async_setup_entry(local_hass, entry, entities.extend)
        assert entities
        assert len({entity.unique_id for entity in entities}) == len(entities)
        assert all(
            entity.device_info.identifiers == {(DOMAIN, UID)} for entity in entities
        )
        assert await async_unload_entry(local_hass, entry)
        api.async_logout.assert_awaited_once()
        session.close.assert_awaited_once()


def test_tls_certificate_pin_policy():
    import aiohttp

    from custom_components.grandstream_home.phone_tls import (
        normalized_fingerprint,
        tls_policy,
    )

    assert tls_policy(True, "") is True
    assert isinstance(tls_policy(False, "AB:" * 31 + "AB"), aiohttp.Fingerprint)
    with pytest.raises(ValueError):
        normalized_fingerprint("1234")


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["GXV3470", "WP825", "WP826"])
async def test_discovered_user_login_directly_offered_without_provisioning(
    local_hass, model
):
    """No phone contact until user submits the single existing-credential form."""
    import json
    from pathlib import Path

    flow = GrandstreamConfigFlow()
    flow.hass = local_hass
    flow.context = {"source": "integration_discovery"}
    with patch(
        "custom_components.grandstream_home.phone_config.async_create_clientsession"
    ) as session:
        result = await flow.async_step_integration_discovery({**ROW, "model": model})
        assert result["step_id"] == "phone_auth"
        session.assert_not_called()
    fields = {str(key): key for key in result["data_schema"].schema}
    assert fields["username"].default() == (
        "gmiadmin" if model == "GXV3470" else "user"
    )
    assert not callable(fields["password"].default)
    assert set(fields) == (
        {"host", "username", "password", "verify_ssl", "phone_fingerprint"}
        | ({"phone_control"} if model == "WP826" else set())
    )
    translations = (
        Path(__file__).parents[1]
        / "custom_components"
        / "grandstream_home"
        / "translations"
    )
    for lang in ("en", "zh-Hans"):
        strings = json.loads((translations / f"{lang}.json").read_text())["config"][
            "step"
        ]
        assert set(fields) <= set(strings["phone_auth"]["data"])
        assert "phone_enrollment" not in strings
        assert "phone_admin_bootstrap" not in strings
    assert not hasattr(flow, "async_step_phone_zero_config")
    assert not hasattr(GrandstreamClient, "async_bootstrap_restricted_user")


@pytest.mark.asyncio
async def test_wp820_documented_challenge_and_identity():
    from custom_components.grandstream_home.phone_wp820 import WP820Client

    client = WP820Client(
        AsyncMock(), PHONE, "gmiadmin", "dummy", verify_ssl=True, expected_mac=MAC
    )
    client._native_token = "synthetic-token"
    network = json.dumps({"mac": MAC, "ethstatus": "0", "wifistatus": "1"})
    client._manager = AsyncMock(
        side_effect=[
            "Response=Success\nProduct=WP820\nVendor=Grandstream Networks, Inc.\nauthType=0",
            "-123456",
            "Response=Success\nNeedchange=0",
            network,
            network,
            json.dumps({"InternalTotal": "100 MB", "InternalFree": "80 MB"}),
        ]
    )
    client._external_challenge = AsyncMock(return_value="-123456")
    client._get = AsyncMock(
        side_effect=[
            None,
            {
                "response": "success",
                "body": {
                    "mac": MAC,
                    "vendor_name": "Grandstream",
                    "68": "1.0.7.90",
                    "hw_rev": "V1.2A",
                    "boot_rev": "1.0.6.5",
                    "kernel_rev": "1.0.6.16",
                    "recovery_rev": "1.0.4.3",
                    "private": "do not expose",
                },
            },
            {"response": "success", "body": ACCOUNTS},
        ]
    )
    info = await client.async_login()
    assert info.mac == MAC and info.firmware == "1.0.7.90"
    assert client._get.await_args_list[0].args[1] == {
        "Username": "gmiadmin",
        "Secret": hashlib.md5(
            b"gmiadmin:-123456:dummy", usedforsecurity=False
        ).hexdigest(),
    }
    assert client._manager.await_args_list[2].kwargs["params"] == {
        "Username": hashlib.sha256(b"admin:-123456").hexdigest(),
        "Secret": hashlib.sha256(b"admin:-123456:dummy").hexdigest(),
        "t": "sha",
        "src": "web",
    }
    assert await client.async_get_native_health() == {
        "network_connection": "Wi-Fi",
        "user_space_used": 20.0,
        "hardware_revision": "V1.2A",
        "boot_version": "1.0.6.5",
        "kernel_version": "1.0.6.16",
        "recovery_version": "1.0.4.3",
    }


@pytest.mark.asyncio
async def test_wp820_wrong_product_no_credentials_sent():
    from custom_components.grandstream_home.phone_wp820 import WP820Client

    client = WP820Client(
        AsyncMock(), PHONE, "gmiadmin", "dummy", verify_ssl=True, expected_mac=MAC
    )
    client._manager = AsyncMock(return_value="Response=Success\nProduct=WP825")
    client._get = AsyncMock()
    with pytest.raises(InvalidAuth):
        await client.async_login()
    client._get.assert_not_awaited()


def test_wp820_api_values_request_preserves_colons():
    from yarl import URL

    url = URL("https://192.0.2.9/cgi-bin/api-values.get").with_query(
        {"request": "mac:mac_addr:68"}
    )
    assert url.raw_query_string == "request=mac:mac_addr:68"


@pytest.mark.asyncio
async def test_wp820_identity_mismatch_cannot_poll():
    from custom_components.grandstream_home.phone_wp820 import WP820Client

    client = WP820Client(
        AsyncMock(), PHONE, "gmiadmin", "dummy", verify_ssl=True, expected_mac=MAC
    )
    client._native_login_wp820 = AsyncMock(return_value={"mac": MAC})
    client._external_challenge = AsyncMock(return_value="123456")
    client._get = AsyncMock(
        side_effect=[
            None,
            {
                "response": "success",
                "body": {
                    "mac": "000B82123457",
                    "vendor_name": "Grandstream",
                    "68": "1.0.7.90",
                },
            },
        ]
    )
    with pytest.raises(InvalidAuth):
        await client.async_login()
    assert client._get.await_count == 2
    assert not client.authenticated


@pytest.mark.asyncio
async def test_wp820_wrong_native_mac_stops_before_external_login():
    from custom_components.grandstream_home.phone_wp820 import WP820Client

    client = WP820Client(
        AsyncMock(), PHONE, "gmiadmin", "dummy", verify_ssl=True, expected_mac=MAC
    )
    client._native_token = "synthetic-token"
    client._manager = AsyncMock(
        side_effect=[
            "Response=Success\nProduct=WP820\nVendor=Grandstream Networks, Inc.\nauthType=0",
            "123456",
            "Response=Success\nNeedchange=0",
            json.dumps({"mac": "000B82123457"}),
        ]
    )
    client._get = AsyncMock()
    with pytest.raises(InvalidAuth):
        await client.async_login()
    client._get.assert_not_awaited()
