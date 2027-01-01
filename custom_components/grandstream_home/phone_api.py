# Adapted from Jon Eklund's MIT-licensed ha-grandstream-phone. See LICENSE-handset-MIT.txt.
"""HTTPS client for the Grandstream WP8x6 handset web API.

Everything that talks to a handset lives here. The protocol was worked out from
the handset's own web UI (firmware 1.0.3.35) and verified against a WP826:

* Login is challenge-response. ``POST /cgi-bin/access`` with
  ``access=sha256(username)`` returns a nonce; ``POST /cgi-bin/dologin`` with
  the plain username and ``sha256(password + nonce)`` returns a session id
  (``sid``). The handset locks the account after five failed logins, so a
  rejected password is never retried here.
* Form POSTs are refused (bare HTML 403) without a same-origin ``Referer``.
* On WP8x6, only the ``sid`` cookie is needed on later requests. It is sent explicitly,
  so the client works on Home Assistant's shared session.
* Settings are read with ``GET /cgi-bin/config_get?pvalues=...`` and written
  with ``PUT /cgi-bin/config_update``. Keys are P-numbers without the ``P``
  (``"334"``), runtime values with a leading colon (``":dnd"``), or a few text
  names (``"sp_vol"``).
* The handset silently ignores some writes (settings the account's role may not
  change, over-length values) while still answering "success", so every write
  is read back.
* An expired session shows up as HTTP 401 on ``api-*`` endpoints but as a
  ``{"status": "session-expired"}`` body on ``config_get``. WP826 firmware
  1.0.1.71 and the GRP2612P (1.0.13.122) instead answer ``config_get`` as usual with every value empty, so each read
  also asks for a setting that is never empty and checks it.
* With the screen dark, Wi-Fi power save can stall the TLS handshake, so
  transport errors are retried once.
* Another login can end our session: on 1.0.3.35 and 1.0.1.71 a second login
  on the same account does, on 1.0.1.87 a logout from another session on it does. With a
  ``takeover_window``, a session that dies that soon after a successful
  request raises ``SessionTakenOver`` instead of logging straight back in,
  which would end the other session in turn.
* The GRP2612P (1.0.13.122) ends every session 10 minutes after login, however
  busy it is. A session that dies at that age is taken as expired instead.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from http.cookies import Morsel
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

# Generous: a handset in Wi-Fi power save can take several seconds to answer.
DEFAULT_TIMEOUT = aiohttp.ClientTimeout(total=20)

ROLE_ADMIN = "admin"
ROLE_USER = "user"

# Older GWT-based WP825 firmware uses form POST status calls, not WP8x6 GET.
LEGACY_STATUS_MODELS = frozenset({"WP825"})
_LEGACY_SESSION_COOKIES = ("session-role", "session-identity")

_WRONG_PASSWORD = re.compile(r"^wrong(\d*)$")

# LCD brightness: a setting every model and firmware seen has and never leaves
# empty. Read with every config_get to spot a dead session.
_SESSION_PROBE_KEY = "334"

# The GRP2612P's fixed session lifetime, in seconds, and how far off it an
# expiry may look (request time, rounding).
_SESSION_LIFETIME = 600
_SESSION_LIFETIME_SLACK = 10


class GrandstreamError(Exception):
    """Base class for handset API errors."""


class CannotConnect(GrandstreamError):
    """The handset could not be reached or gave an unusable answer."""


class HandsetCertificateError(CannotConnect):
    """The peer certificate failed normal trust or hostname validation."""

    def __init__(self):
        super().__init__("Handset TLS certificate verification failed")


class HandsetFingerprintMismatch(CannotConnect):
    """The peer certificate differs from the independently verified pin."""

    def __init__(self):
        super().__init__("Handset TLS certificate fingerprint mismatch")


class HandsetTLSError(CannotConnect):
    """The HTTPS handshake failed for another TLS reason."""

    def __init__(self):
        super().__init__("Handset TLS handshake failed")


class InvalidAuth(GrandstreamError):
    """The handset rejected the credentials."""

    def __init__(self, reason: str, attempts_left: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.attempts_left = attempts_left


class AccountLocked(GrandstreamError):
    """Too many failed logins; the handset refuses logins for a while."""

    def __init__(self, minutes: int | None = None) -> None:
        super().__init__(
            f"account locked for {minutes} minutes" if minutes else "account locked"
        )
        self.minutes = minutes


class PermissionDenied(GrandstreamError):
    """A fresh session was still refused: the account's role lacks access."""


