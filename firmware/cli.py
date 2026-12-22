"""Build and inspect OmniBCI firmware."""

import argparse
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

from .artifacts import verify
from .build import build
from .ci import emit_gate, guard, job_project, slot
from .projects import PROJECTS, resolve


def state_dir(name: str) -> Path:
    root = Path(os.getenv("OMNI_FW_ROOT", "~/.local/share/omnibci-fw-builder")).expanduser()
    if "OMNI_FW_SLOT" in os.environ:
        return root / "runners" / slot() / "jobs" / name
    return root.resolve() / name


def execute(args: argparse.Namespace) -> None:
    if args.command == "list":
        for key, project in PROJECTS.items():
            print(key, project.repository, project.image, ", ".join(project.boards))
        return
    if args.command == "verify":
        result = verify(args.directory)
        print("Verified", result["device"], result["version"], result["commit"])
        return
    if args.command in {"guard", "cleanup"}:
        guard(completed=args.command == "cleanup")
        return

    project = PROJECTS[args.project]
    state = state_dir(project.name)
    if args.command == "gate":
        if job_project() != project:
            raise ValueError("Wrong project for gate")
        emit_gate(project, args.board)
    elif args.command == "history":
        records = []
        for board in project.select(args.board):
            for path in (state / "archive" / board).glob("*/*/dist/manifest.json"):
                data = json.loads(path.read_text())
                records.append((data["created_utc"], board, data["version"], data["commit"], path.parent))
        for record in sorted(records, reverse=True)[: args.limit]:
            print(*record)
    elif args.command == "build":
        boards = project.select(args.board)
        if args.ci and len(boards) != 1:
            raise ValueError("CI requires one board per job")
        commit = args.ref if args.ci else resolve(args.repo, args.ref)
        for board in boards:
            dist = build(project, board, args.repo, commit, state, args.images.resolve(), args.ci,
                         hal=args.hal.resolve())
            if args.ci:
                with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as out:
                    print(f"dist={dist}", file=out)
                version = json.loads((dist / "manifest.json").read_text())["version"]
                with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
                    if project.ncs:
                        print(f"**NCS {project.ncs}** · {version} · {slot()}\n\n"
                              f"Commit {commit}\n\nDevelopment keys · 8 images · 4 verified MCUboot "
                              "signatures. No hardware tests.", file=summary)
                        continue
                    print(f"**{project.boards[board]}** · {version} · ESP-IDF {project.idf}", file=summary)
                    print(
                        f"\nCommit {commit}\n\nUnsigned development build. No hardware tests.", file=summary
                    )


def main() -> int:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="list available firmware targets")
    commands.add_parser("cleanup", help="clear the current runner after a job")
    commands.add_parser("guard", help="check the runner job event")
    commands.add_parser("verify", help="check an unpacked bundle").add_argument("directory", type=Path)
    gate = commands.add_parser("gate", help="select the Actions matrix")
    history = commands.add_parser("history", help="list verified builds")
    history.add_argument("--limit", type=int, default=20)
    compile_ = commands.add_parser("build", help="test and compile a local Git revision")
    for command in (compile_, gate, history):
        command.add_argument("project", choices=PROJECTS)
        command.add_argument("--board", default="all")
    compile_.add_argument("--repo", type=Path, default=Path.cwd())
    compile_.add_argument("--ref", default="HEAD")
    compile_.add_argument("--images", type=Path, default=Path("/home/container"))
    compile_.add_argument("--hal", type=Path, default=Path("/opt/omnibci-ci/hal_stm32"))
    compile_.add_argument("--ci", action="store_true", help="check Actions identity and emit outputs")
    args = parser.parse_args()
    try:
        execute(args)
    except (
        OSError,
        ValueError,
        KeyError,
        RuntimeError,
        tarfile.TarError,
        subprocess.SubprocessError,
    ) as exc:
        print(f"fw: {exc}", file=sys.stderr)
        return 1
    return 0
