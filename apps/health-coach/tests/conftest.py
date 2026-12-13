"""No test may reach the network: a live API call from a test would spend real money.

pytest loads this file by itself. `python -m unittest discover tests` doesn't, so
test_network_guard.py imports it: with either runner the guard is on before the first test runs.

A connection or DNS lookup for any host but this machine raises LiveNetworkCall. It's a
BaseException on purpose: the apps catch every Exception from the network and keep going (a paid
run must never crash), and that would quietly swallow a test's live call instead of failing it.

A proxy on this machine is a way out too: with HTTPS_PROXY pointing at 127.0.0.1, the SDK's call went
to the local proxy (allowed, it's this machine) and the proxy reached the API. So the proxy settings
are cleared, and a connection to any proxy address they named is refused like a remote host."""

import ipaddress
import os
import socket
import urllib.parse
import urllib.request


class LiveNetworkCall(BaseException):
    """A test tried to reach the network. Give it a fake client or transport instead."""


def is_local(host) -> bool:
    if isinstance(host, bytes):
        host = host.decode(errors="replace")
    host = ("" if host is None else str(host)).strip("[]").split("%")[0].lower()
    if host in ("", "localhost", "localhost.localdomain"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_unspecified


def _host(host) -> str:
    """A host as one comparable token: every loopback spelling becomes "loopback"."""
    if isinstance(host, bytes):
        host = host.decode(errors="replace")
    host = ("" if host is None else str(host)).strip("[]").split("%")[0].lower()
    return "loopback" if host in ("localhost", "::1") or host.startswith("127.") else host


def proxy_addresses() -> set:
    """(host, port) of every proxy the environment or the system settings name."""
    found = set()
    for scheme, url in urllib.request.getproxies().items():
        if scheme == "no":
            continue
        try:
            parts = urllib.parse.urlsplit(url if "://" in url else f"http://{url}")
            if parts.hostname:
                found.add((_host(parts.hostname), parts.port or 80))
        except ValueError:
            continue
    return found


PROXIES = proxy_addresses()
for _name in list(os.environ):
    if _name.lower() in ("http_proxy", "https_proxy", "all_proxy"):
        del os.environ[_name]


def allowed(address) -> bool:
    return is_local(address[0]) and (_host(address[0]), address[1]) not in PROXIES


_connect, _connect_ex, _getaddrinfo = socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo


def _refuse(host, port) -> None:
    raise LiveNetworkCall(f"a test tried to reach {host}:{port}; tests must use fakes, never the network")


def guarded_connect(self, address):
    if self.family in (socket.AF_INET, socket.AF_INET6) and not allowed(address):
        _refuse(*address[:2])
    return _connect(self, address)


def guarded_connect_ex(self, address):
    if self.family in (socket.AF_INET, socket.AF_INET6) and not allowed(address):
        _refuse(*address[:2])
    return _connect_ex(self, address)


def guarded_getaddrinfo(host, port, *args, **kwargs):
    if not is_local(host):
        _refuse(host, port)
    return _getaddrinfo(host, port, *args, **kwargs)


socket.socket.connect = guarded_connect
socket.socket.connect_ex = guarded_connect_ex
socket.getaddrinfo = guarded_getaddrinfo
