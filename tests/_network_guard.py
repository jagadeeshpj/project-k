"""Pytest plugin (MR-38): fail any test that opens a non-loopback socket connection.

Enable with `-p tests._network_guard` or `pytest_plugins = ["tests._network_guard"]` in conftest.py.
"""

import ipaddress
import socket

import pytest

_connect = socket.socket.connect
_connect_ex = socket.socket.connect_ex
_blocked = []


def _loopback(host):
    if isinstance(host, bytes):
        host = host.decode("ascii", "ignore")
    if host in ("localhost", "") or host is None:
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


def _check(address):
    if isinstance(address, tuple) and address and not _loopback(address[0]):
        message = f"Network guard: blocked outbound connection to {address[0]!r}; tests may only use loopback (fixtures/mocks)"
        _blocked.append(message)
        raise RuntimeError(message)


def _guarded_connect(self, address):
    if self.family != getattr(socket, "AF_UNIX", None):
        _check(address)
    return _connect(self, address)


def _guarded_connect_ex(self, address):
    if self.family != getattr(socket, "AF_UNIX", None):
        _check(address)
    return _connect_ex(self, address)


@pytest.fixture(autouse=True)
def _network_guard(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _guarded_connect_ex)
    _blocked.clear()
    yield
    if _blocked:  # fail even if the code under test swallowed the RuntimeError
        pytest.fail("; ".join(_blocked), pytrace=False)
