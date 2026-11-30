import os
import tempfile
from pathlib import Path

import keyring
import keyring.backends.fail
import pytest

# No test may read or write the real OS keychain: any keyring call that is not given an explicit backend fails.
keyring.set_keyring(keyring.backends.fail.Keyring())

# Module-level config loads (the legacy package) must never read the real config or data dirs: point
# MERGEWISE_HOME at a session temp dir before any test module is imported.
_SESSION_HOME = Path(tempfile.mkdtemp(prefix="mergewise-tests-"))
(_SESSION_HOME / "config.toml").write_text('host = "gitlab.example.com"\nuser_id = 4242\n')
os.environ["MERGEWISE_HOME"] = os.environ["MERGEWISE_TEST_SESSION_HOME"] = str(_SESSION_HOME)


LOOPBACK = {"127.0.0.1", "localhost", "::1"}


@pytest.fixture(autouse=True)
def _mergewise_home(tmp_path, monkeypatch):
    monkeypatch.setenv("MERGEWISE_HOME", str(tmp_path))


@pytest.fixture(autouse=True)
def _no_network_but_own_servers(monkeypatch):
    """A test may connect only to loopback ports that a server started in the same test bound. Anything else (a
    real code host, a service already running on this machine) fails loudly with the address it tried."""
    import socket

    allowed: set[int] = set()
    real_bind, real_connect, real_connect_ex = socket.socket.bind, socket.socket.connect, socket.socket.connect_ex
    real_create_connection = socket.create_connection

    def bind(self, address):
        real_bind(self, address)
        if self.family in (socket.AF_INET, socket.AF_INET6):
            allowed.add(self.getsockname()[1])

    def check(address):
        if not isinstance(address, tuple):
            return  # a Unix socket path: not the network
        host, port = address[0], address[1]
        if host in LOOPBACK and port in allowed:
            return
        raise AssertionError(f"a test tried to connect to {host}:{port}; only servers it started itself are allowed")

    def connect(self, address):
        check(address)
        return real_connect(self, address)

    def connect_ex(self, address):
        check(address)
        return real_connect_ex(self, address)

    def create_connection(address, *args, **kwargs):
        check(address)
        return real_create_connection(address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "bind", bind)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "create_connection", create_connection)
