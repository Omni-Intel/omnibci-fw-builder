"""Preview or prune completed CI builds on a Linux firmware node."""

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

if __name__ == "__main__":
    # Import only from the installed builder when invoked with python -I.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from firmware.artifacts import read_file, verify
from firmware.projects import PROJECTS, Project

MIN_BUILDS = 10
MANIFEST_LIMIT = 65536
INVALID = (KeyError, TypeError, ValueError, FileNotFoundError, NotADirectoryError)


def lifetime(ref: str) -> timedelta | None:
    if ref.startswith("refs/tags/"):
        return None
    if ref in {"refs/heads/main", "refs/heads/master"}:
        return timedelta(days=180)
    if re.fullmatch(r"refs/heads/\S+|refs/pull/[0-9]+/(merge|head)", ref):
        return timedelta(days=30)
    raise ValueError("Unrecognized CI ref")


@dataclass(frozen=True)
class Build:
    path: Path
    created: datetime
    ref: str
    ttl: timedelta | None
    identity: tuple[int, int]
    digest: bytes

    def order(self):
        run, attempt = self.path.name.split("-")
        return self.created, int(run), int(attempt), self.path.parent.name


def inspect_run(path: Path, project: Project, board: str, now: datetime) -> Build:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or path.resolve(strict=True) != path:
        raise ValueError("Unexpected run directory")
    dist = path / "dist"
    if dist.is_symlink() or (dist / "manifest.json").is_symlink():
        raise ValueError("Linked bundle or manifest")
    raw = read_file(dist, "manifest.json", MANIFEST_LIMIT)
    data = json.loads(raw)
    if (
        data["project"] != project.name
        or data["repository"] != project.repository
        or data["board"] != board
        or data["commit"] != path.parent.name
        or data["run"] != path.name
        or data["signed"] is not bool(project.ncs)
        or not isinstance(data["version"], str)
        or not isinstance(data["artifacts"], dict)
    ):
        raise ValueError("Manifest does not match the CI archive")
    created = datetime.fromisoformat(data["created_utc"])
    if created.utcoffset() != timedelta(0) or created > now:
        raise ValueError("Invalid UTC build time")
    ref = data["ref"]
    if not isinstance(ref, str):
        raise TypeError("Invalid ref")
    return Build(path, created, ref, lifetime(ref), (info.st_dev, info.st_ino), hashlib.sha256(raw).digest())


def verified_files(build: Build) -> set[str]:
    path = build.path
    if {p.name for p in path.iterdir()} != {"dist", "build.log"} or not stat.S_ISREG(
        (path / "build.log").lstat().st_mode
    ):
        raise ValueError("Unexpected build contents")
    dist = path / "dist"
    if dist.resolve(strict=True) != dist or any(not stat.S_ISREG(p.lstat().st_mode) for p in dist.iterdir()):
        raise ValueError("Unexpected bundle contents")
    manifest = verify(dist)
    outputs = manifest["artifacts"]
    if PROJECTS[manifest["project"]].ncs:
        return {outputs["release"]["file"], "manifest.json", "SHA256SUMS"}
    kinds = {"factory", "ota", "symbols"}
    if manifest["board"] != "v2":
        kinds.add("board_manifest")
    files = {outputs[key]["file"] for key in kinds} | {"manifest.json", "SHA256SUMS"}
    if set(outputs) != kinds or {p.name for p in dist.iterdir()} != files:
        raise ValueError("Bundle contains unrecognized files")
    return files


@contextmanager
def directory(name, parent=None):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def remove_run(build: Build, files: set[str]) -> None:
    # Pin the verified directory. Never recursively delete a path from a manifest.
    path = build.path
    with directory(path.parent) as commit, directory(path.name, commit) as run:
        info = os.fstat(run)
        if (info.st_dev, info.st_ino) != build.identity or set(os.listdir(run)) != {"dist", "build.log"}:
            raise RuntimeError("Run changed during pruning")
        with directory("dist", run) as dist:
            fd = os.open("manifest.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dist)
            with os.fdopen(fd, "rb") as stream:
                digest = hashlib.sha256(stream.read(MANIFEST_LIMIT + 1)).digest()
            if digest != build.digest or set(os.listdir(dist)) != files:
                raise RuntimeError("Bundle changed during pruning")
            for name in files:
                os.unlink(name, dir_fd=dist)
        os.rmdir("dist", dir_fd=run)
        os.unlink("build.log", dir_fd=run)
        os.rmdir(path.name, dir_fd=commit)
    # A build may already be using the same commit directory for a new run.


def prune_board(root: Path, project: Project, board: str, now: datetime, apply: bool) -> int:
    import fcntl

    folder = root / project.name / "archive" / board
    if not folder.exists():
        return 0
    if folder.resolve(strict=True) != folder:
        raise ValueError(f"Refusing linked board directory {folder}")
    builds = []
    skipped = protected = expired = removed = 0
    with directory(folder) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for commit in folder.iterdir():
            if not re.fullmatch("[0-9a-f]{40}", commit.name) or not stat.S_ISDIR(commit.lstat().st_mode):
                skipped += 1
                continue
            for path in commit.iterdir():
                if not re.fullmatch("[1-9][0-9]*-[1-9][0-9]*", path.name):
                    skipped += 1
                    continue
                try:
                    builds.append(inspect_run(path, project, board, now))
                except INVALID as exc:
                    print(f"Skip {path!s} ({exc!r})", file=sys.stderr)
                    skipped += 1

        for build in sorted(builds, key=Build.order, reverse=True):
            if protected >= MIN_BUILDS and (build.ttl is None or now - build.created < build.ttl):
                continue
            try:
                # Validate the ten newest usable builds and every deletion candidate.
                files = verified_files(build)
                if inspect_run(build.path, project, board, now) != build:
                    raise ValueError("Run changed during verification")
            except INVALID as exc:
                print(f"Skip {build.path!s} ({exc!r})", file=sys.stderr)
                skipped += 1
                continue
            if protected < MIN_BUILDS:
                protected += 1
                continue
            expired += 1
            if apply:
                remove_run(build, files)
                removed += 1
            action = "Removed" if apply else "Would remove"
            print(f"{action} {build.path.relative_to(root)} {build.ref!r} {build.created.isoformat()}")

    print(
        f"{project.name}/{board} protected={protected} expired={expired} removed={removed} skipped={skipped}"
    )
    return removed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--apply", action="store_true", help="remove expired builds after verification")
    args = parser.parse_args()
    now = datetime.now(UTC)
    root = Path(os.getenv("OMNI_FW_ROOT", "~/.local/share/omnibci-fw-builder")).expanduser()
    print("Applying archive retention" if args.apply else "Preview only. No files will be removed.")
    for project in PROJECTS.values():
        for board in project.boards:
            prune_board(root, project, board, now, args.apply)


if __name__ == "__main__":
    main()
