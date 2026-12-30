"""Test HA config flow entry lifecycle in a synthetic local HA instance."""

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import frame
from pytest_homeassistant.common import MockConfigEntry, async_test_home_assistant

from custom_components.grandstream_home import async_setup_entry, async_unload_entry
from custom_components.grandstream_home.binary_sensor import (
    async_setup_entry as setup_binary_sensors,
)
from custom_components.grandstream_home.config_flow import GrandstreamConfigFlow
from custom_components.grandstream_home.sensor import async_setup_entry as setup_sensors
from custom_components.grandstream_home.ucm import UCMCoordinator
from custom_components.grandstream_home.ucm_services import SERVICE_DIAL

DOMAIN = "grandstream_home"
SYSTEM = {"product-model": "UCM6301", "prog-version": "1.0.99.1"}
HEALTH = {"serial-number": "SYNTHETIC", "up-time": "25:00:00"}
ACCOUNTS = [
    {"extension": "1000", "status": "Idle", "newmsg": 2},
    {"extension": "1001", "status": "Ringing", "newmsg": 0},
]


def fake_api():
    api = AsyncMock()
    api.system.return_value = SYSTEM
    api.health.return_value = HEALTH
    api.accounts.return_value = ACCOUNTS
    api.trunks.return_value = [{"trunk_index": 6, "trunk_name": "Synthetic"}]
    api.analog_trunks.return_value = []
    api.bridged_calls.return_value = []
    api.unbridged_calls.return_value = []
    from yarl import URL

    api.url = URL("https://192.0.2.1:8089/api")
    api.verify_ssl = True
    return api


@pytest.fixture
async def local_hass(tmp_path):
    async with async_test_home_assistant(config_dir=str(tmp_path)) as hass:
        frame.async_setup(hass)
        yield hass


@pytest.mark.asyncio
async def test_poll_and_push_disconnect(local_hass: HomeAssistant):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="PBX",
        unique_id="ucm_synthetic",
        data={"device_type": "UCM", "host": "192.0.2.1", "ucm_push": True},
    )
    entry.add_to_hass(local_hass)
    coordinator = UCMCoordinator(local_hass, entry, fake_api())
    await coordinator._async_setup()
    coordinator.data = await coordinator._async_update_data()
    coordinator._on_connection(True)
    coordinator._on_event(
        "ExtensionStatus",
        [{"extension": "1000", "status": "Ringing", "addr": "private"}],
    )
    coordinator._on_event("TrunkStatus", [{"trunk_index": 6, "status": "Registered"}])
    assert coordinator.data["accounts"]["1000"]["status"] == "Ringing"
    assert coordinator.data["trunk_events"] == {"6": "Registered"}
    assert "addr" not in coordinator.data["accounts"]["1000"]
    coordinator._on_connection(False)
    assert coordinator.data["accounts"]["1000"]["status"] == "Idle"
    assert coordinator.data["trunk_events"] == {}
    await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_setup_unload(local_hass: HomeAssistant):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="PBX",
        unique_id="ucm_synthetic",
        data={
            "device_type": "UCM",
            "host": "192.0.2.1",
            "username": "synthetic",
            "password": "synthetic",
            "ucm_call_control": True,
        },
    )
    entry.add_to_hass(local_hass)
    entry.mock_state(local_hass, config_entries.ConfigEntryState.SETUP_IN_PROGRESS)
    # Test-only explicit lifecycle state for direct entry setup.
    api = fake_api()
    with (
        patch("custom_components.grandstream_home.ucm.UCMClient", return_value=api),
        patch("custom_components.grandstream_home.ucm.async_get_clientsession"),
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
        assert entry.runtime_data["ucm"].data["accounts"]["1001"]["status"] == "Ringing"
        forward.assert_awaited_once()
        sensors = []
        await setup_sensors(local_hass, entry, sensors.extend)
        await setup_binary_sensors(local_hass, entry, sensors.extend)
        assert any(
            entity.unique_id == "ucm_synthetic_extension_1000_newmsg"
            and entity.native_value == 2
            for entity in sensors
        )
        assert any(
            entity.unique_id == "ucm_synthetic_extension_1001_ringing" and entity.is_on
            for entity in sensors
        )
        entry.mock_state(local_hass, config_entries.ConfigEntryState.LOADED)
        device = dr.async_get(local_hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, entry.unique_id)}
        )
        await local_hass.services.async_call(
            DOMAIN,
            SERVICE_DIAL,
            {
                "device_id": device.id,
                "caller": "1000",
                "callee": "1001",
            },
            blocking=True,
        )
        api.dial_extension.assert_awaited_once_with("1000", "1001")
        with pytest.raises(HomeAssistantError, match="registered local"):
            await local_hass.services.async_call(
                DOMAIN,
                SERVICE_DIAL,
                {
                    "device_id": device.id,
                    "caller": "1000",
                    "callee": "911",
                },
                blocking=True,
            )
        api.dial_extension.assert_awaited_once()
        entry.mock_state(local_hass, config_entries.ConfigEntryState.NOT_LOADED)
        assert local_hass.services.has_service(DOMAIN, SERVICE_DIAL)
        assert await async_unload_entry(local_hass, entry)
        api.close.assert_awaited_once()
    await entry.runtime_data["ucm"].async_shutdown()


