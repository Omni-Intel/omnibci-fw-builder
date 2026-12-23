"""Allocate a job directory independent of workflow-controlled path fragments."""

import os
import re
from pathlib import Path

from .config import CACHE_ROOT, RUNTIME_ROOT, label
from .security import job_project, slot
from .snapshot import snapshot


class Job:
    def __init__(self):
        self.project = job_project()
        self.slot = slot()
        self.commit = os.environ["GITHUB_SHA"]
        self.run = os.environ["GITHUB_RUN_ID"] + "-" + os.environ["GITHUB_RUN_ATTEMPT"]
        if not re.fullmatch("[0-9a-f]{40}", self.commit) or not re.fullmatch(
            "[1-9][0-9]*-[1-9][0-9]*", self.run
        ):
            raise ValueError("Invalid job identity")
        self.path = (
            RUNTIME_ROOT / self.slot / "jobs" / label(self.project.name) / self.run
        )
        self.src = self.path / "src"
        self.dist = self.path / "out"
        self.report = self.path / "verified.json"
        self.cache = CACHE_ROOT / self.project.name

    def checkout(self):
        if self.path.resolve() != self.path:
            raise ValueError("Linked job directory")
        self.path.mkdir(parents=True)
        self.dist.mkdir()
        snapshot(self.project, self.commit, self.src, os.environ.pop("GH_TOKEN"))
        output("source", self.src)


def output(name, path):
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as out:
        print(f"{name}={path}", file=out)
