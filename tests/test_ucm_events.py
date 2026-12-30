"""Exercise documented event envelopes, safe data reduction and target guards."""

import pytest

from custom_components.grandstream_home.ucm_events import decode
from custom_components.grandstream_home.ucm_sensor import registered_count, trunk_status
from custom_components.grandstream_home.ucm_services import (
    active_local_channel,
    registered_extension,
)
from custom_components.grandstream_home.ucm_ws import messages


def test_extension_and_voicemail():
    assert decode(
        "ExtensionStatus",
        [
            {"extension": "1000", "status": "Ringing", "addr": "192.0.2.3:5060"},
            {"extension": "1001", "status": []},
            {"extension": "oops", "status": "Idle"},
        ],
    )[0] == {"1000": {"status": "Ringing"}}
    assert decode(
        "VoiceMailStatus",
        [{"extensions": "1000", "urgemsg": 1, "newmsg": "4", "oldmsg": -1}],
    )[0] == {"1000": {"urgmsg": 1, "newmsg": 4}}


def test_trunk_and_pbx_metrics():
    assert decode("TrunkStatus", [{"trunk_index": 6, "status": "Unregistered"}])[1] == {
        "6": "Unregistered"
    }
    assert decode(
        "PbxStatus", {"calls_num": 2, "fail2ban": "yes", "private": "not retained"}
    )[2] == {"calls_num": 2, "fail2ban": "yes"}


def test_equipment_and_interfaces():
    assert decode(
        "EquipmentCapacityStatus", {"disk-usage": [{"diskname": "sda1", "value": "62"}]}
    )[2] == {"storage_sda1_disk-usage": 62}
    assert decode(
        "InterfaceStatus",
        {
            "interface-network": {
                "LAN": "linked",
                "WAN": "unlink",
                "private": "whatever",
            },
            "interface-fxo": [{"chan": 4, "status": "InUse"}],
            "power-port1": "Work",
            "interface-usbdisk": {"status": "false"},
        },
    )[2] == {
        "network_lan": "linked",
        "network_wan": "unlink",
        "interface-fxo_4": "InUse",
        "power-port1": "Work",
        "interface-usbdisk": "false",
        "clear_storage_sda": True,
    }


def test_active_call_does_not_leak_identity():
    call = {
        "action": "add",
        "state": "Ring",
        "chantype": "unbridge",
        "callername": "Private",
        "callernum": "5550100",
        "uniqueid": "not published",
    }
    frame = {
        "type": "request",
        "message": [
            {"action": "notify", "eventname": "ActiveCallStatus", "eventbody": [call]}
        ],
    }
    assert decode(messages(frame)[0]["eventname"], messages(frame)[0]["eventbody"])[
        3
    ] == [{"action": "add", "state": "Ring", "channel_type": "unbridge"}]


@pytest.mark.parametrize("payload", [None, [], {"message": 4}, {"message": [None, 1]}])
def test_bad_envelope(payload):
    assert messages(payload) == []


def test_unknown_is_not_healthy():
    assert (
        registered_count(
            {"1000": {"status": "Idle"}, "1001": {"status": "Unavailable"}}
        )
        == 1
    )
    assert registered_count({"1000": {}}) is None
    baseline = {"trunks": [{"trunk_index": 6, "trunk_name": "Provider"}]}
    assert trunk_status(baseline, "6") is None
    assert (
        trunk_status({**baseline, "snmp_trunks": {"Provider": "Registered"}}, "6")
        == "Registered"
    )
    assert (
        trunk_status({**baseline, "trunk_events": {"6": "Unregistered"}}, "6")
        == "Unregistered"
    )
    assert (
        trunk_status({"trunks": None, "trunk_events": {"6": "Registered"}}, "6") is None
    )


def test_safe_call_transfer():
    assert registered_extension({"1000": {"status": "Idle"}}, "1000")
    assert not registered_extension({"1000": {"status": "Unavailable"}}, "1000")
    assert not registered_extension(
        {"1000": {"status": "Idle", "out_of_service": "yes"}}, "1000"
    )
    rows = [{"channel1": "PJSIP/1000-000000ab", "channel2": "PJSIP/trunk1-000000ac"}]
    assert active_local_channel(rows, "1000") == "PJSIP/1000-000000ab"
    assert active_local_channel(rows, "100") is None
    assert (
        active_local_channel(rows + [{"channel1": "PJSIP/1000-000000ad"}], "1000")
        is None
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("18 19:12:10", 1624330),
        ("25:00:00", 90000),
        ("0 23:59:59", 86399),
        ("01:00:00", 3600),
        ("0 24:00:00", None),
        ("2 03:60:00", None),
        ("-1 01:00:00", None),
        (None, None),
    ],
)
def test_uptime_formats(value, expected):
    from custom_components.grandstream_home.ucm_sensor import uptime

    assert uptime(value) == expected
