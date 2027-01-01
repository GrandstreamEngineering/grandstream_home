"""Handset enrollment and reconfiguration; no provision or webhook writes."""

from __future__ import annotations

import aiohttp
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_NAME
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    CONF_DEVICE_MODEL,
    CONF_DEVICE_TYPE,
    CONF_PASSWORD,
    CONF_PHONE_CONTROL,
    CONF_PHONE_FINGERPRINT,
    CONF_PHONE_MAC,
    CONF_PHONE_PBX_ID,
    CONF_PRODUCT_MODEL,
    CONF_USE_HTTPS,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    DEVICE_TYPE_PHONE,
)
from .phone import CONF_MANAGED_ACCOUNTS, find_pbx, safe_accounts
from .phone_api import (
    LEGACY_STATUS_MODELS,
    AccountLocked,
    GrandstreamClient,
    GrandstreamError,
    HandsetCertificateError,
    HandsetFingerprintMismatch,
    HandsetTLSError,
    InvalidAuth,
    PermissionDenied,
    async_get_model_info,
    normalize_mac,
)
from .phone_gxv import GXV_MODELS, GXVClient
from .phone_inventory import PHONE_MODEL, VERIFIED_MODELS, phone_ip, phone_unique_id
from .phone_tls import normalized_fingerprint, tls_policy
from .phone_wp820 import WP820_MODELS, WP820Client
from .utils import decrypt_password, encrypt_password


async def discover_phone(flow, discovery):
    """Present discovery, but don't contact the handset until enrolled."""
    mac = normalize_mac(str(discovery.get("mac", "")))
    host = phone_ip(discovery.get("ip"))
    model = str(discovery.get("model", "")).upper()
    if not mac or not host or not PHONE_MODEL.fullmatch(model):
        return flow.async_abort(reason="not_grandstream_device")
    await flow.async_set_unique_id(phone_unique_id(mac))
    flow._abort_if_unique_id_configured()
    flow._host, flow._name = host, model
    flow._phone_expected_mac, flow._phone_expected_model = mac, model
    flow.context["title_placeholders"] = {"name": f"{model} ({host})"}
    return await phone_auth(flow, None)


