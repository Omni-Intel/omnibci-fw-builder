"""Transport checks shared by the client, archive receiver and retention service."""

import hashlib
import json
import os
import re
import stat
from datetime import UTC, datetime

from .config import environment, image_identity, label, revision

MAX_FILES = 64
MAX_SIZE = 32 << 20
MAX_TOTAL = 128 << 20
LIMIT = 65536


def check_entries(entries):
    if not 1 <= len(entries) <= MAX_FILES:
        raise ValueError("Empty or oversized file list")
    total = 0
    for name, entry in entries.items():
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,180}", name):
            raise ValueError("Unsafe artifact name")
        size = entry["bytes"]
        if (
            type(size) is not int
            or not 0 < size <= MAX_SIZE
            or not re.fullmatch("[a-f0-9]{64}", entry["sha256"])
        ):
            raise ValueError("Invalid artifact metadata")
        total += size
    if total > MAX_TOTAL:
        raise ValueError("Bundle too large")


def inventory(dist):
    if dist.resolve(strict=True) != dist:
        raise ValueError("Linked artifact directory")
    entries = {}
    for path in dist.iterdir():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Only unlinked regular files are accepted")
        entries[path.name] = {"bytes": info.st_size, "sha256": "0" * 64}
    check_entries(entries)
    for name, entry in entries.items():
        with os.fdopen(
            os.open(dist / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
        ) as stream:
            entry["sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
    return entries


def read_info(path):
    info = path / "build-info.json"
    if (
        path.resolve(strict=True) != path
        or info.is_symlink()
        or not info.is_file()
        or info.stat().st_size > LIMIT
    ):
        raise ValueError("Invalid build metadata")
    return json.loads(info.read_bytes())


def verify(path):
    data = read_info(path)
    if inventory(path / "dist") != data["files"]:
        raise ValueError("Archive inventory mismatch")
    return data


def metadata(job, name):
    report = json.loads(job.report.read_bytes())
    env = report["environment"]
    _, image = environment(job.project, env)
    current = image_identity(image)
    if report.get("image") != current:
        raise ValueError("Image changed before archive; retry the build")
    if report["files"] != inventory(job.dist):
        raise ValueError("Output changed after verification")
    return {
        "project": job.project.name,
        "repository": job.project.repository,
        "name": label(name),
        "environment": env,
        "image_sha256": current["sha256"],
        "builder_commit": revision(),
        "commit": job.commit,
        "ref": os.environ["GITHUB_REF"],
        "run": job.run,
        "runner": job.slot,
        "created_utc": datetime.now(UTC).isoformat(),
        "files": report["files"],
    }
