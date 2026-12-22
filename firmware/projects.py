"""Read the trusted inventory and export a specific Git commit."""

import io
import re
import subprocess
import tarfile
import tomllib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Project:
    name: str
    repository: str
    repository_id: int
    idf: str
    boards: dict[str, str]

    @property
    def image(self) -> str:
        return f"esp-idf_{self.idf}.sif"

    def select(self, board: str) -> list[str]:
        if board == "all":
            return list(self.boards)
        if board not in self.boards:
            raise ValueError(f"Unknown board {board!r} for {self.name}")
        return [board]

    def version(self, read) -> str:
        version = read("VERSION").strip()
        if self.name == "esp32-v2":
            if not re.fullmatch(r"V\d+\.\d+(?:\.\d+)?", version):
                raise ValueError("Invalid V2 VERSION")
            declared = re.findall(
                r'^\s*#define\s+OMNIBCI_FIRMWARE_VERSION\s+"([^"]+)"',
                read("main/board_config.h"),
                re.MULTILINE,
            )
            if declared != [version]:
                raise ValueError("V2 VERSION and OMNIBCI_FIRMWARE_VERSION disagree")
        elif not re.fullmatch(r"\d+\.\d+\.\d+", version):
            raise ValueError("Invalid ESP32 VERSION")
        if len(version) > 30:
            raise ValueError("Firmware version is too long")
        return version


with Path(__file__).with_name("targets.toml").open("rb") as inventory:
    PROJECTS = {key: Project(key, **cfg) for key, cfg in tomllib.load(inventory).items()}


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()


def resolve(repo: Path, ref: str) -> str:
    return git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")


def export(repo: Path, commit: str, dest: Path) -> None:
    # Ignore untracked files, local SDK state and any dirty worktree changes.
    data = subprocess.check_output(["git", "-C", repo, "archive", "--format=tar", commit])
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tree:
        for entry in tree:
            if not (entry.isdir() or entry.isfile()):
                raise ValueError(f"Unsupported archive entry: {entry.name!r}")
            tree.extract(entry, dest, filter="data")
