from pathlib import Path
from tempfile import TemporaryDirectory

import pytest


def pytest_sessionstart(session):
    # Test modules import the application during collection, before fixture setup.
    directory = TemporaryDirectory(prefix="nexus-pytest-")
    environment = pytest.MonkeyPatch()
    session.config.add_cleanup(directory.cleanup)
    session.config.add_cleanup(environment.undo)
    environment.setenv("NEXUS_DATABASE_PATH", str(Path(directory.name) / "bootstrap.db"))
    environment.setenv("LOCALAPPDATA", directory.name)
