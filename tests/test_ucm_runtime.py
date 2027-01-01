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
    {
        "extension": "1000",
        "status": "Idle",
        "fullname": "Test Office",
        "newmsg": 2,
        "urgmsg": 0,
        "oldmsg": 3,
    },
    {"extension": "1001", "status": "Ringing", "newmsg": 0},
]


def fake_api():
    api = AsyncMock()
    api.system.return_value = SYSTEM
    api.health.return_value = HEALTH
    api.accounts.return_value = ACCOUNTS
    api.accounts_inventory_complete = True
    api.trunks.return_value = [{"trunk_index": 6, "trunk_name": "Synthetic"}]
    api.analog_trunks.return_value = []
    api.zero_config_phones.return_value = []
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
        primary = next(
            entity
            for entity in sensors
            if entity.unique_id == "ucm_synthetic_extension_1000_status"
        )
        assert primary.native_value == "Idle"
        assert primary.extra_state_attributes == {
            "extension": "1000",
            "account_type": None,
            "registered": True,
            "ringing": False,
            "in_call": False,
            "new_voicemail": 2,
            "urgent_voicemail": 0,
            "old_voicemail": 3,
        }
        assert primary.device_info.name == "Test Office (1000)"
        assert primary.device_info.identifiers == {
            (DOMAIN, "ucm_synthetic_extension_1000")
        }
        assert (
            primary.device_info.via_device_id
            == dr.async_get(local_hass)
            .async_get_device_by_identifier((DOMAIN, "ucm_synthetic"), entry.entry_id)
            .id
        )
        assert primary.entity_registry_enabled_default
        assert all(
            not entity.entity_registry_enabled_default
            for entity in sensors
            if "_extension_" in entity.unique_id
            and not entity.unique_id.endswith("_status")
        )
        trunk = next(
            entity
            for entity in sensors
            if entity.unique_id == "ucm_synthetic_trunks_6_status"
        )
        assert "Synthetic" in trunk.name
        assert trunk.extra_state_attributes["trunk_name"] == "Synthetic"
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stage", "status", "key"),
    [
        ("system", -68, "ucm_login_restricted"),
        ("health", -47, "ucm_permission_denied"),
        ("accounts", -47, "ucm_permission_denied"),
        ("system", -19, "ucm_unsupported_action"),
    ],
)
async def test_ucm_config_flow_reports_actionable_error(
    local_hass: HomeAssistant, caplog, stage, status, key
):
    from custom_components.grandstream_home.ucm_api import UCMStatusError

    flow = GrandstreamConfigFlow()
    flow.hass = local_hass
    flow.context = {"source": config_entries.SOURCE_USER}
    flow.handler = DOMAIN
    flow.flow_id = "error-flow"
    flow._host = "192.0.2.1"
    flow._name = "PBX"
    api = fake_api()
    action = {
        "system": "getSystemGeneralStatus",
        "health": "getSystemStatus",
        "accounts": "listAccount",
    }[stage]
    getattr(api, stage).side_effect = UCMStatusError(action, status)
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
                "username": "private-username",
                "password": "private-password",
                "verify_ssl": True,
            }
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": key}
    assert action in caplog.text
    assert str(status) in caplog.text
    assert "private-password" not in caplog.text
    assert "private-username" not in caplog.text
    api.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_optional_failure_only_logs_on_change(local_hass: HomeAssistant, caplog):
    from custom_components.grandstream_home.ucm_api import UCMStatusError

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="PBX",
        unique_id="ucm_synthetic",
        data={"device_type": "UCM", "host": "192.0.2.1"},
    )
    entry.add_to_hass(local_hass)
    api = fake_api()
    coordinator = UCMCoordinator(local_hass, entry, api)
    api.trunks.side_effect = UCMStatusError("listVoIPTrunk", -47)
    first = await coordinator._async_update_data()
    second = await coordinator._async_update_data()
    assert first["trunks"] is None and second["trunks"] is None
    assert caplog.text.count("listVoIPTrunk returned API status -47") == 1
    api.trunks.side_effect = None
    third = await coordinator._async_update_data()
    assert third["trunks"]
    assert coordinator._optional_failures == {}