class WriteRejected(GrandstreamError):
    """The handset accepted a write but the values did not change."""

    def __init__(self, keys: Iterable[str]) -> None:
        self.keys = sorted(keys)
        super().__init__(f"handset did not apply: {', '.join(self.keys)}")


class SessionTakenOver(GrandstreamError):
    """The session ended moments after it was last used: another login took it."""


class _SessionExpired(Exception):
    """Internal: the request needs a fresh login."""


@dataclass(frozen=True)
class LoginInfo:
    """What the handset reports about itself and the session at login."""

    mac: str
    firmware: str
    role: str | None
    default_password: bool


def normalize_mac(value: str) -> str | None:
    """Normalize an authenticated or provisioned hardware identity."""
    mac = value.replace(":", "").replace("-", "").upper()
    return (
        mac
        if re.fullmatch(r"[0-9A-F]{12}", mac) and mac not in {"0" * 12, "F" * 12}
        else None
    )


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _role_from(reported: str, sid: str) -> str | None:
    """The WP826 reports the role as sha256(role + sid), the GRP2612P as is."""
    for role in (ROLE_ADMIN, ROLE_USER):
        if reported in (role, _sha256(role + sid)):
            return role
    return None


def base_url(host: str) -> str:
    """The handset's web interface, with a bare IPv6 address in brackets."""
    try:
        ipaddress.IPv6Address(host)
    except ValueError:
        return f"https://{host}"
    return f"https://[{host}]"


async def async_get_model_info(
    session: aiohttp.ClientSession,
    host: str,
    timeout: aiohttp.ClientTimeout = DEFAULT_TIMEOUT,
    *,
    verify_ssl: bool | aiohttp.Fingerprint = True,
) -> dict[str, Any]:
    """Fetch the handset's model definition. No login needed.

    Returns the parsed ``/json/configs/model.define.js`` document, which carries
    ``model``, ``vendor_name`` and a ``defines`` map of feature flags.
    """
    url = f"{base_url(host)}/json/configs/model.define.js"
    for attempt in range(2):
        try:
            async with session.get(
                url, ssl=verify_ssl, timeout=timeout, allow_redirects=False
            ) as resp:
                if resp.status != 200:
                    raise CannotConnect(f"model probe HTTP {resp.status}")
                data = await resp.json(content_type=None)
        except aiohttp.ServerFingerprintMismatch:
            raise HandsetFingerprintMismatch() from None
        except aiohttp.ClientConnectorCertificateError:
            raise HandsetCertificateError() from None
        except aiohttp.ClientSSLError:
            raise HandsetTLSError() from None
        except (aiohttp.ClientError, TimeoutError, ValueError):
            if attempt == 0:
                _LOGGER.debug("Handset model probe failed; retrying once")
                continue
            raise CannotConnect("model probe failed") from None
        if not isinstance(data, dict) or "model" not in data:
            raise CannotConnect("unexpected model definition")
        return data
    raise AssertionError("unreachable")


