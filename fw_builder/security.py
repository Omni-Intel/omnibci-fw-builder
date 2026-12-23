"""Actions repository identity, event allowlist and slot cleanup."""

import json
import os
import re
import shutil
from pathlib import Path

from .config import PROJECTS, RUNTIME_ROOT, Project, pool_config


def allowed_event(project: Project, event: str, payload: dict) -> bool:
    repo = payload["repository"]
    if (
        repo["private"] is not True
        or repo["full_name"] != project.repository
        or repo["id"] != project.repository_id
    ):
        return False
    if event == "pull_request":
        head = payload["pull_request"]["head"]["repo"]
        return bool(head) and head["id"] == repo["id"]
    return event in {"push", "workflow_dispatch"}


def job_project() -> Project:
    payload = json.loads(
        Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8")
    )
    for project in PROJECTS.values():
        if os.environ["GITHUB_REPOSITORY"] == project.repository and allowed_event(
            project, os.environ["GITHUB_EVENT_NAME"], payload
        ):
            return project
    raise ValueError("Untrusted firmware job")


def slot(pool_path: Path | None = None) -> str:
    prefix = pool_config(pool_path)["prefix"]
    name = os.environ["FW_BUILDER_SLOT"]
    if not re.fullmatch(rf"{re.escape(prefix)}-(?:0[1-9]|[1-9][0-9])", name):
        raise ValueError("Unknown firmware runner")
    return name


def clean_slot(root: Path) -> None:
    # Never derive deletion targets from a workflow path or follow a job symlink.
    # Never traverse runner/ or diag/ so registration credentials stay untouched.
    if root.resolve(strict=True) != root:
        raise ValueError("Linked runner directory")
    folders = [root / "jobs", root / "home"]
    work = root / "work"
    if work.is_symlink():
        raise ValueError("Linked work directory")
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
    root = RUNTIME_ROOT / slot()
    clean_slot(root)
    if not completed:
        # Create the repository work directory before the runner enters job steps.
        repo = os.environ["GITHUB_REPOSITORY"].split("/")[1]
        (root / "work" / repo / repo).mkdir(parents=True, exist_ok=True)
