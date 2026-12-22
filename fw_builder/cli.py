"""Provide offline execution and content-checked artifact storage."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

from .archive import metadata, read_info, verify
from .config import ENVIRONMENTS, IMAGES, PROJECTS, RESOURCES, revision
from .publish import publish
from .runtime import execute
from .security import guard
from .workspace import Job, output


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("version", "doctor", "guard", "cleanup", "checkout"):
        actions.add_parser(name)
    env = actions.add_parser("env").add_subparsers(dest="op", required=True)
    env.add_parser("list")
    env.add_parser("inspect").add_argument("name", choices=ENVIRONMENTS)
    run = actions.add_parser("exec", allow_abbrev=False)
    run.add_argument("name", choices=ENVIRONMENTS)
    group = run.add_mutually_exclusive_group()
    group.add_argument("--with-secrets", action="store_true")
    group.add_argument("--without-secrets", action="store_true")
    run.add_argument("--verify", action="store_true")
    actions.add_parser("archive").add_argument("--name", required=True)
    actions.add_parser("verify").add_argument("path", type=Path)
    history = actions.add_parser("history")
    history.add_argument("--root", type=Path, default=Path("/var/lib/github-runner/projects"))
    history.add_argument("--limit", type=int, default=20)
    argv = sys.argv[1:]
    pos = argv.index("--") if argv[:1] == ["exec"] and "--" in argv else len(argv)
    args = parser.parse_args(argv[:pos])
    try:
        if args.action == "env":
            print(json.dumps(ENVIRONMENTS[args.name], indent=2) if args.op == "inspect" else "\n".join(ENVIRONMENTS))
        elif args.action == "version":
            print("fw-builder", revision())
        elif args.action == "doctor":
            for name, cfg in ENVIRONMENTS.items():
                with (IMAGES / cfg["image"]).open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != cfg["sha256"]:
                        raise ValueError(f"Unexpected image for {name}")
                print(name, "OK")
            for name, item in RESOURCES.items():
                if not os.access(item["source"], os.R_OK):
                    raise ValueError(f"Missing resource {name}")
                print(name, "OK")
            subprocess.run(["apptainer", "--version"], check=True)
        elif args.action in ("guard", "cleanup"):
            guard(completed=args.action == "cleanup")
        elif args.action == "verify":
            print("Verified", verify(args.path.resolve())["commit"])
        elif args.action == "history":
            records = []
            for project in PROJECTS:
                for path in (args.root / project / "archive").glob("*/*/*/build-info.json"):
                    records.append((read_info(path.parent)["created_utc"], path.parent))
            for date, path in sorted(records, reverse=True)[:args.limit]:
                print(date, path)
        else:
            job = Job()
            if args.action == "checkout":
                job.checkout()
            elif args.action == "exec":
                return execute(job, args.name, argv[pos + 1:], secrets=args.with_secrets, verify=args.verify)
            elif args.action == "archive":
                data = metadata(job, args.name)
                publish(job.dist, data)
                output("dist", job.dist)
                print(f"Archived {data['name']} from {job.commit} on {job.slot}")
    except (OSError, KeyError, ValueError, RuntimeError, tarfile.TarError, subprocess.SubprocessError) as exc:
        print(f"fw-builder: {exc}", file=sys.stderr)
        return 1
    return 0
