"""Load the operator-owned environment, resource and repository policies."""

import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config" if (ROOT / "config/access.toml").is_file() else Path(sys.prefix) / "etc/fw-builder"
IMAGES = Path("/opt/omnibci-ci/images")


def load(name):
    with (CONFIG / (name + ".toml")).open("rb") as stream:
        return tomllib.load(stream)


@dataclass(frozen=True)
class Project:
    name: str
    repository: str
    repository_id: int
    environments: tuple
    resources: tuple


ENVIRONMENTS = load("environments")["environments"]
RESOURCES = load("resources")["resources"]
PROJECTS = {key: Project(key, item["name"], item["id"], tuple(item["environments"]), tuple(item["resources"]))
            for key, item in load("access")["repositories"].items()}


def label(value):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}", value):
        raise ValueError("Invalid name")
    return value


def revision():
    path = ROOT / "REVISION"
    return path.read_text().strip() if path.is_file() else "local"


def environment(project, name):
    if name not in project.environments:
        raise ValueError("Environment denied")
    config = ENVIRONMENTS[label(name)]
    if config["network"] is not False or not re.fullmatch(r"[a-f0-9]{64}", config["sha256"]):
        raise ValueError("Invalid environment")
    return config, IMAGES / label(config["image"])
