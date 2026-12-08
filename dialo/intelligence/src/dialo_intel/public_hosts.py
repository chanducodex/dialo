"""Is a link's host on the public internet? For addresses people type that the server (or the engine) will
fetch: webhooks and workspace repositories. Private, loopback, link-local (cloud metadata) and shared
addresses, IPv4-mapped forms of them, and local-only names are refused."""
from __future__ import annotations

import ipaddress

LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home", ".corp", ".intranet")


def is_public_host(host: str) -> bool:
    """A name or address on the public internet: no IP literal that is private, loopback, link-local,
    shared or IPv4-mapped-private, and no local-only names (a bare name, localhost, *.internal and so on)."""
    name = host.strip("[]").lower().rstrip(".")
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        return "." in name and name != "localhost" and not name.endswith(LOCAL_SUFFIXES)
    mapped = getattr(address, "ipv4_mapped", None)
    return (mapped or address).is_global
