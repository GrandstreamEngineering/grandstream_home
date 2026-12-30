# UCM development tests

The new tests run with synthetic API responses (no physical PBX or live calls)
and Home Assistant's test helpers. Run them in a Home Assistant development
Python environment with the integration dependencies installed. Use the HA
checkout's pytest-homeassistant package (see current Home Assistant core
developer setup). Python 3.14 and the HA development checkout were used in
local validation; both pysnmp 7.1.27 (the Home Assistant 2026.12.4 SNMP pin) and
7.1.38 were exercised for compatibility.

```sh
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -p pytest_asyncio.plugin --asyncio-mode=auto -q tests
```

Coverage includes HTTP challenge/login, session renewal, pagination and
non-replay of call commands; status handling, SNMP scalar/table decoding;
polling/push cache clearing; manual setup, reauthentication and serial identity
checks; sensor/binary sensor creation; direct entry setup/unload, admin service
and local-target restrictions; existing GDS/GSC/GNS manual setup route
regressions. WebSocket request matching and notification reduction use
synthetic messages. Firmware integration, push cookie negotiation, media
and paging behavior require hardware validation before upstream merge.
