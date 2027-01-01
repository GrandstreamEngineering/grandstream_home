"""WP820 legacy Android adapter.

Vendor documented external API uses a signed numeric challenge and MD5 token.
The physical WP820 native browser uses SHA-256 and a CSRF token at /manager.
Only the observed read-only status actions are permitted.
https://documentation.grandstream.com/knowledge-base/gxv33xx-wp820-web-api-guide/
"""

from __future__ import annotations

import hashlib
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
from .phone_gxv import GXVClient, native_network_metrics, native_system_metrics

WP820_MODELS = frozenset({"WP820"})
VALUE_KEYS = (
    "mac:mac_addr:vendor_name:68:hw_rev:and_rev:cpe_version:"
    "boot_rev:kernel_rev:recovery_rev:security_version"
)


def wp820_challenge(value: Any) -> str:
    """A signed decimal challenge is used on physical firmware."""
    if type(value) not in {str, int} or not re.fullmatch(r"-?\d{1,32}", str(value)):
        raise CannotConnect("Invalid WP820 authentication challenge")
    return str(value)


def wp820_secret(username: str, password: str, challenge: Any) -> str:
    """The external WP820 API's documented MD5 challenge token."""
    return hashlib.md5(
        f"{username}:{wp820_challenge(challenge)}:{password}".encode(),
        usedforsecurity=False,
    ).hexdigest()


def wp820_native_secret(password: str, challenge: Any) -> tuple[str, str]:
    """Native web SHA-256 hashes both username+challenge and password+challenge."""
    prefix = f"admin:{wp820_challenge(challenge)}"
    return (
        hashlib.sha256(prefix.encode()).hexdigest(),
        hashlib.sha256(f"{prefix}:{password}".encode()).hexdigest(),
    )


def wp820_fields(raw: str) -> dict[str, str]:
    """Parse the vendor's CRLF key=value response, without exposing values."""
    return dict(line.split("=", 1) for line in raw.splitlines() if "=" in line)


def wp820_health(values: Any) -> dict[str, str]:
    """Project only firmware health fields, never private configuration."""
    if not isinstance(values, dict):
        return {}
    result = native_system_metrics(values)
    for key, target in (
        ("hw_rev", "hardware_revision"),
        ("and_rev", "android_version"),
        ("cpe_version", "cpe_version"),
        ("recovery_rev", "recovery_version"),
    ):
        value = values.get(key)
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9. _+-]{1,32}", value):
            result[target] = value
    return result


def wp820_storage(body: Any) -> dict[str, float]:
    """Compute only when both reported numeric capacities have matching units."""
    if not isinstance(body, dict):
        return {}
    pair = []
    for key in ("InternalTotal", "InternalFree"):
        val = body.get(key)
        if type(val) not in {str, int, float} or not (
            match := re.fullmatch(
                r"\s*(\d+(?:\.\d+)?)\s*([KMGT]?i?B)?\s*", str(val), re.IGNORECASE
            )
        ):
            return {}
        pair.append((float(match.group(1)), (match.group(2) or "").upper()))
    (total, total_unit), (free, free_unit) = pair
    if not total or total_unit != free_unit or not 0 <= free <= total:
        return {}
    return {"user_space_used": round(100 * (total - free) / total, 1)}


class WP820IdentityMismatch(InvalidAuth):
    """The authenticated native MAC differs from discovery."""


