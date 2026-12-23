"""Skip branch tests only when the matching release tag covers this commit."""

import os
import re
import subprocess
import tomllib
from pathlib import Path


def should_run(event, ref_type, commit):
    if event != "push" or ref_type != "branch":
        return True
    with Path("pyproject.toml").open("rb") as stream:
        version = tomllib.load(stream)["project"]["version"]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        return True
    tags = subprocess.check_output(["git", "tag", "--points-at", commit], text=True)
    return f"v{version}" not in tags.splitlines()


if __name__ == "__main__":
    run = should_run(
        os.environ["GITHUB_EVENT_NAME"],
        os.environ["GITHUB_REF_TYPE"],
        os.environ["GITHUB_SHA"],
    )
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print(f"should_run={str(run).lower()}", file=output)