@pytest.mark.asyncio
async def test_extension_device_names_and_registry_id_preservation(local_hass):
    from homeassistant.helpers import entity_registry as er

    from custom_components.grandstream_home.ucm_sensor import UCMExtensionStatus

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="PBX",
        unique_id="ucm_synthetic",
        data={"device_type": "UCM", "host": "192.0.2.1"},
    )
    entry.add_to_hass(local_hass)
    coordinator = UCMCoordinator(local_hass, entry, fake_api())
    await coordinator._async_setup()
    coordinator.data = await coordinator._async_update_data()
    registry = dr.async_get(local_hass)
    parent = registry.async_get_or_create_from_info(
        config_entry_id=entry.entry_id,
        config_subentry_id=None,
        device_info=coordinator.device_info,
    )
    entities = er.async_get(local_hass)
    old = entities.async_get_or_create(
        "sensor",
        DOMAIN,
        "ucm_synthetic_extension_1000_status",
        config_entry=entry,
        device_id=parent.id,
        suggested_object_id="pbx_extension_1000_status",
    )
    legacy = entities.async_get_or_create(
        "sensor",
        DOMAIN,
        "ucm_synthetic_extension_1000_newmsg",
        config_entry=entry,
        device_id=parent.id,
        suggested_object_id="pbx_extension_1000_newmsg",
    )
    primary = UCMExtensionStatus(coordinator, "1000")
    extension = registry.async_get_or_create_from_info(
        config_entry_id=entry.entry_id,
        config_subentry_id=None,
        device_info=primary.device_info,
    )
    assert extension.via_device_id == parent.id
    new = entities.async_get_or_create(
        "sensor",
        DOMAIN,
        primary.unique_id,
        config_entry=entry,
        device_id=extension.id,
        suggested_object_id="test_office_status",
    )
    assert new.id == old.id and new.entity_id == old.entity_id
    assert new.device_id == extension.id
    optional = entities.async_get_or_create(
        "sensor",
        DOMAIN,
        legacy.unique_id,
        config_entry=entry,
        device_id=extension.id,
        disabled_by=er.RegistryEntryDisabler.INTEGRATION,
    )
    assert optional.id == legacy.id and optional.entity_id == legacy.entity_id
    assert optional.disabled_by is None  # Existing users' enablement is preserved.
    registry.async_update_device(extension.id, name_by_user="Custom name")
    coordinator._refresh_extension_names({"1000": {"fullname": "New Office"}})
    updated = registry.async_get(extension.id)
    assert updated.name == "New Office (1000)" and updated.name_by_user == "Custom name"
    await coordinator.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [None, "host", "port", "username", "verify_ssl"])
async def test_reconfigure_reuses_password_only_for_same_connection(local_hass, change):
    from custom_components.grandstream_home.utils import (
        decrypt_password,
        encrypt_password,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="ucm_synthetic",
        title="PBX",
        data={
            "device_type": "UCM",
            "host": "192.0.2.1",
            "port": 8089,
            "username": "test",
            "verify_ssl": True,
            "password": encrypt_password("test-secret", "ucm_synthetic"),
        },
    )
    entry.add_to_hass(local_hass)
    flow = GrandstreamConfigFlow()
    flow.hass = local_hass
    flow.handler = DOMAIN
    flow.flow_id = "reconfigure-flow"
    flow.context = {
        "source": config_entries.SOURCE_RECONFIGURE,
        "entry_id": entry.entry_id,
    }
    form = await flow.async_step_ucm_auth()
    password_key = next(
        key for key in form["data_schema"].schema if str(key) == "password"
    )
    import voluptuous as vol

    assert isinstance(password_key, vol.Optional)
    assert password_key.default is vol.UNDEFINED
    values = {"host": "192.0.2.1", "port": 8089, "username": "test", "verify_ssl": True}
    if change:
        values[change] = {
            "host": "192.0.2.2",
            "port": 8090,
            "username": "other",
            "verify_ssl": False,
        }[change]
    with (
        patch(
            "custom_components.grandstream_home.config_flow.UCMClient",
            return_value=fake_api(),
        ) as client,
        patch("custom_components.grandstream_home.config_flow.async_get_clientsession"),
        patch.object(flow, "async_update_reload_and_abort") as update,
    ):
        result = await flow.async_step_ucm_auth(values)
    if change:
        assert result["errors"] == {"base": "ucm_invalid_auth"}
        client.assert_not_called()
        update.assert_not_called()
    else:
        assert client.call_args.args[4] == "test-secret"
        assert (
            decrypt_password(
                update.call_args.kwargs["data_updates"]["password"], "ucm_synthetic"
            )
            == "test-secret"
        )


