# Unified Grandstream Home handset beta

This is a separate follow-on to UCM support, not a replacement for the
tested PBX integration or a change to the upstream UCM pull request.

## Architecture

* UCM owns extension status, registration, voicemail, trunks, PBX health and
  optional call services. Existing UCM config entries and entity IDs remain.
* The UCM coordinator optionally reads `listZeroConfig` every five minutes.
  It exposes the inventory as a diagnostic count and local attributes, and
  suggests enrollment of recognizable physical handset models. This is not a
  registration/online test. No handset is contacted by discovery. The action
  was observed on UCM6301 firmware 1.0.35.20 with a **separate** read-only API
  account; other account permissions and models require validation.
* A physical handset is identified by its MAC, not extension or its DHCP
  address. A phone has its own config entry, credential and HTTP coordinator.
  If an exact MAC+IP inventory match and configured SIP server+extension match
  are available, UCM owns that account's telephony entities. A phone with
  multiple accounts, including a separate provider, retains distinct local
  account data where applicable. Phone and extension devices are deliberately
  not merged: several phones may share an extension, or one phone may have
  several SIP accounts.
* On restart, a confirmed enrollment mapping can be retained while the PBX
  is unavailable, provided the configured PBX and handset account identity
  still agree. Reconfigure after SIP account changes, DHCP changes, or PBX
  replacement. No automatic credential transmission to changed addresses.
* Physical settings are opt-in. Control requests are serialized, restricted
  to a whitelist of exposed settings, range checked and read back; a write
  is never retried after a transport/session failure. Authentication failure
  stops polling and requests reauthentication. No automatic Action URLs,
  ordinary auto-answer, provisioning, reboots or dial commands are added.
* Phone polling uses HTTPS from HA to each opted-in phone (TCP 443, standard
  vendor port). The new beta does not need phone-initiated callbacks or any
  incremental inbound firewall rule. Keep UCM, GDS/GSC and NAS settings intact.

## Install the beta and enroll

1. In HACS / Marketplace select Grandstream Home in the contributor's fork,
   enable pre-releases, choose v1.0.3-beta.15, then restart HA. Retain your normal
   backup and keep beta 4 available for rollback.
2. Verify the existing UCM health, extensions, trunks and SNMP readings.
   Inspect **Zero Config phones** under the UCM device's diagnostics. Discovery
   notifications appear under Settings → Devices & Services. Refresh the browser after
   updating if new setup labels or instructions are missing. If no inventory
   appears, check the existing HTTPS API account permissions and optional
   Discover handsets setting under Reconfigure; do not grant call control or
   admin indiscriminately. A denied action leaves UCM health functioning.
3. Open a discovered phone or manually add a device of type PHONE. Enable the
   handset's HTTPS web interface and enter its existing web credentials.
   Most handsets default to the restricted `user` account. GXV34xx instead
   defaults to the documented API username `gmiadmin`, which uses the existing
   handset administrator password on a physically tested GXV3470. Enrolling
   with this credential grants HA administrator-level access to the API even
   though the integration only makes read requests. If you do not want HA to
   retain this credential, leave the phone in UCM inventory. Never use the UCM
   password. Verify TLS using trusted device certificates if available.
   An independently verified SHA-256 certificate fingerprint can be supplied
   instead of CA verification. Disabling verification is an explicit choice only
   on a trusted isolated LAN.
   Manual enrollment without an existing inventory match uses the WP8x6-style
   API; GXV34xx requires discovery to establish the expected device MAC first.
4. Leave controls **off** initially. The supported handset models report
   available metrics according to capabilities and account permissions.
   Unsupported models are experimental; if the API is incompatible, leave
   them in Zero Config inventory without repeatedly trying credentials.
5. For supported WP826, GRP2602P or GRP2612P, enable controls on Reconfigure
   only after monitoring works. Some properties are unavailable depending on
   firmware and user permissions. Test a reversible setting such as brightness
   once and verify the actual phone. Zero Config may overwrite runtime settings
   at its next provisioning; there are no UCM configuration writes in beta 14.

## Handset web credentials (beta 14)

Enrollment uses a single login form for existing handset web credentials.
No password generation, administrator bootstrap, password-reset endpoint,
or writes to handset or UCM configuration occur during setup.

### GXV34xx

