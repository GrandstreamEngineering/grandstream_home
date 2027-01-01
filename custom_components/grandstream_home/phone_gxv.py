"""Read-only GXV34xx adapter based on the vendor's documented HTTPS API.

https://documentation.grandstream.com/knowledge-base/gxv34xx-web-api-user-guide/
The native web status adapter uses a separate authenticated session to read
network and system health. No call-control, contact, provisioning or settings
changes are made.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from time import monotonic, time
from typing import Any

import aiohttp

from .phone_api import (
    CannotConnect,
    GrandstreamError,
    HandsetCertificateError,
    HandsetFingerprintMismatch,
    HandsetTLSError,
    InvalidAuth,
    LoginInfo,
    base_url,
    normalize_mac,
)

GXV_MODELS = frozenset({"GXV3450", "GXV3470", "GXV3480"})
MIN_FIRMWARE = (1, 0, 5, 35)
READS = {
    "loginrealm",
    "login",
    "api-values.get",
    "api-get_accounts",
    "api-get_time",
    "api-get_phone_status",
}


def gxv_secret(username: str, password: str, realm: str, rand: str, mac: str) -> str:
    derived = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), bytes.fromhex(rand), 10000
    )
    mac_digest = hashlib.sha256(mac.encode()).digest()
    signed = hmac.new(mac_digest, derived, hashlib.sha256).hexdigest()
    return hashlib.sha256(f"{username}:{realm}:{signed}".encode()).hexdigest()


def uptime_seconds(value: Any) -> int | None:
    if not isinstance(value, str):
        return None
    match = re.fullmatch(
        r"\s*(\d+)\s*days?,\s*(\d+)\s*hours?,\s*(\d+)\s*minutes?,\s*(\d+)\s*seconds?\s*",
        value,
    )
    if not match:
        return None
    day, hour, minute, second = map(int, match.groups())
    if hour >= 24 or minute >= 60 or second >= 60:
        return None
    return day * 86400 + hour * 3600 + minute * 60 + second


def _native_int(value: Any, low: int, high: int) -> int | None:
    if type(value) not in {int, str} or not re.fullmatch(r"-?\d{1,5}", str(value)):
        return None
    number = int(value)
    return number if low <= number <= high else None


def native_network_metrics(body: Any) -> dict[str, Any]:
    """Project only verified GXV network health; omit all addressing and SSIDs."""
    if not isinstance(body, dict):
        return {}
    wifi = _native_int(body.get("wifistatus"), 0, 1)
    wired = _native_int(body.get("ethstatus"), 0, 1)
    result: dict[str, Any] = {}
    if wifi is not None and wired is not None:
        result["network_connection"] = {
            (1, 0): "Wi-Fi",
            (0, 1): "Ethernet",
            (1, 1): "Wi-Fi and Ethernet",
            (0, 0): "Disconnected",
        }[wifi, wired]
    details = body.get("wifi")
    if wifi != 1 or not isinstance(details, dict):
        return result
    if (signal := _native_int(details.get("sq"), -127, -1)) is not None:
        result["wifi_rssi"] = signal
        attributes = {}
        for key, label, low, high in (
            ("channel", "channel", 1, 233),
            ("frequency", "frequency_mhz", 2300, 7125),
            ("bandwidth", "channel_width_mhz", 20, 320),
        ):
            if (value := _native_int(details.get(key), low, high)) is not None:
                attributes[label] = value
        result["wifi_details"] = attributes
    return result


def native_system_metrics(body: Any) -> dict[str, str]:
    """Expose firmware versions, not serial numbers, MACs, or personal data."""
    if not isinstance(body, dict):
        return {}
    result = {}
    for key, name in (
        ("boot_rev", "boot_version"),
        ("kernel_rev", "kernel_version"),
        ("security_version", "security_version"),
    ):
        value = body.get(key)
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9. _+-]{1,32}", value):
            result[name] = value
    return result


class GXVClient:
    """Use a dedicated per-device cookie jar, without forwarding redirects."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        username: str,
        password: str,
        *,
        verify_ssl: bool | aiohttp.Fingerprint,
        expected_mac: str,
        native_session: aiohttp.ClientSession | None = None,
    ):
        self.session, self.host = session, host
        self.username, self._password = username, password
        self.verify_ssl, self.expected_mac = verify_ssl, expected_mac
        self.login_info = None
        self.health_info: dict[str, str] = {}
        self.authenticated = False
        self._native_session = native_session or session
        self._native_token: str | None = None
        self._native_blocked = False
        self._native_retry_after = 0.0

    async def _native_request(
        self, method: str, path: str, *, params=None, payload=None
    ):
        """Use the ordinary GXV web login and a fixed read-only route allowlist."""
        if (method, path) not in {
            ("GET", "/api/sysinfo/basic"),
            ("GET", "/api/auth/nonce"),
            ("POST", "/api/auth/login"),
            ("GET", "/api/status/network"),
            ("GET", "/api/status/system"),
        }:
            raise ValueError("Unsupported native handset action")
        base = base_url(self.host)
        headers = {
            "Origin": base,
            "Referer": base + "/login",
            "Accept": "application/json, text/plain, */*",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
        }
        if self._native_token:
            headers["Authorization"] = "Bearer " + self._native_token
            headers["Referer"] = base + "/manage/status_network"
        kwargs: dict[str, Any] = {}
        if payload is not None:
            headers["Content-Type"] = "application/json"
            kwargs["data"] = json.dumps(payload, separators=(",", ":"))
        elif path == "/api/auth/nonce":
            headers["Content-Type"] = "application/json"
        try:
            async with self._native_session.request(
                method,
                base + path,
                params={**(params or {}), "time": int(time() * 1000)},
                headers=headers,
                ssl=self.verify_ssl,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=8),
                **kwargs,
            ) as response:
                if response.status in {400, 401, 403, 423}:
                    raise InvalidAuth("Native GXV session rejected")
                if response.status not in {200, 201}:
                    raise CannotConnect(f"Native GXV HTTP {response.status}")
                data = await response.json(content_type=None)
        except aiohttp.ServerFingerprintMismatch:
            raise HandsetFingerprintMismatch() from None
        except aiohttp.ClientConnectorCertificateError:
            raise HandsetCertificateError() from None
        except aiohttp.ClientSSLError:
            raise HandsetTLSError() from None
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise CannotConnect("Native GXV HTTPS request failed") from None
        if (
            not isinstance(data, dict)
            or data.get("statusCode") != 200
            or not isinstance(data.get("data"), dict)
        ):
            raise CannotConnect("Native GXV invalid status response")
        return data["data"]

    async def _native_login(self) -> None:
        # The documented gmiadmin API login uses the existing handset admin password.
        # Do not attempt a privileged login when enrolled with a restricted account.
        if self.username not in {"gmiadmin", "admin"} or not self.authenticated:
            raise InvalidAuth("Native GXV administrator credential not enrolled")
        basic = await self._native_request("GET", "/api/sysinfo/basic")
        mac, model = basic.get("mac"), basic.get("product")
        if (
            not isinstance(mac, str)
            or normalize_mac(mac) != self.expected_mac
            or model not in GXV_MODELS
        ):
            raise InvalidAuth("Native GXV identity mismatch")
        nonce = await self._native_request(
            "GET", "/api/auth/nonce", params={"username": "admin"}
        )
        realm, rand = nonce.get("nonce"), nonce.get("rand")
        if (
            not isinstance(realm, str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]{32}", realm)
            or not isinstance(rand, str)
            or not re.fullmatch(r"[0-9A-Fa-f]{16}", rand)
        ):
            raise CannotConnect("Native GXV invalid challenge")
        secret = gxv_secret("admin", self._password, realm, rand, mac)
        # Firmware rejects a JSON boolean here. Use integer 0, as its browser does.
        response = await self._native_request(
            "POST",
            "/api/auth/login",
            payload={"username": "admin", "password": secret, "isWakeup": 0},
        )
        token = response.get("token")
        if (
            response.get("needChange")
            or not isinstance(token, str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]{16,4096}", token)
        ):
            raise InvalidAuth("Native GXV login not verified")
        self._native_token = token

    async def async_get_native_health(self) -> dict[str, Any]:
        """Read native metrics without interfering with the documented API session."""
        if (
            self._native_blocked
            or monotonic() < self._native_retry_after
            or self.username not in {"gmiadmin", "admin"}
        ):
            return {}
        if self._native_token is None:
            try:
                await self._native_login()
            except GrandstreamError:
                # Never automatically repeat a failed login (including ambiguous
                # transport failures) and never mark the external PBX/phone API down.
                self._native_blocked = True
                return {}
        result: dict[str, Any] = {}
        for path, parse in (
            ("/api/status/network", native_network_metrics),
            ("/api/status/system", native_system_metrics),
        ):
            try:
                result.update(parse(await self._native_request("GET", path)))
            except InvalidAuth:
                # A real human using the device can replace the native session.
                # Give them 15 minutes before starting a new normal session.
                self._native_token = None
                self._native_retry_after = monotonic() + 900
                break
            except GrandstreamError:
                continue
        return result

    async def _get(self, endpoint: str, params=None, *, login=False):
        if endpoint not in READS:
            raise ValueError("Unsupported handset action")
        try:
            async with self.session.get(
                f"{base_url(self.host)}/cgi-bin/{endpoint}",
                params=params,
                ssl=self.verify_ssl,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as response:
                if response.status in {401, 403}:
                    raise InvalidAuth(
                        "Handset rejected authentication; no automatic retry"
                    )
                if response.status != 200:
                    raise CannotConnect(f"GXV API HTTP {response.status}")
                if login:
                    # The guide illustrates the login body as an image. Verify
                    # authentication using required authenticated READs instead.
                    await response.read()
                    return None
                data = await response.json(content_type=None)
        except aiohttp.ServerFingerprintMismatch:
            raise HandsetFingerprintMismatch() from None
        except aiohttp.ClientConnectorCertificateError:
            raise HandsetCertificateError() from None
        except aiohttp.ClientSSLError:
            raise HandsetTLSError() from None
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise CannotConnect("GXV HTTPS request failed") from None
        if not isinstance(data, dict):
            raise CannotConnect("GXV API returned invalid response")
        if (
            data.get("response") in {"unauthorized", "error"}
            or data.get("body") == "unauthorized"
        ):
            raise InvalidAuth("GXV API rejected session; reauthenticate")
        return data

    async def async_login(self) -> LoginInfo:
        if self.authenticated and self.login_info:
            return self.login_info
        challenge = await self._get("loginrealm")
        mac, realm, rand = (challenge.get(k) for k in ("mac", "realm", "rand"))
        if (
            not all(isinstance(x, str) for x in (mac, realm, rand))
            or normalize_mac(mac) != self.expected_mac
        ):
            raise InvalidAuth("GXV handset identity mismatch")
        if (
            not re.fullmatch(r"[0-9A-Fa-f]{2,256}", rand)
            or len(rand) % 2
            or len(realm) > 256
        ):
            raise CannotConnect("Invalid GXV authentication challenge")
        secret = gxv_secret(self.username, self._password, realm, rand, mac)
        await self._get(
            "login", {"Username": self.username, "Secret": secret}, login=True
        )
        response = await self._get(
            "api-values.get", {"request": "68:vendor_name:hw_rev:and_rev:cpe_version"}
        )
        body = response.get("body")
        if (
            response.get("response") != "success"
            or not isinstance(body, dict)
            or str(body.get("vendor_name", "")).lower() != "grandstream"
        ):
            raise InvalidAuth("GXV login verification failed")
        version = str(body.get("68", ""))
        if (
            not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", version)
            or tuple(map(int, version.split("."))) < MIN_FIRMWARE
        ):
            raise CannotConnect("GXV firmware below required 1.0.5.35")
        # Account status is explicitly authenticated, unlike some public info.
        await self.async_get_accounts()
        # Public firmware status keys checked against a physical GXV3470.
        # Retain a narrow projection only; never expose account or network values.
        for key, target in (
            ("hw_rev", "hardware_revision"),
            ("and_rev", "android_version"),
            ("cpe_version", "cpe_version"),
        ):
            value = body.get(key)
            if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9. _-]{1,32}", value):
                self.health_info[target] = value
        self.login_info = LoginInfo(mac, version, None, False)
        self.authenticated = True
        return self.login_info

    async def async_get_accounts(self):
        data = await self._get("api-get_accounts")
        if data.get("result", data.get("response")) != "success" or not isinstance(
            data.get("body"), list
        ):
            raise InvalidAuth("GXV account-status authentication failed")
        return data["body"]

    async def async_get_uptime(self):
        data = await self._get("api-get_time")
        elapsed = uptime_seconds(data.get("uptime"))
        if elapsed is None:
            raise CannotConnect("GXV returned invalid uptime")
        return elapsed

    async def async_get_phone_status(self):
        data = await self._get("api-get_phone_status")
        status = data.get("body")
        return (
            status
            if data.get("response") == "success" and isinstance(status, str)
            else None
        )

    async def async_logout(self):
        # No documented logout endpoint in the external API. Close the isolated
        # session/cookies and allow firmware to expire it.
        self.authenticated = False
        # Never log out a human browser session. The isolated native token
        # is discarded locally and expires on the handset.
        self._native_token = None
        self.session.cookie_jar.clear()
