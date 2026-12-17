"""Schedules: the job blueprint and the automations made from it."""

import asyncio
from types import SimpleNamespace

import yaml

from custom_components.docker_apps._definition import parse_definition
from custom_components.docker_apps.apps import AppSettings
from custom_components.docker_apps.schedules import (
    BLUEPRINT,
    Schedules,
    add_automations,
    install_blueprint,
    remove_automations,
)


class Loader(yaml.SafeLoader):
    """Reads the blueprint's !input tags."""


Loader.add_constructor("!input", lambda loader, node: ("input", node.value))


def test__the_blueprint_runs_the_job_and_fails_with_it():
    blueprint = yaml.load(BLUEPRINT.read_text(encoding="utf-8"), Loader=Loader)
    assert blueprint["blueprint"]["domain"] == "automation"
    assert set(blueprint["blueprint"]["input"]) == {
        "app",
        "service",
        "schedule",
        "conditions",
        "timeout",
        "on_failure",
    }
    assert blueprint["triggers"] == ("input", "schedule")
    run, failed = blueprint["actions"]
    assert run["action"] == "docker_apps.run_job" and run["continue_on_error"]
    assert failed["then"][-1] == {"stop": "The job failed", "error": True}


def test__install_the_blueprint(tmp_path):
    target = tmp_path / "blueprints" / "automation" / "docker_apps" / "run_job.yaml"
    assert install_blueprint(str(target))
    assert not install_blueprint(str(target))  # the same: not written again
    target.write_text("changed", encoding="utf-8")
    assert install_blueprint(str(target))  # it is the integration's


def test__automations_are_added_once_and_removed(tmp_path):
    path = tmp_path / "automations.yaml"
    assert add_automations(str(path), [{"id": "a"}]) is None  # no file: none
    path.write_text("- id: mine\n  alias: Mine\n", encoding="utf-8")
    assert add_automations(str(path), [{"id": "a", "alias": "A"}]) == ["a"]
    assert add_automations(str(path), [{"id": "a", "alias": "A"}]) == []
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert [a["id"] for a in data] == ["mine", "a"]
    assert remove_automations(str(path), {"a"})
    assert not remove_automations(str(path), {"a"})
    assert [a["id"] for a in yaml.safe_load(path.read_text(encoding="utf-8"))] == [
        "mine"
    ]


def sync_schedules(settings: AppSettings, installing: dict[str, str]) -> list[str]:
    """The jobs that get an automation for an app with a scheduled job."""
    definition = parse_definition(
        {
            "services": {
                "backup": {
                    "image": "backup:1",
                    "restart": "no",
                    "x-docker-apps": {"job": {"schedule": {"every": "6h"}}},
                }
            }
        }
    )

    async def async_set_schedule(app_key, service, state):
        settings.schedules[service] = state

    manager = SimpleNamespace(
        definitions={"wiki": definition},
        installing=installing,
        get=lambda key: settings,
        display_name=lambda app: "Wiki",
        async_set_schedule=async_set_schedule,
    )
    schedules = Schedules(None, manager)
    made = []

    async def add(configs):
        made.extend(service for _, service, _ in configs)
        return True

    schedules._async_add = add
    asyncio.run(schedules.async_sync(SimpleNamespace(apps={"wiki": object()})))
    return made


def test__a_job_of_an_own_app_gets_its_schedule():
    assert sync_schedules(AppSettings(), {}) == ["backup"]


def test__a_job_of_a_store_app_waits_for_the_user():
    assert sync_schedules(AppSettings(store={"app_id": "wiki"}), {}) == []


def test__an_app_being_installed_gets_no_schedule_yet():
    # its containers are there before it is known as a store app
    settings = AppSettings()
    assert sync_schedules(settings, {"wiki": "store/wiki"}) == []
    assert settings.schedules == {}  # the install records the user's choice