@pytest.mark.parametrize(
    ("value", "allow_bare", "expected"),
    [
        ("2.714146%", False, 2.714146),
        ("40", True, 40),
        ("9", True, 9),
        ("40", False, None),
        ("101", True, None),
        ("-1%", True, None),
        ("NaN%", True, None),
        ("0", True, 0),
        ("100%", False, 100),
        ("12 MB", True, None),
        (None, True, None),
    ],
)
def test_resource_percentage(value, allow_bare, expected):
    from custom_components.grandstream_home.ucm_sensor import resource_percentage

    assert resource_percentage(value, allow_bare=allow_bare) == expected


def test_bare_resource_percentage_only_for_tested_firmware():
    from custom_components.grandstream_home.ucm_sensor import bare_resource_percentages

    assert bare_resource_percentages(
        {"product-model": "UCM6301 V1.2C", "prog-version": "1.0.35.20"}
    )
    assert not bare_resource_percentages(
        {"product-model": "UCM6302", "prog-version": "1.0.35.20"}
    )
    assert not bare_resource_percentages(
        {"product-model": "UCM6301", "prog-version": "1.0.36.1"}
    )


@pytest.mark.asyncio
async def test_zero_config_permission_denial_keeps_existing_monitoring(local_hass):
    from custom_components.grandstream_home.ucm_api import UCMStatusError

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="PBX",
        unique_id="ucm_synthetic",
        data={"device_type": "UCM", "host": "192.0.2.1"},
    )
    entry.add_to_hass(local_hass)
    api = fake_api()
    api.zero_config_phones.side_effect = UCMStatusError("listZeroConfig", -47)
    coordinator = UCMCoordinator(local_hass, entry, api)
    await coordinator._async_setup()
    data = await coordinator._async_update_data()
    assert data["phone_inventory"] is None
    assert data["accounts"]["1000"]["status"] == "Idle"
    assert data["trunks"][0]["trunk_name"] == "Synthetic"
    await coordinator._async_update_data()
    assert api.zero_config_phones.await_count == 1
    await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_deleted_extension_retires_only_after_two_complete_polls(local_hass):
    from homeassistant.helpers import entity_registry as er
    from custom_components.grandstream_home import async_remove_config_entry_device

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="PBX",
        unique_id="ucm_synthetic",
        data={"device_type": "UCM", "host": "192.0.2.1"},
    )
    entry.add_to_hass(local_hass)
    api = fake_api()
    coordinator = UCMCoordinator(local_hass, entry, api)
    entry.runtime_data = {"ucm": coordinator}
    registry = dr.async_get(local_hass)
    entities = er.async_get(local_hass)
    parent = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, entry.unique_id)}
    )
    old = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={coordinator.extension_identifier("1018")},
        name="Deleted test extension",
        via_device_id=parent.id,
    )
    offline = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={coordinator.extension_identifier("1001")},
        name="Offline extension",
        via_device_id=parent.id,
    )
    row = entities.async_get_or_create(
        "sensor",
        DOMAIN,
        "ucm_synthetic_extension_1018_status",
        config_entry=entry,
        device_id=old.id,
        suggested_object_id="test_ext_1018",
    )
    accounts = {"1001": {"extension": "1001", "status": "Unavailable"}}
    coordinator._reconcile_extension_inventory(accounts)
    assert registry.async_get(old.id) is not None
    assert await async_remove_config_entry_device(local_hass, entry, old)
    assert not await async_remove_config_entry_device(local_hass, entry, offline)
    api.accounts_inventory_complete = False
    coordinator._reconcile_extension_inventory(accounts)
    assert registry.async_get(old.id) is not None
    api.accounts_inventory_complete = True
    coordinator._reconcile_extension_inventory(accounts)
    assert registry.async_get(old.id) is not None
    coordinator._reconcile_extension_inventory(accounts)
    assert registry.async_get(old.id) is None
    assert entities.async_get(row.entity_id) is None
    assert registry.async_get(offline.id) is not None
    assert coordinator.retired_extensions == {"1018"}
    coordinator._reconcile_extension_inventory(
        {**accounts, "1018": {"extension": "1018"}}
    )
    assert not coordinator.retired_extensions
    await coordinator.async_shutdown()
