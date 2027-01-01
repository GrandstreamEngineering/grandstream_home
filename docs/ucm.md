# Grandstream UCM630x PBX integration

UCM support is a separate device type in Grandstream Home. No existing GDS,
GSC or GNS config entry is migrated or renamed. The PBX must support the
Grandstream HTTPS API. No cloud service or inbound internet exposure is needed.

## Configure the PBX

1. In the UCM management interface, find **Integrations → API Configuration →
   HTTPS API Settings (New)** (firmware may label the menu differently).
2. Enable the new HTTPS API and create dedicated API credentials. Limit
   network access to the Home Assistant host. Begin with the API interface
   permissions Status and Extensions (required), plus Trunk for trunk inventory.
   Call Control permission is needed for connected call and unbridged channel
   monitoring (firmware 1.0.35.20 returns API status -47 without it), as well as
   optional local call services. Paging/Intercom is only needed for paging. Keep the PBX's incoming Call
   Control option disabled: this integration does not require HA to decide
   whether incoming calls should be admitted.
3. Use a trusted HTTPS certificate where possible. TLS verification is on by
   default. If a self-signed PBX certificate is not trusted by HA, install a
   suitable trusted certificate or explicitly disable certificate verification
   only as a trusted, isolated LAN exception.
4. Add Grandstream Home in **Settings → Devices & services → Add
   integration**. Specify the PBX IP address, a friendly name, and device type
   **UCM**. On the next screen enter its HTTPS API port (default 8089), API
   username and password. Leave the optional features disabled for the first
   test. Reconfigure enables them later.
5. The PBX serial number determines the stable device identity. Reconfigure
   validates that identity; reauthentication updates only credentials.
   Credentials are not included in diagnostic exports. Restrict access to HA's
   config storage and backups.

## Troubleshooting setup

Setup distinguishes unreachable or timed-out HTTPS requests, TLS failures, HTTP
access denials/errors, invalid API credentials, login restrictions, missing permissions,
unsupported actions and malformed API responses. The Home Assistant log identifies
the rejected action and numeric status when provided by the PBX, without logging
credentials, session cookies or raw responses. Optional monitoring failures log
only when the error changes or the monitored source recovers.

## Monitoring

| Source | Available entities / behavior |
| --- | --- |
| HTTPS API, every 30 seconds | API connectivity, firmware information, uptime, extension inventory and per-extension status with registration, ringing, in-call and voicemail attributes (when returned), connected calls, unbridged channel count, VoIP and analog trunk inventories |
| Optional SNMPv3 | CPU, memory and disk usage (numeric percentage sensors for explicit percentages and tested bare CPU/memory values; raw diagnostics retained), hardware version, LAN/WAN status, concurrent calls, total/internal/inbound/outbound/answered/failed/busy/unanswered call counters, trunk registration status where the unique trunk name can be matched |
| Optional WebSocket | Push connection status, extension and voicemail updates, trunk changes, sanitized call channel events, PBX registration/call/meeting/parking/queue counts, trunk totals, dynamic defense/Fail2ban/backup/sync/cleanup settings, external capacity reports, LAN/WAN/heartbeat/other physical interfaces, analog ports, USB/SD presence, power/PoE and HA-pair status |

Each extension is represented as a device linked to the PBX, named for its
configured PBX extension name and number if supplied. The primary Status
sensor includes extension number, account type, registered, ringing, in-call
and new/urgent/old voicemail counts. Optional separate binary and voicemail
sensors are disabled by default on new installs; upgrades preserve their
existing IDs and enabled state so automations and history remain intact.
The user may disable redundant existing entities via the entity registry.
Trunk status sensors use the inventory name plus index, and expose type,
out-of-service state, analog port/mode and optional description when returned.
Extension and trunk display names are intentionally visible in local HA;
diagnostic exports omit names, addresses, caller numbers and credentials.

For SNMPv3, enable SNMP in **System Settings → SNMP** and create a read-only
user with SHA authentication and AES-128 privacy (authPriv). Supply the
username and separate authentication/privacy passphrases, plus the SNMP port
(default 161). Allow the UCM UDP port only from the HA network.
On reconfigure, leave the HTTPS API password blank to retain it when the
address, port, account and TLS setting are unchanged. SNMP passphrases can
also be left blank for an unchanged SNMP endpoint and account. Saved secrets
are never prefilled into the form.
There is no SNMPv1/v2c fallback. If SNMP reads fail, HTTP monitoring stays
available. The SNMP trunk table's row index may differ from the HTTPS trunk
index; statuses are matched by unique names.

