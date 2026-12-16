"""Jobs: services that run on a schedule or on demand, then stop."""

# cspell:words Инструменти

import pytest

from custom_components.docker_apps import apps as apps_module
from custom_components.docker_apps._compose import load_yaml
from custom_components.docker_apps._definition import parse_definition
from custom_components.docker_apps._models import ContainerInfo
from custom_components.docker_apps._store import parse_docker_apps_compose
from custom_components.docker_apps.apps import (
    SCHEDULE_OFF,
    SCHEDULE_WANTED,
    AppError,
    JobError,
)
from custom_components.docker_apps.schedules import automation_config, schedule_input
from custom_components.docker_apps.sensor import app_status
from tests.unit.test_store_install import manager  # noqa: F401 (fixture)

BACKUP = """
x-docker-apps:
  title: Backup
services:
  web:
    image: backup-ui:1
  run:
    image: backup:1
    restart: "no"
    x-docker-apps:
      job:
        schedule: {at: "3:30", days: [mon, THU]}
        timeout: 10m
"""


def test__every_24_hours_is_once_a_day():
    definition = parse_definition(
        {"services": {"a": {"x-docker-apps": {"job": {"schedule": {"every": "24h"}}}}}}
    )
    # a time pattern has no hour 24
    assert schedule_input(definition.jobs["a"]) == (
        [{"trigger": "time", "at": "00:00:00"}],
        [],
    )


def test__a_job_in_the_definition():
    definition = parse_definition(load_yaml(BACKUP))
    job = definition.jobs["run"]
    assert job.schedule.at == "03:30" and job.schedule.days == ["mon", "thu"]
    assert job.mode == "exit" and job.timeout == 600
    assert not definition.problems


@pytest.mark.parametrize(
    ("job", "problem"),
    [
        ({"schedule": {"at": "25:00"}}, "not a time"),
        ({"schedule": {"every": "7m"}}, "can't repeat evenly"),
        ({"schedule": {"every": "5h"}}, "can't repeat evenly"),
        ({"schedule": {"every": "1h", "days": ["mon"]}}, "days go with at"),
        ({"schedule": {}}, "give one of at, every"),
        ({"mode": "duration"}, "needs run_for"),
    ],
)
def test__a_wrong_job_is_named(job, problem):
    definition = parse_definition(
        {"services": {"run": {"image": "x", "x-docker-apps": {"job": job}}}}
    )
    assert not definition.jobs
    assert problem in definition.problems[0]


def test__a_job_that_restarts_by_itself_is_no_job():
    definition = parse_definition(
        {
            "services": {
                "run": {"image": "x", "restart": "always", "x-docker-apps": {"job": {}}}
            }
        }
    )
    assert not definition.jobs
    assert 'restart: "no"' in definition.problems[0]


def test__the_schedule_as_automation_triggers():
    definition = parse_definition(load_yaml(BACKUP))
    triggers, conditions = schedule_input(definition.jobs["run"])
    assert triggers == [{"trigger": "time", "at": "03:30:00"}]
    assert conditions == [{"condition": "time", "weekday": ["mon", "thu"]}]
    every = parse_definition(
        {
            "services": {
                "a": {
                    "image": "x",
                    "x-docker-apps": {"job": {"schedule": {"every": "15m"}}},
                },
                "b": {
                    "image": "x",
                    "x-docker-apps": {"job": {"schedule": {"every": "6h"}}},
                },
                "c": {"image": "x", "x-docker-apps": {"job": {}}},
            }
        }
    ).jobs
    assert schedule_input(every["a"]) == (
        [{"trigger": "time_pattern", "minutes": "/15"}],
        [],
    )
    assert schedule_input(every["b"])[0] == [
        {"trigger": "time_pattern", "hours": "/6", "minutes": 0}
    ]
    # on demand only: scheduled by the user at 03:00, to change in the automation
    assert schedule_input(every["c"]) == ([{"trigger": "time", "at": "03:00:00"}], [])
    config = automation_config("backup", "Backup", "run", definition.jobs["run"])
    assert config["id"] == "docker_apps_backup_run"
    assert config["use_blueprint"]["path"] == "docker_apps/run_job.yaml"
    assert config["use_blueprint"]["input"]["app"] == "backup"


def container(service, state="exited", exit_code=0):
    return ContainerInfo(
        key=service,
        id=service,
        name=service,
        app_key="backup",
        project="backup",
        service=service,
        image="x",
        image_id="x",
        state=state,
        exit_code=exit_code,
    )


def test__the_status_leaves_jobs_out():
    jobs = {"run": None}
    assert app_status([container("web", "running"), container("run")], None, jobs) == (
        "running"
    )
    assert app_status([container("run")], None, jobs) == "scheduled"
    assert app_status([container("run", "running")], None, jobs) == "running"


async def install(apps, text=BACKUP, **kwargs):
    data = await apps.client.async_fetch()
    key = await apps.async_install_store_app(
        parse_docker_apps_compose(text, "repo"), data=data, **kwargs
    )
    data = await apps.client.async_fetch()
    await apps.async_refresh_definitions(data)
    return key, data