@pytest.mark.asyncio
async def test_ucm_manual_flow(local_hass: HomeAssistant):
    flow = GrandstreamConfigFlow()
    flow.hass = local_hass
    flow.context = {"source": config_entries.SOURCE_USER}
    flow.handler = DOMAIN
    flow.flow_id = "synthetic-flow"
    flow._name = "PBX"
    flow._host = "192.0.2.1"
    form = await flow.async_step_ucm_auth()
    assert form["type"] is FlowResultType.FORM
    # Test-only explicit lifecycle state for direct entry setup.
    api = fake_api()
    with (
        patch(
            "custom_components.grandstream_home.config_flow.UCMClient", return_value=api
        ),
        patch("custom_components.grandstream_home.config_flow.async_get_clientsession"),
    ):
        result = await flow.async_step_ucm_auth(
            {
                "host": "192.0.2.1",
                "port": 8089,
                "username": "synthetic",
                "password": "synthetic-secret",
                "verify_ssl": True,
                "ucm_call_control": False,
            }
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["device_type"] == "UCM"
    assert result["data"]["password"] != "synthetic-secret"
    assert result["data"]["ucm_call_control"] is False
    assert flow.unique_id == "ucm_synthetic"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "internal"), [("GDS", "GDS"), ("GSC", "GDS"), ("GNS", "GNS")]
)
async def test_legacy_manual_routes_unchanged(
    local_hass: HomeAssistant, kind, internal
):
    flow = GrandstreamConfigFlow()
    flow.hass = local_hass
    flow.context = {"source": config_entries.SOURCE_USER}
    flow.handler = DOMAIN
    flow.flow_id = "legacy-flow"
    with patch.object(flow, "async_step_auth", new_callable=AsyncMock) as legacy:
        await flow.async_step_user(
            {"host": "192.0.2.3", "name": "Legacy", "device_type": kind}
        )
    legacy.assert_awaited_once()
    assert flow._device_type == internal


@pytest.mark.asyncio
async def test_reauth_preserves_optional_monitoring(local_hass: HomeAssistant):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="ucm_synthetic",
        title="PBX",
        data={
            "device_type": "UCM",
            "host": "192.0.2.1",
            "port": 8089,
            "username": "old",
            "verify_ssl": True,
            "ucm_push": True,
            "ucm_call_control": True,
            "ucm_snmp": True,
            "ucm_snmp_user": "snmp-user",
            "ucm_snmp_auth": "existing-auth",
            "ucm_snmp_priv": "existing-priv",
        },
    )
    entry.add_to_hass(local_hass)
    flow = GrandstreamConfigFlow()
    flow.hass = local_hass
    flow.context = {"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id}
    flow.handler = DOMAIN
    flow.flow_id = "reauth-flow"
    form = await flow.async_step_ucm_auth()
    assert {str(key) for key in form["data_schema"].schema} == {
        "username",
        "password",
    }
    api = fake_api()
    with (
        patch(
            "custom_components.grandstream_home.config_flow.UCMClient", return_value=api
        ),
        patch("custom_components.grandstream_home.config_flow.async_get_clientsession"),
        patch.object(flow, "async_update_reload_and_abort") as update,
        patch("custom_components.grandstream_home.config_flow.UCMSNMPClient") as snmp,
    ):
        await flow.async_step_ucm_auth({"username": "new", "password": "new-secret"})
    snmp.assert_not_called()
    data = update.call_args.kwargs["data_updates"]
    assert data["ucm_snmp"] and data["ucm_push"] and data["ucm_call_control"]
    assert data["ucm_snmp_auth"] == "existing-auth"
    assert data["host"] == "192.0.2.1"


@pytest.mark.asyncio
async def test_different_serial_rejected_on_reconfigure(local_hass: HomeAssistant):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="ucm_other",
        title="PBX",
        data={"device_type": "UCM", "host": "192.0.2.1"},
    )
    entry.add_to_hass(local_hass)
    flow = GrandstreamConfigFlow()
    flow.hass = local_hass
    flow.context = {
        "source": config_entries.SOURCE_RECONFIGURE,
        "entry_id": entry.entry_id,
    }
    flow.handler = DOMAIN
    flow.flow_id = "reconfigure-flow"
    with (
        patch(
            "custom_components.grandstream_home.config_flow.UCMClient",
            return_value=fake_api(),
        ),
        patch("custom_components.grandstream_home.config_flow.async_get_clientsession"),
    ):
        result = await flow.async_step_ucm_auth(
            {
                "host": "192.0.2.1",
                "port": 8089,
                "username": "test",
                "password": "test",
                "verify_ssl": True,
                "ucm_call_control": False,
            }
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "wrong_ucm"}
