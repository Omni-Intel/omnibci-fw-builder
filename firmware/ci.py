"""Gate branch/tag duplicates and restrict the two private runner instances."""

import json
import os
from pathlib import Path

from .projects import PROJECTS, Project, git, resolve


def allowed_event(project: Project, event: str, payload: dict) -> bool:
    repo = payload["repository"]
    if not repo["private"] or repo["full_name"] != project.repository:
        return False
    if event == "pull_request":
        head = payload["pull_request"]["head"]["repo"]
        return bool(head) and head["id"] == repo["id"]
    return event in {"push", "workflow_dispatch"}


def guard() -> None:
    project = PROJECTS[os.environ["OMNI_FW_PROJECT"]]
    payload = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    if not allowed_event(project, os.environ["GITHUB_EVENT_NAME"], payload):
        raise ValueError("Runner restricted to trusted events in its private repository")


def gate(project: Project, repo: Path, event: str, ref_type: str, sha: str) -> bool:
    if event != "push" or ref_type != "branch":
        return True
    if resolve(repo, "HEAD") != sha:
        raise ValueError("Gate checkout does not match the pushed commit")
    version = project.version(lambda path: git(repo, "show", f"{sha}:{path}"))
    expected = "v" + version.removeprefix("V")
    tags = git(repo, "tag", "--points-at", sha).splitlines()
    return expected not in tags


def emit_gate(project: Project, board: str) -> None:
    boards = project.select(board)
    run = gate(
        project,
        Path.cwd(),
        os.environ["GITHUB_EVENT_NAME"],
        os.environ["GITHUB_REF_TYPE"],
        os.environ["GITHUB_SHA"],
    )
    print(f"should_run={str(run).lower()}")
    print(f"boards={json.dumps(boards)}")