class WP820Client(GXVClient):
    """Dual-session read-only WP820 client, reusing external account/uptime parsing."""

    async def _manager(self, action: str, *, params=None) -> str:
        if action not in {
            "productinfo",
            "loginrealm",
            "login",
            "network",
            "getstorageinfo",
        }:
            raise ValueError("Unsupported WP820 native action")
        headers = {
            "Accept": "*/*",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": base_url(self.host) + "/",
        }
        if self._native_token:
            headers["X-CREST-XSRF-TOKEN"] = self._native_token
        try:
            async with self._native_session.get(
                base_url(self.host) + "/manager",
                params={"action": action, **(params or {})},
                ssl=self.verify_ssl,
                headers=headers,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=8),
            ) as response:
                if response.status in {401, 403, 423}:
                    raise InvalidAuth("WP820 native session rejected")
                if response.status != 200:
                    raise CannotConnect(f"WP820 native HTTP {response.status}")
                raw = await response.text()
                token = response.headers.get("X-CREST-XSRF-TOKEN")
                if token and re.fullmatch(r"[A-Za-z0-9_.+/-]{8,4096}={0,2}", token):
                    self._native_token = token
                return raw
        except aiohttp.ServerFingerprintMismatch:
            raise HandsetFingerprintMismatch() from None
        except aiohttp.ClientConnectorCertificateError:
            raise HandsetCertificateError() from None
        except aiohttp.ClientSSLError:
            raise HandsetTLSError() from None
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise CannotConnect("WP820 native HTTPS request failed") from None

    async def _native_network(self) -> dict:
        raw = await self._manager("network")
        try:
            data = json.loads(raw)
        except ValueError:
            raise InvalidAuth("WP820 native network read rejected") from None
        if not isinstance(data, dict):
            raise CannotConnect("WP820 invalid native network response")
        if normalize_mac(str(data.get("mac") or "")) != self.expected_mac:
            raise WP820IdentityMismatch("WP820 hardware identity could not be verified")
        return data

    async def _native_login_wp820(self) -> dict:
        product = wp820_fields(await self._manager("productinfo"))
        if (
            product.get("Product") != "WP820"
            or product.get("authType") != "0"
            or product.get("Vendor") != "Grandstream Networks, Inc."
            or product.get("Response", "").lower() != "success"
        ):
            raise InvalidAuth("WP820 product identity or authentication mode mismatch")
        realm = await self._manager("loginrealm", params={"time": int(time() * 1000)})
        username, secret = wp820_native_secret(self._password, realm)
        result = wp820_fields(
            await self._manager(
                "login",
                params={
                    "Username": username,
                    "Secret": secret,
                    "t": "sha",
                    "src": "web",
                },
            )
        )
        if (
            result.get("Response", "").lower() != "success"
            or result.get("Needchange", "").lower() in {"1", "true", "yes"}
            or not self._native_token
        ):
            raise InvalidAuth("WP820 native login not verified")
        return await self._native_network()

    async def _external_challenge(self) -> str:
        try:
            async with self.session.get(
                base_url(self.host) + "/cgi-bin/loginrealm",
                ssl=self.verify_ssl,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status != 200:
                    raise CannotConnect(f"WP820 challenge HTTP {response.status}")
                return wp820_challenge((await response.text()).strip())
        except aiohttp.ServerFingerprintMismatch:
            raise HandsetFingerprintMismatch() from None
        except aiohttp.ClientConnectorCertificateError:
            raise HandsetCertificateError() from None
        except aiohttp.ClientSSLError:
            raise HandsetTLSError() from None
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise CannotConnect("WP820 HTTPS request failed") from None

    async def async_login(self) -> LoginInfo:
        if self.authenticated and self.login_info:
            return self.login_info
        if (
            not self.expected_mac
            or self.username != "gmiadmin"
            or self._password == "admin"
        ):
            raise InvalidAuth(
                "WP820 requires discovered identity and documented account"
            )
        network = await self._native_login_wp820()
        self._network_health = native_network_metrics(network)
        # The native authenticated MAC must match discovery before using the
        # external API. Some external values are empty on this firmware.
        realm = await self._external_challenge()
        secret = wp820_secret(self.username, self._password, realm)
        await self._get(
            "login", {"Username": self.username, "Secret": secret}, login=True
        )
        result = await self._get("api-values.get", {"request": VALUE_KEYS})
        body = result.get("body")
        if result.get("response") != "success" or not isinstance(body, dict):
            raise InvalidAuth("WP820 protected values read failed")
        macs = {
            mac
            for key in ("mac", "mac_addr")
            if (mac := normalize_mac(str(body.get(key) or "")))
        }
        if macs - {self.expected_mac}:
            raise InvalidAuth("WP820 external hardware identity mismatch")
        if str(body.get("vendor_name", "")).lower() != "grandstream":
            raise InvalidAuth("WP820 authenticated manufacturer could not be verified")
        version = str(body.get("68", ""))
        if not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", version):
            raise CannotConnect("WP820 did not report a firmware version")
        await self.async_get_accounts()
        self.health_info = wp820_health(body)
        self.login_info = LoginInfo(self.expected_mac, version, None, False)
        self.authenticated = True
        return self.login_info

    async def async_get_native_health(self) -> dict[str, Any]:
        """Poll native health without risking the independently authenticated API."""
        result = dict(self.health_info)
        if (
            not self.authenticated
            or self._native_blocked
            or monotonic() < self._native_retry_after
        ):
            return result
        if self._native_token is None:
            try:
                network = await self._native_login_wp820()
            except GrandstreamError:
                # Refuse repeated native login failures, independently of PBX/API status.
                self._native_blocked = True
                return result
        else:
            try:
                network = await self._native_network()
            except WP820IdentityMismatch:
                self._native_blocked = True
                return result
            except InvalidAuth:
                self._native_token = None
                self._native_retry_after = monotonic() + 900
                # Preserve setup data only until the first sample; never publish stale
                # network telemetry indefinitely or interrupt a human browser session.
                result.update(getattr(self, "_network_health", {}))
                self._network_health = {}
                return result
            except GrandstreamError:
                return result
        self._network_health = {}
        result.update(native_network_metrics(network))
        try:
            raw = await self._manager("getstorageinfo")
            try:
                storage = json.loads(raw)
            except ValueError:
                storage = wp820_fields(raw)
            result.update(wp820_storage(storage))
        except InvalidAuth:
            self._native_token = None
            self._native_retry_after = monotonic() + 900
        except GrandstreamError:
            pass
        return result
