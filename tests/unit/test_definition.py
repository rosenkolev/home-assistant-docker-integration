# cspell:words Koppeln
import yaml

from custom_components.docker_apps._definition import (
    duration,
    parse_definition,
    render_body,
    requirement_loops,
    value_at,
)

SPEAKER = """
name: speaker
x-docker-apps:
  requires:
    - app: mosquitto
      condition: healthy
      timeout: 2m
    - port: 192.168.0.10:1883
  mqtt: true
  http:
    poll: /api/state
    port: 8780
    interval: 15s
  entities:
    phone:
      platform: sensor
      name: Connected phone
      value: status.devices.0.name
    pairing:
      platform: binary_sensor
      value: pairing_secs_left
    pair:
      platform: button
      press: { path: /api/pair }
    volume:
      platform: number
      value: volume
      set: { path: /api/volume, body: { volume: "{value}" } }
    jack:
      platform: switch
      value: outputs.0.enabled
      turn_on: { path: /api/outputs/enable, method: put }
      turn_off: { path: /api/outputs/enable }
services:
  speaker:
    image: speaker:1
  db:
    image: postgres:16
    x-docker-apps:
      description: { en_us: Holds the catalog }
      optional: true
  office:
    image: office:1
    profiles: [office]
"""


def test__parse_definition_reads_every_part():
    definition = parse_definition(yaml.safe_load(SPEAKER))
    assert definition.problems == []
    assert [(r.app, r.condition, r.timeout) for r in definition.requires] == [
        ("mosquitto", "healthy", 120),
        (None, "started", 60),
    ]
    assert definition.mqtt["host"] == "MQTT_HOST"
    assert (definition.http.poll, definition.http.port, definition.http.interval) == (
        "/api/state",
        8780,
        15,
    )
    assert {k: e.platform for k, e in definition.entities.items()} == {
        "phone": "sensor",
        "pairing": "binary_sensor",
        "pair": "button",
        "volume": "number",
        "jack": "switch",
    }
    assert definition.entities["pair"].press.method == "POST"
    assert definition.entities["jack"].turn_on.method == "PUT"
    services = definition.services
    assert not services["speaker"].optional and services["speaker"].enabled
    assert services["db"].optional and services["db"].description == "Holds the catalog"
    # a profile makes a service optional and off
    assert services["office"].optional and not services["office"].enabled


def test__parse_definition_skips_only_what_is_wrong():
    data = yaml.safe_load(SPEAKER)
    entities = data["x-docker-apps"]["entities"]
    entities["pair"]["unit"] = "%"  # a button has no unit
    entities["Bad Key"] = {"platform": "sensor", "value": "x"}
    entities["light"] = {"platform": "light"}
    entities["volume"]["min"] = 100  # not below max
    data["services"]["speaker"]["x-docker-apps"] = {"enabled": False}
    data["x-docker-apps"]["http"]["interval"] = "2s"
    definition = parse_definition(data)
    problems = " | ".join(definition.problems)
    for part in ("entities.pair", "entities.Bad Key", "entities.light", "http"):
        assert part in problems

    # without a valid poll, entities with a value are left out too
    assert definition.entities == {}
    assert definition.services["speaker"].enabled  # required stays on
    del entities["pair"]["unit"]
    data["x-docker-apps"]["http"]["interval"] = "20s"
    assert set(parse_definition(data).entities) == {"phone", "pairing", "pair", "jack"}


def test__parse_definition_never_raises():
    for data in (
        None,
        "text",
        [],
        {"x-docker-apps": "x"},
        {"services": {"a": None}},
        {"services": ["a", "b"]},
    ):
        assert parse_definition(data).entities == {}

    # a platform that is no text (unhashable) is a problem, not a TypeError
    for platform in (["button"], {"button": 1}):
        data = {"x-docker-apps": {"entities": {"a": {"platform": platform}}}}
        definition = parse_definition(data)
        assert definition.entities == {}
        assert any("platform must be one of" in p for p in definition.problems)


