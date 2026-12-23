"""Receive one bounded, content-checked bundle on a local socket."""

import json
import os
import re
import socket
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from .archive import LIMIT, check_entries, verify
from .config import (
    PROJECTS,
    PROJECTS_ROOT,
    environment,
    image_identity,
    label,
    revision,
)

SOCKET = "/run/fw-builder.sock"
RUNNER_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,20}-(?:0[1-9]|[1-9][0-9])")


def publish(dist, data):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(60)
        client.connect(SOCKET)
        client.sendall(json.dumps(data).encode() + b"\n")
        for name in sorted(data["files"]):
            with (dist / name).open("rb") as stream:
                client.sendfile(stream)
        client.shutdown(socket.SHUT_WR)
        with client.makefile("rb") as reply:
            if reply.readline(16) != b"OK\n":
                raise RuntimeError(
                    "Archive rejected the build. Check the service journal."
                )


def receive(stream, root):
    header = stream.readline(LIMIT)
    if not header.endswith(b"\n"):
        raise ValueError("Invalid header")
    data = json.loads(header)
    project = PROJECTS[data["project"]]
    name = label(data["name"])
    _, image = environment(project, data["environment"])
    current = image_identity(image)
    commit, run = data["commit"], data["run"]
    if (
        project.repository != data["repository"]
        or current["sha256"] != data["image_sha256"]
        or data["builder_commit"] != revision()
        or not isinstance(data.get("runner"), str)
        or not RUNNER_NAME_RE.fullmatch(data["runner"])
        or not re.fullmatch("[0-9a-f]{40}", commit)
        or not re.fullmatch("[1-9][0-9]*-[1-9][0-9]*", run)
        or not re.fullmatch(
            r"refs/(heads/\S+|tags/\S+|pull/[0-9]+/(head|merge))", data["ref"]
        )
    ):
        raise ValueError("Invalid archive identity")
    check_entries(data["files"])
    state = root / project.name
    base = state / "archive" / name / commit
    if base.resolve() != base:
        raise ValueError("Linked destination")
    base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=state) as tmp:
        path = Path(tmp) / run
        dist = path / "dist"
        dist.mkdir(parents=True)
        for filename, entry in sorted(data["files"].items()):
            chunk = stream.read(entry["bytes"])
            if len(chunk) != entry["bytes"]:
                raise ValueError("Truncated archive")
            (dist / filename).write_bytes(chunk)
        if stream.read(1):
            raise ValueError("Unexpected trailing data")
        if image_identity(image) != current:
            raise ValueError("Image changed during archive; retry the build")
        data["created_utc"] = datetime.now(UTC).isoformat()
        (path / "build-info.json").write_text(
            json.dumps(data, indent=2), encoding="utf-8"
        )
        verify(path)
        path.rename(base / run)


if __name__ == "__main__":
    os.umask(0o077)
    receive(sys.stdin.buffer, PROJECTS_ROOT)
    print("OK", flush=True)
