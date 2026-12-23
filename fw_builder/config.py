"""Load the operator-owned environment, resource and repository policies."""

import json
import os
import re
import stat
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG = (
    ROOT / "config"
    if (ROOT / "config/access.toml").is_file()
    else Path(sys.prefix) / "etc/fw-builder"
)
DEPLOY_ROOT = Path("/opt/omnibci-fw-builder")
RUNTIME_ROOT = DEPLOY_ROOT / "runtime"
CACHE_ROOT = DEPLOY_ROOT / "cache"
PROJECTS_ROOT = DEPLOY_ROOT / "projects"
IMAGES = DEPLOY_ROOT / "images"
IMAGE_METADATA = IMAGES / ".metadata.json"
POOL_CONFIG = DEPLOY_ROOT / "runner/pool.toml"
ACCESS_OVERRIDE = DEPLOY_ROOT / "access.toml"
PREFIX_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,20}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
META_FIELDS = ("dev", "ino", "size", "mtime_ns", "ctime_ns")


def load(name):
    with (CONFIG / (name + ".toml")).open("rb") as stream:
        return tomllib.load(stream)


def _check_root_file(
    path: Path, *, exact_mode: int | None = None, description: str = "file"
) -> os.stat_result:
    if path.is_symlink() or path.resolve(strict=True) != path:
        raise ValueError(f"Linked {description}: {path}")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Not a regular {description}: {path}")
    if os.name == "posix":
        mode = stat.S_IMODE(info.st_mode)
        if info.st_uid != 0 or info.st_gid != 0:
            raise ValueError(f"Unexpected owner on {description}: {path}")
        if exact_mode is not None:
            if mode != exact_mode:
                raise ValueError(
                    f"Unexpected permissions {oct(mode)} on {description}: {path}"
                )
        elif mode & 0o022:
            raise ValueError(f"Writable {description}: {path}")
    return info


def _load_access():
    override = ACCESS_OVERRIDE
    if override.exists() or override.is_symlink():
        _check_root_file(override, description="access policy")
        with override.open("rb") as stream:
            data = tomllib.load(stream)
    else:
        data = load("access")
    repos = data.get("repositories")
    if not isinstance(repos, dict) or not repos:
        raise ValueError("Missing repository allowlist")
    return repos


@dataclass(frozen=True)
class Project:
    name: str
    repository: str
    repository_id: int
    environments: tuple
    resources: tuple


ENVIRONMENTS = load("environments")["environments"]
RESOURCES = load("resources")["resources"]
PROJECTS = {
    key: Project(
        key,
        item["name"],
        item["id"],
        tuple(item["environments"]),
        tuple(item["resources"]),
    )
    for key, item in _load_access().items()
}


def label(value):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}", value):
        raise ValueError("Invalid name")
    return value


def version():
    path = ROOT / "VERSION"
    if path.is_file():
        return path.read_text(encoding="utf-8").strip()
    pyproject = ROOT / "pyproject.toml"
    if pyproject.is_file():
        with pyproject.open("rb") as stream:
            return str(tomllib.load(stream)["project"]["version"]).strip()
    return "0.0.0"


def revision():
    path = ROOT / "REVISION"
    return path.read_text(encoding="utf-8").strip() if path.is_file() else "local"


def pool_config(path: Path | None = None) -> dict:
    target = path if path is not None else POOL_CONFIG
    _check_root_file(target, description="pool configuration")
    with target.open("rb") as stream:
        data = tomllib.load(stream)
    prefix = data.get("prefix")
    slots = data.get("slots")
    if not isinstance(prefix, str) or not PREFIX_RE.fullmatch(prefix):
        raise ValueError("Invalid pool prefix")
    if type(slots) is not int or not 0 <= slots <= 99:
        raise ValueError("Invalid pool slot count")
    return {"prefix": prefix, "slots": slots}


def image_identity(image: Path, metadata_path: Path | None = None) -> dict:
    if image.parent.resolve(strict=True) != image.parent:
        raise ValueError(f"Linked image directory: {image.parent}")
    info = _check_root_file(image, exact_mode=0o444, description="image")
    meta_file = (
        metadata_path
        if metadata_path is not None
        else (image.parent / ".metadata.json")
    )
    _check_root_file(meta_file, description="image metadata")
    raw = json.loads(meta_file.read_bytes())
    entries = raw.get("images")
    if not isinstance(entries, dict) or image.name not in entries:
        raise ValueError(f"Missing image metadata for {image.name}")
    entry = entries[image.name]
    if not isinstance(entry, dict) or "sha256" not in entry:
        raise ValueError(f"Invalid image metadata for {image.name}")
    digest = entry["sha256"]
    if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
        raise ValueError(f"Invalid image digest for {image.name}")
    actual = (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )
    recorded = tuple(entry.get(field) for field in META_FIELDS)
    if any(type(v) is not int for v in recorded) or recorded != actual:
        raise ValueError(f"Stale image metadata for {image.name}")
    return {
        "image": image.name,
        "sha256": digest,
        "dev": info.st_dev,
        "ino": info.st_ino,
        "size": info.st_size,
        "mtime_ns": info.st_mtime_ns,
        "ctime_ns": info.st_ctime_ns,
    }


def environment(project, name):
    if name not in project.environments:
        raise ValueError("Environment denied")
    config = ENVIRONMENTS[label(name)]
    probe = config.get("probe")
    size = config.get("cache_max_size", "1G")
    if (
        config["network"] is not False
        or type(config["cache"]) is not bool
        or not isinstance(size, str)
        or not re.fullmatch(r"[1-9][0-9]*[KMG]", size)
        or type(config["jobs"]) is not int
        or not 1 <= config["jobs"] <= 64
        or not isinstance(probe, list)
        or not probe
        or not all(isinstance(part, str) and part for part in probe)
    ):
        raise ValueError("Invalid environment")
    return config, IMAGES / label(config["image"])