def job_exits(apps, code=0):
    """The job's container stops by itself after its start, with this code."""
    client = apps.client
    action = client.async_container_action

    async def run(id, name):
        await action(id, name)
        found = client._get(id)
        if (
            name == "start"
            and found["Labels"].get("com.docker.compose.service") == "run"
        ):
            found["State"] = "exited"
            found["ExitCode"] = code

    client.async_container_action = run


async def test__install_makes_the_job_without_starting_it(manager):  # noqa: F811
    key, data = await install(manager, schedules=["run"])
    states = {c.service: c.state for c in data.app_containers(key)}
    assert states == {"web": "running", "run": "created"}
    assert manager.get(key).schedules == {"run": SCHEDULE_WANTED}


async def test__a_store_job_is_not_scheduled_unless_asked(manager):  # noqa: F811
    key, _ = await install(manager)
    assert manager.get(key).schedules == {"run": SCHEDULE_OFF}


async def test__starting_the_app_leaves_the_job(manager):  # noqa: F811
    key, data = await install(manager)
    await manager.async_app_action(key, data, "stop")
    manager.client.calls.clear()
    await manager.async_app_action(key, await manager.client.async_fetch(), "start")
    assert [n for a, n in manager.client.calls if a == "start"] == ["backup-web-1"]


async def test__run_a_job(manager, monkeypatch):  # noqa: F811
    monkeypatch.setattr(apps_module.asyncio, "sleep", _no_wait)
    key, data = await install(manager)
    job_exits(manager, 0)
    result = await manager.async_run_job(key, "run", data)
    assert result["ok"] and result["exit_code"] == 0
    assert result["log"] == "line 1\nline 2\n"
    assert not manager.running_jobs


async def test__a_failed_job_raises_with_its_result(manager, monkeypatch):  # noqa: F811
    monkeypatch.setattr(apps_module.asyncio, "sleep", _no_wait)
    key, data = await install(manager)
    job_exits(manager, 3)
    with pytest.raises(JobError, match="stopped with code 3") as err:
        await manager.async_run_job(key, "run", data)

    assert err.value.result["exit_code"] == 3


async def test__a_job_that_runs_too_long_is_stopped(manager, monkeypatch):  # noqa: F811
    key, data = await install(manager)
    calls = []

    async def watch(container_id, job, timeout):
        calls.append(timeout)
        return await original(container_id, job, timeout)

    original = manager._async_watch_job
    manager._async_watch_job = watch
    with pytest.raises(JobError, match="ran longer than 1 s"):
        await manager.async_run_job(key, "run", data, timeout=1)

    assert calls == [1]
    run = next(
        c
        for c in manager.client.containers.values()
        if c["Labels"]["com.docker.compose.service"] == "run"
    )
    assert run["State"] == "exited"  # stopped


async def test__a_job_requires_an_app_only_for_its_run(manager, monkeypatch):  # noqa: F811
    monkeypatch.setattr(apps_module.asyncio, "sleep", _no_wait)
    await install(
        manager,
        "x-docker-apps:\n  title: Db\nservices:\n  db:\n    image: postgres:16\n",
    )
    data = await manager.client.async_fetch()
    await manager.async_app_action("db", data, "stop")
    key, data = await install(
        manager, BACKUP.replace("timeout: 10m", "timeout: 10m\n        requires: [db]")
    )
    job_exits(manager, 0)
    manager.client.calls.clear()
    await manager.async_run_job(key, "run", data)
    calls = [(a, n) for a, n in manager.client.calls if n == "db-db-1"]
    assert calls == [("start", "db-db-1"), ("stop", "db-db-1")]


async def test__an_unknown_job_is_refused(manager):  # noqa: F811
    key, data = await install(manager)
    with pytest.raises(AppError, match="has no job web"):
        await manager.async_run_job(key, "web", data)


async def _no_wait(_seconds):
    return None


async def test__an_app_you_wrote_names_itself(manager, tmp_path):  # noqa: F811
    folder = tmp_path / "apps" / "tools"
    folder.mkdir(parents=True)
    (folder / "compose.yaml").write_text(
        "x-docker-apps:\n"
        "  title: {en: Tools, bg: Инструменти}\n"
        "  icon: https://example.com/tools.png\n"
        "  category: [Utilities]\n"
        "services:\n  run:\n    image: tools:1\n",
        encoding="utf-8",
    )
    path = folder.as_posix()
    manager.client.add_container(
        "tools-run-1", "tools:1", project="tools", service="run", working_dir=path
    )
    data = await manager.client.async_fetch()
    await manager.async_refresh_definitions(data)
    assert manager.display_name(data.apps["tools"]) == "Tools"
    assert manager.display_icon("tools") == "https://example.com/tools.png"
    assert manager.own_info("tools", "bg")["title"] == "Инструменти"
    assert manager.own_info("tools")["categories"] == ["Utilities"]
