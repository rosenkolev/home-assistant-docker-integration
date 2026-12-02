# cspell:words seccomp

from custom_components.docker_apps._access import approved_ports, host_access

APP = "/srv/apps/demo"
DATA = "/srv/data"


def access(service: dict) -> list[str]:
    return host_access({"services": {"app": service}}, APP, DATA)


def test__own_folders_ports_and_time_zone_are_no_access():
    assert (
        access(
            {
                "image": "demo",
                "ports": ["8080:80"],
                "volumes": [
                    "./config:/config",
                    f"{DATA}/demo:/data",
                    f"{DATA}/Media:/media",
                    "/etc/localtime:/etc/localtime:ro",
                    "cache:/cache",
                    "/tmp-anonymous",
                ],
            }
        )
        == []
    )


def test__entity_ports_the_app_doesnt_publish_are_access():
    compose = {
        "x-docker-apps": {
            "http": {"poll": "/state", "port": 8080},
            "entities": {
                "a": {"platform": "button", "press": {"path": "/a", "port": 2375}},
                "b": {"platform": "sensor", "value": "x"},
            },
        },
        "services": {"app": {"image": "demo", "ports": ["8080:80"]}},
    }
    found = host_access(compose, APP, DATA)
    # 8080 is the app's own port; 2375 is something else on the host
    assert found == [
        "Home Assistant calls port 2375 on the host for the app's entities"
    ]
    assert approved_ports([*found, "Host network"]) == {2375}


def test__each_kind_of_host_access_is_named():
    assert access(
        {
            "privileged": True,
            "network_mode": "host",
            "pid": "host",
            "cap_add": ["NET_ADMIN", "CAP_SYS_MODULE"],
            "security_opt": ["seccomp=unconfined"],
            "devices": ["/dev/ttyUSB0:/dev/ttyUSB0", {"source": "/dev/dri"}],
            "gpus": "all",
            "volumes": [
                "/var/run/docker.sock:/var/run/docker.sock",
                {"type": "bind", "source": "/proc", "target": "/host/proc"},
                "../../../etc:/host/etc",
                f"{DATA}:/all",
            ],
        }
    ) == [
        "Capability NET_ADMIN",
        "Capability SYS_MODULE",
        "Device /dev/dri",
        "Device /dev/ttyUSB0",
        "Full control of Docker (/var/run/docker.sock)",
        "GPU",
        "Host folder /etc",
        "Host folder /proc",
        "Host network",
        "Host processes",
        "Privileged mode (all devices, can leave the container)",
        "Security profile off (seccomp=unconfined)",
        f"The data of all apps ({DATA})",
    ]


def test__secrets_volumes_and_other_containers_are_named():
    compose = {
        "name": "demo",
        "services": {
            "app": {
                "image": "demo",
                "volumes_from": ["db", "homeassistant", "container:other:ro"],
                "network_mode": "container:vpn",
                "pid": "container:vpn",
                "secrets": ["sock"],
            },
            "db": {"image": "db", "volumes": ["data:/data"]},
        },
        "secrets": {"sock": {"file": "/var/run/docker.sock"}, "own": {"file": "./key"}},
        "configs": {"shadow": {"file": "/etc/shadow"}},
        "volumes": {
            "data": {},
            "mine": {"name": "demo_mine"},
            "root": {"driver_opts": {"type": "none", "o": "bind", "device": "/"}},
            "media": {"driver_opts": {"o": "bind", "device": f"{DATA}/media"}},
            "share": {"driver_opts": {"type": "nfs", "device": ":/export"}},
            "other": {"name": "immich_database"},
            "outside": {"external": True},
            "plugin": {"driver": "rclone"},
        },
    }
    assert host_access(compose, APP, DATA) == [
        "Existing volume immich_database",
        "Existing volume outside",
        "Full control of Docker (/var/run/docker.sock)",
        "Host folder /",
        "Host folder /etc/shadow",
        "The files of container homeassistant",
        "The files of container other",
        "The network of container vpn",
        "The processes of container vpn",
        "Volume driver rclone",
        "Volume share mounts :/export",
    ]


def test__a_port_published_only_for_udp_is_access():
    compose = {
        "x-docker-apps": {
            "http": {"poll": "/state", "port": 8080},
            "entities": {
                "a": {"platform": "button", "press": {"path": "/a", "port": 5353}}
            },
        },
        "services": {"app": {"image": "demo", "ports": ["8080:80", "5353:5353/udp"]}},
    }
    # the entities call over TCP: port 5353/tcp may be another service of the host
    assert host_access(compose, APP, DATA) == [
        "Home Assistant calls port 5353 on the host for the app's entities"
    ]
