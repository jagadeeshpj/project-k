import socket

import pytest

pytest_plugins = ["tests._network_guard"]


def test_non_loopback_connect_is_blocked():
    from tests import _network_guard as guard

    with socket.socket() as s:
        with pytest.raises(RuntimeError, match="Network guard"):
            s.connect(("93.184.216.34", 80))
        with pytest.raises(RuntimeError, match="Network guard"):
            s.connect_ex(("example.com", 80))
    assert len(guard._blocked) == 2
    guard._blocked.clear()  # expected here; otherwise teardown fails the test even if the error was swallowed


@pytest.mark.parametrize("host,family", [("127.0.0.1", socket.AF_INET), ("localhost", socket.AF_INET), ("::1", socket.AF_INET6)])
def test_loopback_connect_is_allowed(host, family):
    try:
        server = socket.socket(family)
        server.bind((host, 0))
    except OSError:
        pytest.skip(f"{host} not available")
    with server:
        server.listen()
        with socket.socket(family) as client:
            client.connect((host, server.getsockname()[1]))
