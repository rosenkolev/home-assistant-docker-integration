import pytest

from custom_components.docker_apps import apps


@pytest.fixture(autouse=True)
def no_wait_after_a_start(monkeypatch):
    """The fake Docker needs no second look at a service after a few seconds."""
    monkeypatch.setattr(apps, "STEADY_TIME", 0)
