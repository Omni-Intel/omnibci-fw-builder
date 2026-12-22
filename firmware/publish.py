"""Hand off one build to the isolated archive service over a local socket."""

import json
import os
import re
import socket
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from deploy.retention import inspect_run, verified_files
from .projects import PROJECTS
from .ncs_bundle import NCS_LOG

SOCKET = "/run/omnibci-fw-archive.sock"
MAX_FILE = 32 << 20


def publish(project, board, commit, run, log, dist=None):
    files = [log]
    if dist is not None:
        files.extend(dist.iterdir())
    header = [project.name, board, commit, run, [[p.name, p.stat().st_size] for p in files]]
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(60)
        client.connect(SOCKET)
        client.sendall(json.dumps(header).encode() + b"\n")
        for path in files:
            with path.open("rb") as stream:
                client.sendfile(stream)
        client.shutdown(socket.SHUT_WR)
        with client.makefile("rb") as reply:
            if reply.readline(16) != b"OK\n":
                raise RuntimeError("Node archive rejected the build. Check the archive service journal.")


def receive(stream, root: Path) -> None:
    # The sender cannot select an arbitrary destination, overwrite a previous
    # run or submit links. Verify the private copy before publishing it.
    header = stream.readline(4096)
    if not header.endswith(b"\n"):
        raise ValueError("Missing archive header")
    name, board, commit, run, files = json.loads(header)
    project = PROJECTS[name]
    if (board not in project.boards or not re.fullmatch("[0-9a-f]{40}", commit)
            or not re.fullmatch("[1-9][0-9]*-[1-9][0-9]*", run)):
        raise ValueError("Invalid archive destination")
    allowed_counts = (4,) if project.ncs else (1, 6, 7)
    if len(files) not in allowed_counts or files[0][0] != "build.log":
        raise ValueError("Invalid archive contents")
    failed = len(files) == 1
    state = root / name
    base = state / ("failed" if failed else "archive") / board / commit
    base.mkdir(parents=True, exist_ok=True)
    if base.resolve() != base:
        raise ValueError("Linked destination")
    with tempfile.TemporaryDirectory(dir=state) as tmp:
        path = Path(tmp) / commit / run
        (path / "dist").mkdir(parents=True)
        for index, (filename, size) in enumerate(files):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,180}", filename) or not 0 <= size <= MAX_FILE:
                raise ValueError("Invalid archive entry")
            dest = (path / "dist" if index else path) / filename
            with dest.open("xb") as out:
                chunk = stream.read(size)
                if len(chunk) != size:
                    raise ValueError("Truncated archive")
                out.write(chunk)
        if stream.read(1):
            raise ValueError("Unexpected trailing data")
        if project.ncs and (path / "build.log").read_bytes() != NCS_LOG:
            raise ValueError("Unexpected NCS log")
        if failed:
            os.link(path / "build.log", base / f"{run}.log")
        else:
            verified_files(inspect_run(path, project, board, datetime.now(UTC)))
            # A completed run is nonempty, so a duplicate rename fails atomically.
            path.rename(base / run)


if __name__ == "__main__":
    os.umask(0o077)
    receive(sys.stdin.buffer, Path("/var/lib/github-runner/projects"))
    print("OK", flush=True)
