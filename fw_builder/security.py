"""Actions repository identity, event allowlist and slot cleanup."""

import json
import os
import re
import shutil
from pathlib import Path

from .config import PROJECTS, Project


def allowed_event(project: Project, event: str, payload: dict) -> bool:
    repo = payload["repository"]
    if (repo["private"] is not True or repo["full_name"] != project.repository
            or repo["id"] != project.repository_id):
        return False
    if event == "pull_request":
        head = payload["pull_request"]["head"]["repo"]
        return bool(head) and head["id"] == repo["id"]
    return event in {"push", "workflow_dispatch"}


def job_project() -> Project:
    payload = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    for project in PROJECTS.values():
        if (os.environ["GITHUB_REPOSITORY"] == project.repository
                and allowed_event(project, os.environ["GITHUB_EVENT_NAME"], payload)):
            return project
    raise ValueError("Untrusted firmware job")


def slot() -> str:
    name = os.environ["FW_BUILDER_SLOT"]
    if not re.fullmatch(r"tr-fw-[0-9]{2}", name):
        raise ValueError("Unknown firmware runner")
    return name


def clean_slot(root: Path) -> None:
    # Never derive deletion targets from a workflow path or follow a job symlink.
    if root.resolve(strict=True) != root:
        raise ValueError("Linked runner directory")
    folders = [root / "jobs", root / "home"]
    work = root / "runner" / "_work"
    if work.exists():
        if work.resolve(strict=True) != work:
            raise ValueError("Linked work directory")
        folders.extend(work / p.repository.split("/")[1] for p in PROJECTS.values())
    for folder in folders:
        if folder.is_symlink():
            raise ValueError("Linked cleanup directory")
        if folder.exists():
            for child in folder.iterdir():
                if child.is_symlink() or not child.is_dir():
                    child.unlink()
                else:
                    shutil.rmtree(child)


def guard(*, completed: bool = False) -> None:
    if not completed:
        job_project()
    root = Path("/var/lib/github-runner/runners") / slot()
    clean_slot(root)
    if not completed:
        # The runner creates this working directory before executing its start hook.
        repo = os.environ["GITHUB_REPOSITORY"].split("/")[1]
        (root / "runner" / "_work" / repo / repo).mkdir(parents=True, exist_ok=True)
