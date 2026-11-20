from pathlib import Path, PurePosixPath

import yaml

COMPOSE = Path(__file__).resolve().parent.parent / "deploy" / "ops-server" / "compose.yml"


def targets(service: dict) -> list[str]:
    found = []
    for volume in service.get("volumes", []):
        if isinstance(volume, dict):
            found.append(volume["target"])
        else:
            found.append(str(volume).split(":")[1])
    return found


def test_no_mount_of_a_service_lies_inside_another_one_of_the_same_service():
    # Docker cannot create the mount point of /etc/pikett/rules inside a read-only /etc/pikett: the container does
    # not start (found when the rules.live mount was added next to the catalog mount).
    services = yaml.safe_load(COMPOSE.read_text())["services"]
    for name, service in services.items():
        paths = [PurePosixPath(t) for t in targets(service)]
        for outer in paths:
            for inner in paths:
                assert outer == inner or outer not in inner.parents, f"{name}: {inner} is inside {outer}"


def test_the_rules_dir_the_service_is_told_about_is_a_mount_of_its_own():
    service = yaml.safe_load(COMPOSE.read_text())["services"]["ops-service"]

    assert service["environment"]["RULES_DIR"] in targets(service)
