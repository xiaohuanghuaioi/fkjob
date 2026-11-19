"""State-machine tests skip wall-clock waits; pacing tests set explicit policies."""

import pytest


@pytest.fixture(autouse=True)
def deterministic_browser_intervals(monkeypatch):
    for setting in (
        "BOSS_READ_INTERVAL_SECONDS",
        "BOSS_SEND_INTERVAL_SECONDS",
        "BOSS_REST_SECONDS",
    ):
        monkeypatch.setenv("FKJOB_" + setting, "0")