async def phone_auth(flow, user_input):
    existing = None
    if flow.source == config_entries.SOURCE_REAUTH:
        existing = flow._get_reauth_entry()
    elif flow.source == config_entries.SOURCE_RECONFIGURE:
        existing = flow._get_reconfigure_entry()
    current = existing.data if existing else {}
    errors = {}
    reauth = flow.source == config_entries.SOURCE_REAUTH
    expected_model = current.get(CONF_PRODUCT_MODEL) or flow._phone_expected_model
    expected_mac = current.get(CONF_PHONE_MAC) or flow._phone_expected_mac
    wp820 = expected_model in WP820_MODELS
    gxv = expected_model in GXV_MODELS or wp820
    if user_input is not None:
        host = phone_ip(current.get(CONF_HOST) if reauth else user_input.get(CONF_HOST))
        username = user_input.get(CONF_USERNAME, "").strip()
        password = user_input.get(CONF_PASSWORD, "")
        verify = (
            current.get(CONF_VERIFY_SSL, True)
            if reauth
            else user_input.get(CONF_VERIFY_SSL, True)
        )
        fingerprint = (
            current.get(CONF_PHONE_FINGERPRINT, "")
            if reauth
            else user_input.get(CONF_PHONE_FINGERPRINT, "")
        )
        try:
            fingerprint = normalized_fingerprint(fingerprint)
            transport = tls_policy(verify, fingerprint)
        except ValueError:
            errors[CONF_PHONE_FINGERPRINT] = "phone_invalid_fingerprint"
        control = (
            current.get(CONF_PHONE_CONTROL, False)
            if reauth
            else user_input.get(CONF_PHONE_CONTROL, False)
        )
        if (
            not password
            and existing
            and not reauth
            and host == current.get(CONF_HOST)
            and username == current.get(CONF_USERNAME)
            and verify == current.get(CONF_VERIFY_SSL, True)
            and fingerprint == current.get(CONF_PHONE_FINGERPRINT, "")
        ):
            password = decrypt_password(
                current[CONF_PASSWORD], existing.unique_id or existing.entry_id
            )
        if not host or (flow._phone_expected_mac and host != flow._host):
            errors[CONF_HOST] = "invalid_host"
        elif (
            not password
            or not username
            or (not gxv and username not in {"user", "admin"})
        ):
            errors["base"] = "phone_invalid_auth"
        elif not errors:
            session = async_create_clientsession(
                flow.hass,
                cookie_jar=aiohttp.CookieJar(unsafe=True)
                if gxv
                else aiohttp.DummyCookieJar(),
                auto_cleanup=False,
            )
            wp820_native_session = (
                async_create_clientsession(
                    flow.hass,
                    cookie_jar=aiohttp.CookieJar(unsafe=True),
                    auto_cleanup=False,
                )
                if wp820
                else None
            )
            client = (
                (WP820Client if wp820 else GXVClient)(
                    session,
                    host,
                    username,
                    password,
                    verify_ssl=transport,
                    expected_mac=expected_mac,
                    **({"native_session": wp820_native_session} if wp820 else {}),
                )
                if gxv
                else GrandstreamClient(
                    session,
                    host,
                    username,
                    password,
                    verify_ssl=transport,
                    legacy_status=expected_model in LEGACY_STATUS_MODELS,
                )
            )
            try:
                if gxv:
                    # The authenticated vendor/version checks and realm MAC
                    # validate the discovered GXV before use.
                    model, vendor = expected_model, "grandstream"
                else:
                    model_info = await async_get_model_info(
                        session, host, verify_ssl=transport
                    )
                    model = str(model_info.get("model", "")).upper()
                    vendor = str(model_info.get("vendor_name", "")).lower()
                # WP825 firmware can omit vendor_name from its public model
                # definition. Only accept this exact observed omission for a
                # previously identified WP825 with a known MAC; the
                # authenticated login below must still match that MAC.
                known_wp825_without_vendor = (
                    not gxv
                    and model == expected_model == "WP825"
                    and bool(normalize_mac(str(expected_mac or "")))
                    and "vendor_name" not in model_info
                )
                if (
                    not PHONE_MODEL.fullmatch(model)
                    or (vendor != "grandstream" and not known_wp825_without_vendor)
                    or (expected_model and model != expected_model)
                ):
                    errors["base"] = "phone_unsupported"
                elif control and model not in VERIFIED_MODELS:
                    errors["base"] = "phone_unverified_control"
                else:
                    if (
                        not gxv
                        and model in LEGACY_STATUS_MODELS
                        and expected_model not in LEGACY_STATUS_MODELS
                    ):
                        client = GrandstreamClient(
                            session,
                            host,
                            username,
                            password,
                            verify_ssl=transport,
                            legacy_status=True,
                        )
                    info = await client.async_login()
                    mac = normalize_mac(info.mac)
                    expected_mac = (
                        current.get(CONF_PHONE_MAC) or flow._phone_expected_mac
                    )
                    if not mac or (expected_mac and mac != expected_mac):
                        errors["base"] = "phone_wrong_device"
                    elif info.default_password:
                        errors["base"] = "phone_default_password"
                    else:
                        accounts = safe_accounts(await client.async_get_accounts())
                        if gxv:
                            await client.async_get_uptime()
                        elif model not in LEGACY_STATUS_MODELS:
                            await client.async_get_values(["334"])
                        pbx_id, slots = find_pbx(flow.hass, mac, host, accounts)
                        pbx = (
                            flow.hass.config_entries.async_get_entry(pbx_id)
                            if pbx_id
                            else None
                        )
                        unique_id = phone_unique_id(mac)
                        data = {
                            CONF_DEVICE_TYPE: DEVICE_TYPE_PHONE,
                            CONF_DEVICE_MODEL: DEVICE_TYPE_PHONE,
                            CONF_PRODUCT_MODEL: model,
                            CONF_PHONE_MAC: mac,
                            CONF_HOST: host,
                            CONF_USERNAME: username,
                            CONF_PASSWORD: encrypt_password(password, unique_id),
                            CONF_VERIFY_SSL: verify,
                            CONF_PHONE_FINGERPRINT: fingerprint,
                            CONF_USE_HTTPS: True,
                            CONF_NAME: existing.title
                            if existing
                            else flow._name or model,
                            CONF_PHONE_CONTROL: bool(
                                control and model in VERIFIED_MODELS
                            ),
                            CONF_PHONE_PBX_ID: pbx_id,
                            CONF_MANAGED_ACCOUNTS: [
                                {
                                    **{k: a[k] for k in ("id", "sip_id", "sip_server")},
                                    "pbx_host": pbx.data[CONF_HOST],
                                }
                                for a in accounts
                                if pbx and a["id"] in slots
                            ],
                        }
                        if existing:
                            if existing.unique_id != unique_id:
                                errors["base"] = "phone_wrong_device"
                            else:
                                return flow.async_update_reload_and_abort(
                                    existing,
                                    data_updates=data,
                                    reason="reauth_successful"
                                    if reauth
                                    else "reconfigure_successful",
                                )
                        else:
                            await flow.async_set_unique_id(unique_id)
                            flow._abort_if_unique_id_configured()
                            return flow.async_create_entry(
                                title=data[CONF_NAME], data=data
                            )
            except AccountLocked:
                errors["base"] = "phone_locked"
            except InvalidAuth:
                errors["base"] = (
                    "phone_wp820_invalid_auth"
                    if wp820
                    else "phone_gxv_invalid_auth"
                    if gxv
                    else "phone_invalid_auth"
                )
            except PermissionDenied:
                errors["base"] = "phone_permission_denied"
            except HandsetCertificateError:
                errors["base"] = "phone_certificate_untrusted"
            except HandsetFingerprintMismatch:
                errors["base"] = "phone_certificate_mismatch"
            except HandsetTLSError:
                errors["base"] = "phone_tls_handshake"
            except GrandstreamError:
                errors["base"] = "phone_connection"
            finally:
                try:
                    await client.async_logout()
                finally:
                    await session.close()
                    if wp820_native_session is not None:
                        await wp820_native_session.close()
    defaults = user_input or current
    schema = {
        vol.Required(
            CONF_USERNAME,
            default=defaults.get(CONF_USERNAME, "gmiadmin" if gxv else "user"),
        ): str if gxv else vol.In(["user", "admin"]),
        (
            vol.Optional(CONF_PASSWORD, default="")
            if existing and not reauth
            else vol.Required(CONF_PASSWORD)
        ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
    }
    if not reauth:
        schema = {
            vol.Required(
                CONF_HOST, default=defaults.get(CONF_HOST, flow._host or "")
            ): str,
            **schema,
            vol.Required(
                CONF_VERIFY_SSL, default=defaults.get(CONF_VERIFY_SSL, True)
            ): BooleanSelector(),
            vol.Optional(
                CONF_PHONE_FINGERPRINT, default=defaults.get(CONF_PHONE_FINGERPRINT, "")
            ): str,
        }
        if not expected_model or expected_model in VERIFIED_MODELS:
            schema[
                vol.Required(
                    CONF_PHONE_CONTROL, default=defaults.get(CONF_PHONE_CONTROL, False)
                )
            ] = BooleanSelector()
    return flow.async_show_form(
        step_id="phone_auth", errors=errors, data_schema=vol.Schema(schema)
    )
