# UCM development tests

The new tests run with synthetic API responses (no physical PBX or live calls)
and Home Assistant's test helpers. Run them in a Home Assistant development
Python environment with the integration dependencies installed. Use the HA
checkout's pytest-homeassistant package (see current Home Assistant core
developer setup). Python 3.14 and the HA development checkout were used in
local validation; 74 tests passed independently with both pysnmp 7.1.27
(the Home Assistant 2026.12.4 SNMP pin) and 7.1.38.

```sh
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -p pytest_asyncio.plugin --asyncio-mode=auto -q tests
```

Coverage includes HTTP challenge/login, session renewal, pagination and
non-replay of call commands; status handling, SNMP scalar/table decoding;
polling/push cache clearing; manual setup, reauthentication and serial identity
checks; sensor/binary sensor creation; direct entry setup/unload, admin service
and local-target restrictions; existing GDS/GSC/GNS manual setup route
regressions. WebSocket request matching and notification reduction use
synthetic messages. Resource-unit parsing, precision and firmware guards are
covered using synthetic values; the bare CPU/memory interpretation was based
on the UCM6301 dashboard and SNMP comparison. Vendor confirmation of this
format across other firmware versions is requested.

## Hardware validation (read-only)

Tested with UCM6301 hardware revision V1.2C, firmware 1.0.35.20, and Home
Assistant 2026.12.4 using the custom HACS beta 4. All examples in the test suite
are synthetic; no private configuration, call logs, device identifiers,
credentials, network addresses, screenshots, or real extension/trunk names
are included in this report.

| Area | Result |
| --- | --- |
| HTTPS API login, model/firmware, uptime | Verified on hardware |
| Extension inventory, names, registration status and voicemail fields | Verified on hardware |
| VoIP/analog trunk inventory and names | Verified on hardware |
| Connected call / unbridged channel counts with Call Control API permission | Zero-call idle state verified; active-call transition pending |
| SNMPv3 SHA/AES-128 read-only authPriv, resource metrics and counters | Verified on hardware |
| Percentage resource sensors | Verified CPU/memory/disk values after beta 4 update and HA restart; one decimal display |
| SNMP trunk name matching | Verified on analog and SIP trunks; Available, Registered and Unmonitored states observed |
| Reconfigure, credential reuse, restart and stable existing entries | Verified on hardware and in automated tests |
| WebSocket negotiation, event payload variations, reconnect | Synthetic tests only; vendor hardware validation requested |
| Call initiation, transfer and multicast paging | Synthetic tests only; explicitly opt-in, not tested on a live system |
| Other UCM63xx hardware/firmware; GDS/GSC/GNS physical devices | Not hardware tested; legacy manual routing is covered by automated tests |

The contributor tested monitoring only; no call-control configuration or live
call action was changed by the integration. Vendor validation should exercise
active call and voicemail transitions, push authentication and subscriptions,
network loss/recovery, controlled internal calls and paging, and broader
hardware/firmware compatibility before promoting optional features.