During setup, a local client error indicates that the query could not be
constructed or sent; a timeout indicates no SNMP response (some devices also
silently drop invalid credentials). Authentication/privacy and access-denied
reports are shown separately. If the PBX responds but supplies no supported
metrics, check firmware and MIB permissions. No raw SNMP credentials or
library exception details are included in the errors.

Unreturned values remain unknown, not zero or healthy. Failed HTTP polling
marks the coordinator's entities unavailable; a dedicated connectivity binary
sensor indicates that failure. Push-only fields are unavailable until a
notification arrives. They are cleared when the WebSocket disconnects. A
successful poll does not mean every phone or trunk is online.

The vendor guide describes the SNMP CPU field as load average, but UCM6301
firmware 1.0.35.20 presents CPU and memory as percentages on its dashboard
and emits bare numeric strings via SNMP. For this firmware/model, the
integration interprets those values as percentages (range 0–100); for other
firmware, an explicit percent sign is required pending vendor confirmation.
The numeric sensors use one decimal place for display, retaining full precision
for history. Redundant raw disk and known-format CPU/memory diagnostics are
disabled by default on new installations; existing registry choices remain. Unanswered-call counts
are aggregate PBX statistics, not a guaranteed count of missed inbound calls.
The published UCM APIs do not document NAS-style disk SMART/fan/pool health,
device temperature, or a safe reboot/power action. These metrics/actions are
not fabricated and the integration does not scrape private administration CGI
endpoints.

### Experimental real-time events

Enable live PBX event monitoring in Reconfigure to attempt documented WebSocket
subscriptions. The vendor describes reuse of HTTPS session cookies but does
not show a complete cookie-authentication example; subscription compatibility
is **not yet verified on physical UCM firmware**. Polling continues on failure.
A connection status entity shows whether at least one subscription succeeded.
A lost connection clears event-only state and reconnects with backoff.

For call-related notifications, HA emits the event
`grandstream_home_ucm_call` with `entry_id`, `action`, and (when present)
generic `state` and `channel_type`. This is a channel-event feed, not a unique
call counter; a phone call can produce multiple events. No caller names,
dialed numbers, channel identifiers, recordings, or raw payloads are emitted.

## Local call services (explicit opt-in)

Keep the **Enable local call services** checkbox off until local monitoring and
the PBX dial plan have been verified. Services require the specific loaded UCM
device, enabled control on that entry, and admin permission when invoked by a
user. Registered local targets are checked against fresh PBX data; no external
dial API is exposed. Existing PBX forwarding rules may still apply, so test
with known internal phones. Services do not retry call-changing requests.

- `grandstream_home.ucm_dial_extension`: `device_id`, `caller`, `callee`.
  Initiate a call between two distinct registered local extensions.
- `grandstream_home.ucm_transfer_call`: `device_id`, `source_extension`,
  `destination_extension`. Transfer only if the source has exactly one
  connected local channel; ambiguous channels are refused.
- `grandstream_home.ucm_multicast_page`: `device_id`, `caller`,
  `paging_group`. Initiate a preconfigured multicast paging group (API type
  `3way`), not an arbitrary one-way or two-way group.

The integration does not create or modify extensions, call routes, paging
groups, inbound call acceptance, prompts, or recordings.

## Test/rollback

Use a test HA instance if possible. Before replacing an installed custom
component, back up HA and retain the original integration directory/version.
Install the reviewed custom build under `custom_components/grandstream_home`
and restart HA. Confirm existing GDS/GSC/GNS entries still work. Add the UCM
entry with HTTPS only first and confirm PBX identity, firmware, uptime, local
extensions and calls. Check voicemail counts and network failure/unavailability.
Reconfigure to add SNMPv3 and compare readings against the UCM dashboard.
Then enable the experimental push feature and test registration/ringing/call
events, disconnect/reconnect, clearing stale event values, and unload/reload.
Enable call actions last: use two idle local test phones, a test connected
call for transfer, and a preconfigured multicast group where an announcement
will not surprise anyone. Check unknown/external targets are refused.

Rollback: remove only the new UCM entry before restoring the original component
files and restarting. Do not remove existing Grandstream entries. Restore the
previous HACS version or the backup of the component files. No PBX settings are
automatically written by the integration.

## References

- [IPPBX HTTPS API](https://documentation.grandstream.com/knowledge-base/https-api/)
- [IPPBX WebSocket API User Guide](https://documentation.grandstream.com/knowledge-base/ip-pbx-websocket-api-user-guide/)
- [Grandstream IP PBX SNMP Guide](https://documentation.grandstream.com/knowledge-base/ip-pbx-snmp-guide/)
- [UCM630x user manual](https://documentation.grandstream.com/knowledge-base/ucm630x-series-user-manual/)
