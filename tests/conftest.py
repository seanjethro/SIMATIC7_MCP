"""Isolate test projects, audit logs and FAT certificates before server imports."""

from pathlib import Path
from tempfile import TemporaryDirectory

import pytest


def pytest_configure(config):
    home = TemporaryDirectory(prefix="s7-pytest-")
    config.add_cleanup(home.cleanup)
    env = pytest.MonkeyPatch()
    config.add_cleanup(env.undo)
    env.setenv("USERPROFILE", home.name)
    env.setenv("HOME", home.name)
    env.setenv("PSModuleAnalysisCachePath", str(Path(home.name) / "ModuleAnalysisCache"))
