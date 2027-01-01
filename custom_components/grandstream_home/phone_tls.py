"""Handset certificate verification and explicit SHA-256 pinning."""

from __future__ import annotations

import re

import aiohttp


def normalized_fingerprint(value: str | None) -> str:
    """Accept only explicit SHA-256 certificate pins, not SHA-1 or MD5."""
    if not value:
        return ""
    candidate = value.strip().replace(":", "").lower()
    if not re.fullmatch(r"[a-f0-9]{64}", candidate):
        raise ValueError("Expected SHA-256 certificate fingerprint")
    return candidate


def tls_policy(verify_ssl: bool, fingerprint: str | None):
    """Pinned TLS overrides normal CA verification, never silently downgrades."""
    fingerprint = normalized_fingerprint(fingerprint)
    return (
        aiohttp.Fingerprint(bytes.fromhex(fingerprint)) if fingerprint else verify_ssl
    )
