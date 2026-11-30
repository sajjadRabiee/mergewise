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


REAL_SERVICE_PORTS = (8765, 8766)  # the default mergewise port, and a local service that may be running


@pytest.fixture(autouse=True)
def _mergewise_home(tmp_path, monkeypatch):
    monkeypatch.setenv("MERGEWISE_HOME", str(tmp_path))


@pytest.fixture(autouse=True)
def _never_reach_a_real_service(monkeypatch):
    """No test may talk to a service on the real default ports: the API client refuses them outright."""
    from urllib.parse import urlsplit

    from mergewise.adapters.cli import api_client

    original = api_client._urllib

    def guarded(base, token):
        if urlsplit(base).port in REAL_SERVICE_PORTS:
            def refuse(method, path, body):
                raise AssertionError(f"a test tried to reach a real service at {base}")
            return refuse
        return original(base, token)

    monkeypatch.setattr(api_client, "_urllib", guarded)
