"""Who may talk to the server: same-origin pages, loopback host names, signed-in devices.

The server can edit your repos and open shells, so every request and socket is checked here.
"""

from __future__ import annotations

from collections.abc import Mapping
from urllib.parse import urlsplit

from fastapi import WebSocket

from . import remote, services

# The Vite dev server proxies to us from another port on this machine.
DEV_ORIGINS = {"http://127.0.0.1:5173", "http://localhost:5173"}
LOOPBACK = {"127.0.0.1", "::1", "localhost"}
# Reachable without logging in when remote access is on: the login page and the home-screen app files.
PUBLIC_PATHS = {"/login", "/api/login", "/manifest.webmanifest", "/icon.svg", "/apple-touch-icon.png",
                "/icon-192.png", "/icon-512.png"}
# A reverse proxy on this computer (e.g. `tailscale serve`) makes remote devices connect from
# 127.0.0.1; it says so in these headers, and then the request is not treated as local.
FORWARDED_HEADERS = ("forwarded", "x-forwarded-for", "x-real-ip")


def same_origin(origin: str | None, host: str | None) -> bool:
    """CSRF defense: state-changing requests must come from a page this server served."""
    if not origin:
        return True  # not a browser cross-site request (curl, same-origin GET navigations)
    if origin in DEV_ORIGINS:
        return True
    return bool(host) and urlsplit(origin).netloc == host


def host_allowed(host: str | None, remote_enabled: bool) -> bool:
    """DNS-rebinding defense: a site that points its own name at 127.0.0.1 sends matching Origin and
    Host headers, so local-only mode must also insist the Host is a loopback name. With remote
    access on, every request needs the sign-in token instead."""
    if remote_enabled:
        return True
    hostname = urlsplit(f"//{host or ''}").hostname
    return hostname in LOOPBACK


def from_this_computer(client_host: str | None, headers: Mapping[str, str]) -> bool:
    """Whether a request comes from this computer itself, not a device reaching it through a proxy."""
    return client_host in LOOPBACK and not any(h in headers for h in FORWARDED_HEADERS)


def signed_in(cookies: Mapping[str, str]) -> bool:
    return not services.config.remote.enabled or remote.valid(cookies.get(remote.COOKIE))


def socket_allowed(ws: WebSocket) -> bool:
    """The checks a request gets in the HTTP middleware, for a WebSocket. Browsers don't apply CORS to
    WebSockets, so without them any open tab could drive the agents or open a shell."""
    host = ws.headers.get("host")
    return (host_allowed(host, services.config.remote.enabled)
            and same_origin(ws.headers.get("origin") or "missing", host)
            and signed_in(ws.cookies))