class GrandstreamClient:
    """One authenticated session with one handset."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        username: str,
        password: str,
        timeout: aiohttp.ClientTimeout = DEFAULT_TIMEOUT,
        *,
        verify_ssl: bool | aiohttp.Fingerprint = True,
        takeover_window: float | None = None,
        expected_mac: str | None = None,
        clock: Callable[[], float] | None = None,
        legacy_status: bool = False,
    ) -> None:
        self._session = session
        self._verify_ssl = verify_ssl
        self._expected_mac = expected_mac
        self._legacy_status = legacy_status
        self._legacy_cookies: dict[str, str] = {}
        self._host = host
        self._base = base_url(host)
        self._username = username
        self._password = password
        self._timeout = timeout
        self._sid: str | None = None
        self._login_info: LoginInfo | None = None
        self._login_lock = asyncio.Lock()
        # Seconds; None means always log straight back in.
        self._takeover_window = takeover_window
        # Looked up at call time, so a patched time.monotonic (tests) applies.
        self._clock = clock or (lambda: time.monotonic())
        self._last_ok: float | None = None
        self._logged_in_at: float | None = None

    @property
    def host(self) -> str:
        return self._host

    @property
    def login_info(self) -> LoginInfo | None:
        """Set after the first successful login."""
        return self._login_info

    # ---- session ---------------------------------------------------------- #

    async def async_login(self) -> LoginInfo:
        """Log in and start a new session.

        Raises ``InvalidAuth`` or ``AccountLocked`` without retrying: each failed
        attempt counts toward the handset's lockout.
        """
        async with self._login_lock:
            try:
                return await self._login()
            except _SessionExpired:
                raise InvalidAuth("login rejected") from None

    async def _login(self) -> LoginInfo:
        self._sid = None
        self._legacy_cookies.clear()
        challenge = await self._request(
            "POST", "/cgi-bin/access", form={"access": _sha256(self._username)}
        )
        if not isinstance(challenge, dict):
            raise CannotConnect("unexpected login challenge")
        nonce = challenge.get("body")
        if challenge.get("response") != "success" or not isinstance(nonce, str):
            raise CannotConnect("unexpected login challenge")

        result = await self._request(
            "POST",
            "/cgi-bin/dologin",
            form={
                "username": self._username,
                "password": _sha256(self._password + nonce),
            },
            retry=False,
        )
        body = result.get("body") if isinstance(result, dict) else None
        if (
            not isinstance(result, dict)
            or result.get("response") != "success"
            or not isinstance(body, dict)
        ):
            raise _login_error(result)

        if self._legacy_status and not all(
            name in self._legacy_cookies for name in _LEGACY_SESSION_COOKIES
        ):
            self._legacy_cookies.clear()
            raise CannotConnect(
                "Legacy handset login did not return both session cookies"
            )
        sid = str(body.get("sid") or "")
        if not sid:
            self._legacy_cookies.clear()
            raise CannotConnect("login succeeded without a session id")
        self._sid = sid
        self._logged_in_at = self._clock()
        self._login_info = LoginInfo(
            mac=str(body.get("mac") or "").upper(),
            firmware=str(body.get("ver") or ""),
            role=_role_from(str(body.get("role") or ""), sid),
            default_password=str(body.get("defaultAuth", False)).lower()
            in {"true", "1"},
        )
        if (
            self._expected_mac
            and normalize_mac(self._login_info.mac) != self._expected_mac
        ):
            self._sid = None
            self._legacy_cookies.clear()
            raise InvalidAuth("handset identity changed")
        return self._login_info

    async def async_logout(self) -> None:
        """End the session. Best effort: a dead session expires on its own."""
        if self._sid is None:
            self._legacy_cookies.clear()
            return
        try:
            await self._request(
                "POST",
                "/cgi-bin/dologout",
                form={"sid": self._sid} if self._legacy_status else {},
                retry=False,
            )
        except (GrandstreamError, _SessionExpired):
            _LOGGER.debug("Handset logout failed")
        finally:
            self._sid = None
            self._legacy_cookies.clear()

    # ---- settings --------------------------------------------------------- #

    async def async_get_values(self, keys: Iterable[str]) -> dict[str, str]:
        """Read settings and runtime values. Keys the handset doesn't know are left out.

        The handset answers every key it's asked for: one it doesn't know comes
        back with an empty value and an empty alias. A real setting that happens
        to be empty (an unset event URL, say) still has its alias, and a runtime
        value (``:dnd``) has no alias but isn't empty, so both survive.
        """
        if self._legacy_status:
            raise CannotConnect("Legacy handset settings API not verified")
        keys = list(keys)
        asked = keys if _SESSION_PROBE_KEY in keys else [*keys, _SESSION_PROBE_KEY]
        payload = await self._authed(
            "GET",
            "/cgi-bin/config_get",
            params={"pvalues": ",".join(asked)},
            expired=_is_blank_session,
        )
        configs = payload.get("configs") if isinstance(payload, dict) else None
        if not isinstance(configs, list):
            raise CannotConnect("unexpected config_get answer")
        return {
            str(item["pvalue"]): str(item.get("value", ""))
            for item in configs
            if isinstance(item, dict)
            and "pvalue" in item
            and str(item["pvalue"]) in keys
            and (item.get("value") or item.get("alias"))
        }

    async def async_set_values(self, values: Mapping[str, str]) -> None:
        """Write settings, then read them back.

        Raises ``WriteRejected`` when the handset answered "success" but left
        any value unchanged.
        """
        if self._legacy_status:
            raise PermissionDenied("Legacy handset controls are not supported")
        values = {str(k): str(v) for k, v in values.items()}
        payload = await self._authed(
            "PUT",
            "/cgi-bin/config_update",
            json_body={"alias": {}, "pvalue": values},
        )
        if not isinstance(payload, dict) or payload.get("response") != "success":
            raise CannotConnect("config_update failed")
        current = await self.async_get_values(values)
        rejected = [k for k, v in values.items() if current.get(k) != v]
        if rejected:
            raise WriteRejected(rejected)

    # ---- status ----------------------------------------------------------- #

    async def async_get_line_status(self) -> list[dict[str, Any]]:
        """Per-line call state: ``idle``, ``ringing``, ``connected``, ``onhold``."""
        payload = await self._authed(
            "POST", "/cgi-bin/api-get_line_status", form={"line": "-1"}, form_sid=True
        )
        return _success_body(payload, list)

    async def async_get_phone_status(self) -> str:
        """Overall state: ``available``, ``ringing`` or ``busy``."""
        payload = await self._authed(
            "POST", "/cgi-bin/api-get_phone_status", form={}, form_sid=True
        )
        return _success_body(payload, str)

    async def async_get_battery_status(self) -> dict[str, Any]:
        """Battery level, charge status and health. Admin role only."""
        payload = await self._authed("GET", "/cgi-bin/api-get_battery_status")
        if not isinstance(payload, dict) or payload.get("response") != "success":
            raise CannotConnect("unexpected battery answer")
        battery = payload.get("battery")
        if not isinstance(battery, dict):
            raise CannotConnect("unexpected battery answer")
        return battery

    async def async_get_wifi_status(self) -> dict[str, Any]:
        """Wi-Fi connection: signal (0-4), SSID, BSSID, channel."""
        payload = await self._authed("GET", "/cgi-bin/api-wifi_status_get")
        if not isinstance(payload, dict) or payload.get("response") != "success":
            raise CannotConnect("unexpected Wi-Fi answer")
        status = payload.get("status")
        if not isinstance(status, dict):
            raise CannotConnect("unexpected Wi-Fi answer")
        return status

    async def async_get_accounts(self) -> list[dict[str, Any]]:
        """SIP accounts with their registration state."""
        if self._legacy_status:
            # WP825's own GWT web UI sends registered=true in a form POST.
            # Never probe the WP8x6 config_get endpoint on this firmware.
            payload = await self._authed(
                "POST",
                "/cgi-bin/api-get_accounts",
                form={"registered": "true"},
                form_sid=True,
            )
        else:
            payload = await self._authed("GET", "/cgi-bin/api-get_accounts")
        return _success_body(payload, list)

    async def async_get_legacy_uptime(self) -> tuple[int, str] | None:
        """WP825 reports whole days or hours:minutes, not exact seconds."""
        if not self._legacy_status:
            raise CannotConnect("Legacy handset uptime is not supported")
        payload = await self._authed("GET", "/cgi-bin/api-get_time")
        return (
            legacy_uptime(payload.get("uptime")) if isinstance(payload, dict) else None
        )

    async def async_get_legacy_storage(self) -> int | None:
        """Read only the percentage used in the handset user partition."""
        if not self._legacy_status:
            raise CannotConnect("Legacy handset storage is not supported")
        payload = await self._authed("GET", "/cgi-bin/api-get_user_space_info")
        if not isinstance(payload, dict) or payload.get("response") == "error":
            return None
        return legacy_storage_percent(payload.get("result"))

    async def async_get_legacy_database(self) -> str | None:
        """Read database state; never repair, clear or download anything."""
        if not self._legacy_status:
            raise CannotConnect("Legacy handset database is not supported")
        payload = await self._authed("GET", "/cgi-bin/api-get_database_status")
        if not isinstance(payload, dict):
            return None
        status = payload.get("result")
        return (
            status.lower()
            if isinstance(status, str)
            and status.lower() in {"normal", "abnormal", "error", "failed"}
            else None
        )

    # ---- transport -------------------------------------------------------- #

    async def _authed(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        form: dict[str, str] | None = None,
        json_body: Any = None,
        form_sid: bool = False,
        expired: Callable[[Any], bool] | None = None,
    ) -> Any:
        """A request that needs a session. Logs in, or in again, as needed.

        ``expired`` spots a dead session in an answer that otherwise looks fine.
        """
        sid: str | None = None
        for attempt in range(2):
            if self._sid is None or attempt == 1:
                # On the retry, `sid` is the session the handset just refused.
                await self._relogin(stale=sid)
            sid = self._sid
            assert sid is not None
            if form_sid:
                form = {**(form or {}), "sid": sid}
            try:
                payload = await self._request(
                    method,
                    path,
                    params=params,
                    form=form,
                    json_body=json_body,
                    retry=method != "PUT",
                )
                if expired is not None and expired(payload):
                    raise _SessionExpired
            except _SessionExpired:
                if method == "PUT":
                    raise CannotConnect(
                        "write session expired; refresh before retry"
                    ) from None
                if attempt == 1:
                    raise PermissionDenied(
                        f"{path} refused after a fresh login"
                    ) from None
                if self._taken_over():
                    raise SessionTakenOver(
                        f"handset session ended "
                        f"{self._clock() - self._last_ok:.0f} s after it was last used"  # type: ignore[operator]
                    ) from None
                _LOGGER.debug("Handset session expired; logging in again")
            else:
                self._last_ok = self._clock()
                return payload
        raise AssertionError("unreachable")

    def _taken_over(self) -> bool:
        return (
            self._takeover_window is not None
            and self._last_ok is not None
            and self._clock() - self._last_ok < self._takeover_window
            and not self._reached_lifetime()
        )

    def _reached_lifetime(self) -> bool:
        """Whether the session turned 10 minutes old between its last good request and now.

        Only that moment counts: on a handset without the fixed lifetime, an
        older session that dies was still taken over.
        """
        if self._logged_in_at is None or self._last_ok is None:
            return False
        return (
            self._last_ok - self._logged_in_at
            <= _SESSION_LIFETIME + _SESSION_LIFETIME_SLACK
            and self._clock() - self._logged_in_at
            >= _SESSION_LIFETIME - _SESSION_LIFETIME_SLACK
        )

    async def _relogin(self, stale: str | None) -> None:
        """Log in again, unless another task already replaced the stale session.

        Compared with the session the failed request used, not the current one:
        by the time a slow request's 401 arrives, another task may have logged
        in already, and logging in again would end that new session.
        """
        async with self._login_lock:
            if self._sid is not None and self._sid != stale:
                return
            try:
                await self._login()
            except _SessionExpired:
                raise InvalidAuth("login rejected") from None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        form: dict[str, str] | None = None,
        json_body: Any = None,
        retry: bool = True,
    ) -> Any:
        headers = {
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"{self._base}/",
        }
        if self._sid:
            if self._legacy_status:
                # The physical WP825 login returns both session
                # cookies. Its browser replays them; sid alone yields 401.
                # Preserve only these scoped cookies in this single-host client,
                # never in HA's shared cookie jar, and never log their values.
                headers["Cookie"] = "; ".join(
                    f"{name}={value}"
                    for name, value in {
                        **self._legacy_cookies,
                        "sid": self._sid,
                    }.items()
                )
            else:
                headers["Cookie"] = f"sid={self._sid}"
        kwargs: dict[str, Any] = {
            "headers": headers,
            "ssl": self._verify_ssl,
            "timeout": self._timeout,
            "allow_redirects": False,
        }
        if params is not None:
            kwargs["params"] = params
        if json_body is not None:
            kwargs["json"] = json_body
        elif form:
            kwargs["data"] = form
        elif form is not None:
            # An empty body still needs Content-Length: the handset answers 411
            # to a POST without one.
            kwargs["data"] = b""
            headers["Content-Type"] = "application/x-www-form-urlencoded"

        url = f"{self._base}{path}"
        for attempt in range(2 if retry else 1):
            try:
                async with self._session.request(method, url, **kwargs) as resp:
                    if resp.status == 401:
                        raise _SessionExpired
                    if resp.status != 200:
                        raise CannotConnect(f"{method} {path}: HTTP {resp.status}")
                    payload = await resp.json(content_type=None)
                    if (
                        self._legacy_status
                        and path == "/cgi-bin/dologin"
                        and isinstance(payload, dict)
                        and payload.get("response") == "success"
                    ):
                        # aiohttp parses Set-Cookie even with DummyCookieJar.
                        # Keep coded_value (quoted/escaped when needed).
                        self._legacy_cookies = {
                            name: morsel.coded_value
                            for name in _LEGACY_SESSION_COOKIES
                            if isinstance(morsel := resp.cookies.get(name), Morsel)
                            and morsel.value
                        }
            except aiohttp.ServerFingerprintMismatch:
                raise HandsetFingerprintMismatch() from None
            except aiohttp.ClientConnectorCertificateError:
                raise HandsetCertificateError() from None
            except aiohttp.ClientSSLError:
                raise HandsetTLSError() from None
            except (aiohttp.ClientError, TimeoutError, ValueError):
                if retry and attempt == 0:
                    _LOGGER.debug("%s %s failed; retrying once", method, path)
                    continue
                raise CannotConnect(f"{method} {path}: connection failed") from None
            if _is_session_expired(payload):
                raise _SessionExpired
            return payload
        raise AssertionError("unreachable")


def _is_session_expired(payload: Any) -> bool:
    if not isinstance(payload, dict) or payload.get("response") != "error":
        return False
    body = payload.get("body")
    return isinstance(body, dict) and body.get("status") == "session-expired"


def _is_blank_session(payload: Any) -> bool:
    """A config_get answer from a dead session, as some firmware gives it: aliases, no values.

    Only the probe key decides. A handset without that setting answers it with
    an empty alias too, and is never mistaken for a dead session.
    """
    configs = payload.get("configs") if isinstance(payload, dict) else None
    if not isinstance(configs, list):
        return False
    return any(
        isinstance(item, dict)
        and str(item.get("pvalue")) == _SESSION_PROBE_KEY
        and item.get("alias")
        and not item.get("value")
        for item in configs
    )


def _success_body(payload: Any, kind: type) -> Any:
    if not isinstance(payload, dict) or payload.get("response") != "success":
        raise CannotConnect("unexpected answer")
    body = payload.get("body")
    if not isinstance(body, kind):
        raise CannotConnect("unexpected answer")
    return body


def _login_error(result: Any) -> GrandstreamError:
    body = result.get("body") if isinstance(result, dict) else None
    if body == "locked":
        minutes = result.get("lockTime")
        return AccountLocked(int(minutes) if str(minutes).isdigit() else None)
    if isinstance(body, str):
        match = _WRONG_PASSWORD.match(body)
        if match:
            left = match.group(1)
            return InvalidAuth("wrong password", int(left) if left else None)
        if body == "user is not allow":
            return InvalidAuth("web access is disabled for this user")
    return CannotConnect("login failed")


def legacy_uptime(value: Any) -> tuple[int, str] | None:
    """Parse only the WP825 formats observed on physical devices."""
    if not isinstance(value, str):
        return None
    day = re.fullmatch(r"\s*(\d{1,5})\s+day(?:s|\(s\))?\s*", value, re.I)
    if day:
        return int(day[1]) * 86400, "day"
    hm = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", value)
    if hm and int(hm[1]) < 24 and int(hm[2]) < 60:
        return int(hm[1]) * 3600 + int(hm[2]) * 60, "minute"
    return None


def legacy_storage_percent(value: Any) -> int | None:
    """Accept the observed percent string; never assume bytes or ratio."""
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"\s*(\d{1,3})\s*%\s*", value)
    if match and int(match[1]) <= 100:
        return int(match[1])
    return None