A local diagnostic on a physical GXV3470 confirmed that `gmiadmin` with
the device's existing administrator password can authenticate and read the
vendor API, while the restricted `user` account could log into the normal
web UI but not the API. This is a model/firmware-specific result, not proof
that every GXV34xx firmware behaves identically. The default is therefore
`gmiadmin` for GXV34xx. Its stored credential is administrator-level, not a
read-only role. The adapter restricts its requests to read-only endpoints;
there is no automatic escalation or fallback. The [vendor API guide](https://documentation.grandstream.com/knowledge-base/gxv34xx-web-api-user-guide/)
documents the identity. Physical Home Assistant enrollment subsequently succeeded with certificate verification disabled. Ongoing polling is validated with certificate verification disabled; certificate-pin enrollment still requires physical validation.

### WP820 (legacy Android web API, experimental)

Grandstream publishes a separate [GXV33xx and WP820 Web API guide](https://documentation.grandstream.com/knowledge-base/gxv33xx-wp820-web-api-guide/).
The physical WP820 on firmware 1.0.7.90 returns a numeric challenge from
`/cgi-bin/loginrealm`. Its public `/manager?action=product` identifies WP820.
Unlike GXV34xx, the documented authentication uses an MD5 challenge token.
Its native web client uses a separate SHA-256 challenge, cookie jar and CSRF
header at `/manager`. Physical native login and reads of network, storage
and uptime were confirmed, including a valid MAC field and Wi-Fi-connected
state. Network response contains no signal strength, channel or link speed.
No battery endpoint was identified; the web client has a diagnostic battery
log, not a verified continuous telemetry endpoint.

Enrollment is discovery-only, read-only, and requires the explicitly
selected documented administrator-level API credential. Successful
authentication and exact hardware identity must be established before use.
Public model/challenge, the documented MD5 login, protected account status,
firmware, Android, CPE, hardware revision and uptime were confirmed on physical
firmware 1.0.7.90. WP820 treats percent-encoded colons literally in
`api-values.get`; use the literal delimiter. The authenticated values response
contained empty boot/kernel/recovery/security version fields. Native network and storage requests need the separate authenticated native
session. Exact native MAC must match Zero Config before the external API
login. Home Assistant enrollment succeeded on firmware 1.0.7.90, including the exact discovery MAC match. Six entities were present: connected status, API response time, uptime, Android/CPE versions and Wi-Fi connection state. Native storage fields were returned by the diagnostic but no storage sensor was created on live enrollment; its value format needs further vendor validation.
Battery and Wi-Fi signal statistics are documented on the handset LCD but no
continuous remote endpoint has been verified for these metrics. No unsupported sensors
are created.

### WP825 (legacy web API)

The physical WP825 web application uses form POST requests to
`/cgi-bin/api-get_accounts` with `registered=true`, unlike the WP826-style
GET route. It uses `api.values.get` rather than `config_get` for settings.
A physical WP825 admin login confirmed that the firmware issues
`session-role` and `session-identity` HTTP cookies, in addition to the SID in
the response body. Both cookies are required in subsequent read requests;
using only the newer models' SID cookie was refused. The diagnostic confirmed
successful account and phone status reads and a logout; no credentials or
SIP values were retained. Beta 13 preserves just these two response cookies
in the per-handset client, clears them on fresh login/logout and does not
send them to another host. Both physical WP825 handsets also enrolled successfully with restricted user accounts.
Beta 13 uses only the legacy status routes: no settings read, voicemail,
battery, Wi-Fi sensor or control is exposed until the corresponding API
and response have been validated. Both physical WP825 handsets enrolled successfully using restricted user accounts.

Beta 13 adds read-only uptime, user-partition utilization and database status.
The firmware returns either whole days or hours:minutes for uptime; the sensor
retains that precision as an attribute. Health reads run every five minutes.
The WP825 battery and Wi-Fi status routes from the newer handset API returned
404; these sensors remain intentionally absent. No PBX-owned entities are duplicated.
All handsets expose API request response time. GXV3470 also reports hardware
revision in device info, Android version and CPE version using the existing
authenticated values API. Beta 14 adds the GXV native web status API using a
separate bearer-token session, with the already-enrolled administrator
credential (no additional configuration checkbox). On physical GXV3470
firmware 1.0.5.47 the browser's normal nonce/PBKDF2-HMAC login succeeded
from Home Assistant with a numeric `isWakeup: 0` (a JSON boolean was rejected).
Only `/api/status/network` and `/api/status/system` are polled, every five
minutes. The network response supplies actual RSSI in dBm, connection type,
channel, reported frequency and channel width; system supplies boot, kernel and
security versions. Host, wireless names, BSSIDs, tokens and other identifying
information are not exposed by these sensors. A native-session failure does not
invalidate the primary API; a rejected native login is not retried until reload,
and a replaced native session waits 15 minutes. No automatic switch to an
administrator account for restricted-user enrollments.
The native status interface endpoint returned HTTP 500 and the port-status
endpoint HTTP 400; neither is used. RAM/CPU/storage metrics aren't exposed by
the verified GXV system endpoint. GXV is mains-powered; no battery sensor.
For WP825, the older `api-get_system_status` returns process names and virtual
memory sizes, not battery or Wi-Fi readings; battery, charging state and RSSI
are visible locally on the phone but have no verified HTTP status endpoint.
The newer WP826-style battery and Wi-Fi endpoints returned HTTP 404 on tested
WP825 firmware. No unsupported or fabricated telemetry is created.
Do not switch to admin merely because the legacy endpoint is incompatible.

### Other supported handsets

For a UCM-managed handset without a suitable restricted account:

1. Navigate to Device Management → Zero Config. Edit that individual phone,
   then Advanced → Maintenance. Check **End-user Password**, enter a strong
   unique password, save and update only that phone. The existing account
   is normally named `user`. If the account already has a password, use it
   rather than overwriting it without checking other users.
2. Ensure **Enable User Web Access** is enabled. On GXV34xx, this is under
   System Settings → Security Settings → Web/SSH Access; on WP810/WP822/WP825,
   Maintenance → Security Settings → Security. If no matching Zero Config
   template option is available, P8469=1 enables user web access on the
   verified models, and End-user Password corresponds to P196. Do not
   change P2 (administrator password), SIP credentials, or unrelated devices.
3. Keep HTTPS enabled and use a trusted certificate or an independently
   verified SHA-256 certificate fingerprint. After provisioning completes,
   enroll the handset using the restricted web login. The integration verifies
   that the login works and required reads are available. Do not repeatedly
   attempt invalid credentials or automatically fall back to admin.

The official [Zero Config guide](https://documentation.grandstream.com/knowledge-base/zero-config-guide/)
and the [GXV34xx release notes](https://firmware.grandstream.com/Release_Note_GXV34xx_1.0.5.26.pdf#page=19)
describe these device-side options. The public UCM HTTPS API does not document
credential retrieval or template writes. Keep all credentials out of shared
screenshots, logs and support tickets.

## HTTPS certificate troubleshooting

Certificate trust failures, pin mismatches and other TLS handshake errors
are reported separately from authentication. Self-signed handset certificates
or certificates issued for a different hostname may fail normal validation.
Keep verification enabled and install a certificate trusted by HA, or supply
a SHA-256 certificate fingerprint verified independently against the handset.
An explicit pin takes precedence over the normal CA/hostname check, so the
verification switch may stay enabled. A mismatch stops the request without
retrying or falling back to unverified TLS. Never accept a replacement
fingerprint without independently verifying the device and new certificate.

## Deleted PBX extensions

Configured but unregistered extensions remain visible. An extension deleted
at the PBX is retired from HA after two successful complete nonempty
extension inventory polls confirm its absence. Failed, incomplete, malformed
or empty inventories never trigger automatic removal. Manual device removal
is available only after a fresh complete inventory confirms the extension
is absent. Recreated extensions can be discovered again. Review automations
that referenced a genuinely deleted extension.

## Compatibility and limitations

| Models | Handset support | Evidence |
| --- | --- | --- |
| WP826, GRP2602P, GRP2612P | Polling, opt-in display and sound controls | Reference project tested its own implementation; this port tested with synthetic API fixtures only |
| GXV3450/3470/3480 firmware 1.0.5.35+ | Experimental documented read-only HTTPS API: uptime, firmware, account status, standalone phone status | Vendor API documentation and synthetic responses; physical GXV3470 API authentication and reads confirmed via local diagnostic; HA enrollment and polling confirmed; GXV3470 native network and firmware metrics verified from HA |
| WP825 and other models with a matching WP8x6-style API | Experimental read-only monitoring; no settings-control writes | Two physical WP825 handsets on 1.0.11.83 enrolled with restricted user accounts; connection, local health and storage verified. Wi-Fi and battery endpoints returned 404. |
| WP820 firmware 1.0.7.90 | Experimental read-only Android API; no control writes | Physical native and external logins, exact MAC, account status, uptime, firmware and Wi-Fi-connected state verified during HA enrollment. No battery/RSSI or live storage entity. |
| Older GXV, GHP and other models without compatible API | UCM inventory; direct enrollment may fail safely | Model-specific adapters need separate validation |

The limited user role cannot read live battery percentage on the WP826
reference firmware. No low-battery event sensor is created without a
reliable data source. Phone webhooks are deliberately not included in this
beta; UCM WSS remains optional/experimental. No caller names, numbers or
call history are emitted by this port. On GXV, session termination prompts
reauthentication rather than blindly retrying. Vendor guide does not
document an external API logout endpoint for GXV: the local session is closed.

The direct handset API client was adapted from the MIT-licensed
[ha-grandstream-phone](https://github.com/eklundjon/ha-grandstream-phone)
at commit 921436f9fc1594a28de10fbcbf7867572fed1d53. See
`custom_components/grandstream_home/LICENSE-handset-MIT.txt`. The WP8x6 HTTP client contains code adapted from Jon Eklund's project, and its model-specific P-value/setting mappings and protocol findings informed this port. The UCM inventory/discovery, PBX account ownership and deduplication, entity lifecycle, TLS diagnostics, WP825 compatibility work, GXV34xx and WP820 adapters, and health extensions were implemented for Grandstream Home. The original MIT copyright and permission notice is retained. GXV authentication and reads
follow the [vendor guide](https://documentation.grandstream.com/knowledge-base/gxv34xx-web-api-user-guide/).
The reference project remains independent; no claim of endorsement.

## Vendor API gaps and requested improvements

The following are limitations of the observed APIs, not artificial
Home Assistant sensor defaults. Please confirm whether there are supported
alternatives or expose consistent read-only endpoints:

* **Cordless handset health:** battery percentage, charging state, battery
  temperature (where reported locally), connected Wi-Fi RSSI in dBm, channel,
  band/frequency and link quality. WP820 and WP825 display battery and signal
  locally but no passive remote endpoint was verified. WP825 returns HTTP 404
  for the newer WP8x6 battery and Wi-Fi endpoints. WP820's native network
  response has connection status but no signal strength; its diagnostic
  battery log is not a continuous health interface.
* **Consistent identity and system health:** stable MAC, product, firmware,
  uptime with units, storage totals/free with units and boot/kernel/security
  versions across firmware families. WP820's external values API returned
  empty boot/kernel/recovery/security fields; native storage was readable
  but not exposed in HA because its live value format has not been validated.
  WP825's legacy system status route returns process names and virtual memory,
  not aggregate health. GXV34xx's verified native health routes do not expose
  CPU/RAM/storage.
* **Consistent least-privilege API access:** restricted handset accounts can
  read appropriate health endpoints without administrator-backed credentials.
  GXV3470 and WP820 required the vendor-documented administrator-backed API
  account on tested devices, whereas both WP825s worked with restricted users.
  Separate external/native authentication schemes, cookies, token renewal,
  firmware-dependent response shapes and lockouts should be documented.
* **Event notifications:** a stable supported local health/event API with
  typed payloads and documented lifecycle. This contribution uses polling
  and does not install phone webhooks or change existing phone settings.

## Network

UCM-only discovery requires only the existing UCM HTTPS API access. For
direct monitoring, add a separate internal policy permitting **only** HA to
the selected handset(s) on their verified HTTPS management port (443 by
default). Do not broaden the existing UCM policy or add a reverse policy;
stateful return traffic is covered. No NAT or internet exposure is needed.
On a segmented LAN, provision and test one handset at a time.

## Rollback

Reconfigure UCM to turn off handset discovery. Remove or disable handset
entries to stop polling; no device callbacks are installed. If you changed handset credentials manually, manage them through the UCM
or handset configuration; removing an HA entry does not undo a password change.
Beta 5 does not support SHA-256 pin enrollment; keep beta 13 or reconfigure
using the trusted certificate path before proceeding with a downgrade. Before downgrading to beta 4 remove the new phone
entries (the older version does not recognize PHONE); existing UCM, GDS/GSC
and NAS entries are untouched.

## Automated validation

The beta uses the existing UCM regression tests plus synthetic tests covering
handset enrollment, mixed-PBX account ownership, no duplicate phone/extension
telemetry, authentication/MAC validation, certificate and redirect policy,
write read-back and no replay, UCM permission denial isolation, documented
GXV challenge-response and uptime, single-step existing-credential enrollment, certificate pins,
safe extension retirement,
and setup/unload across all new platforms.
140 tests passed with PySNMP 7.1.27 and 7.1.38. The hardware-validated models are identified in the compatibility table above; other models and optional settings-control writes remain synthetic-test-only.
