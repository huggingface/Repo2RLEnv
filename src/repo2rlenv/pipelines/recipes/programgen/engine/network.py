# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
"""Transport rules for configured services that receive credentials."""

from __future__ import annotations

from ipaddress import ip_address
from urllib.parse import urlsplit


def validate_service_url(url: str) -> str:
    """Permit HTTPS services and HTTP development servers on literal loopback."""
    error = "Service URL must use HTTPS (HTTP is allowed on loopback only) and contain no credentials, query or fragment."
    if not url or any(ord(ch) <= 32 or ord(ch) == 127 for ch in url) or "\\" in url:
        raise ValueError(error)
    try:
        parts = urlsplit(url)
        host = parts.hostname
        _ = parts.port  # Validate the port before handing the URL to another client.
    except ValueError:
        raise ValueError(error) from None
    if not host or parts.username is not None or "?" in url or "#" in url or "%" in parts.netloc:
        raise ValueError(error)
    if parts.netloc.startswith("[") and parts.netloc.partition("]")[2] not in (
        "",
        f":{parts.port}",
    ):
        raise ValueError(error)
    if parts.scheme == "https":
        return url
    try:
        loopback = ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if parts.scheme == "http" and loopback:
        return url
    raise ValueError(error)
