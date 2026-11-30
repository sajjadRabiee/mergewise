import os
import tempfile
from pathlib import Path

import pytest

# Module-level config loads (the legacy package) must never read the real config or data dirs: point
# MERGEWISE_HOME at a session temp dir before any test module is imported.
_SESSION_HOME = Path(tempfile.mkdtemp(prefix="mergewise-tests-"))
(_SESSION_HOME / "config.toml").write_text('host = "gitlab.example.com"\nuser_id = 4242\n')
os.environ["MERGEWISE_HOME"] = os.environ["MERGEWISE_TEST_SESSION_HOME"] = str(_SESSION_HOME)


@pytest.fixture(autouse=True)
def _mergewise_home(tmp_path, monkeypatch):
    monkeypatch.setenv("MERGEWISE_HOME", str(tmp_path))