def test__a_required_port_must_be_a_port():
    for port, ok in (
        ("db:5432", True),
        ("db:65535", True),
        ("db:0", False),
        ("db:99999", False),
    ):
        data = {"x-docker-apps": {"requires": [{"port": port}]}}
        assert bool(parse_definition(data).requires) is ok, port


def test__a_wrong_required_port_names_the_port_range():
    data = {"x-docker-apps": {"requires": [{"port": "db:99999"}]}}
    (problem,) = parse_definition(data).problems
    assert "between 1 and 65535" in problem
    assert "extra keys" not in problem


def test__a_number_range_must_be_finite():
    for key, value in (("min", ".nan"), ("max", ".inf"), ("step", ".inf")):
        data = yaml.safe_load(SPEAKER)
        data["x-docker-apps"]["entities"]["volume"][key] = yaml.safe_load(value)
        definition = parse_definition(data)
        assert "volume" not in definition.entities, key
        assert any("is not a number" in p for p in definition.problems), key


def test__an_entity_name_per_language_is_its_english_name():
    data = yaml.safe_load(SPEAKER)
    entities = data["x-docker-apps"]["entities"]
    entities["pair"]["name"] = {"de": "Koppeln", "en": "Pair"}
    entities["jack"]["name"] = ["Jack"]
    definition = parse_definition(data)
    assert definition.entities["pair"].name == "Pair"
    assert "jack" not in definition.entities
    assert any(p.startswith("entities.jack") for p in definition.problems)


def test__a_service_description_per_language():
    data = {
        "services": {
            "db": {"x-docker-apps": {"description": {"de": "Hallo", "en": "Hello"}}}
        }
    }
    db = parse_definition(data).services["db"]
    assert db.text("de") == "Hallo"
    assert db.text("de-AT") == "Hallo"
    # English, and no language, are the English text, not the first one
    assert db.text("en") == db.text(None) == db.text("fr") == "Hello"


def test__a_short_interval_gets_a_shorter_timeout():
    data = {"x-docker-apps": {"http": {"poll": "/s", "interval": "5s"}}}
    http = parse_definition(data).http
    assert (http.interval, http.timeout) == (5, 4)
    data["x-docker-apps"]["http"]["timeout"] = "5s"
    assert parse_definition(data).http is None  # not shorter than the interval


def test__ports_lists_the_ports_entities_call():
    definition = parse_definition(yaml.safe_load(SPEAKER))
    assert definition.ports() == {8780}
    data = yaml.safe_load(SPEAKER)
    data["x-docker-apps"]["entities"]["pair"]["press"]["port"] = 9000
    assert parse_definition(data).ports() == {8780, 9000}


def test__a_body_key_yaml_reads_as_a_boolean_is_refused():
    data = yaml.safe_load(SPEAKER)
    data["x-docker-apps"]["entities"]["jack"]["turn_on"]["body"] = yaml.safe_load(
        "{on: true}"
    )
    definition = parse_definition(data)
    assert "jack" not in definition.entities
    assert any("quote it" in p for p in definition.problems)


def test__duration():
    assert duration(30) == 30
    assert duration("5m") == 300
    assert duration("1h") == 3600


def test__value_at_and_render_body():
    data = {"status": {"devices": [{"name": "Phone"}]}, "volume": 5}
    assert value_at(data, "status.devices.0.name") == "Phone"
    assert value_at(data, "status.devices.3.name") is None
    assert value_at(data, "missing.x") is None
    assert render_body({"volume": "{value}", "text": "v={value}"}, 7) == {
        "volume": 7,
        "text": "v=7",
    }
    assert render_body(None) is None


def test__requirement_loops():
    assert requirement_loops({"a": ["b"], "b": ["a"], "c": ["a"]}) == ["a", "b"]
    assert requirement_loops({"a": ["b"], "b": []}) == []
