"""Run the SDK offline, then atomically publish a validated firmware bundle."""

import os
import re
import secrets
import shutil
import signal
import subprocess
import tempfile
from collections import deque
from datetime import UTC, datetime
from pathlib import Path

from .artifacts import checksum, package
from .ci import job_project, slot
from .github import snapshot
from .ncs_bundle import NCS_LOG, package_ncs
from .publish import publish
from .projects import Project, export, resolve

ROOT = Path(__file__).resolve().parents[1]


def builder_revision() -> str:
    revision = ROOT / "REVISION"
    if revision.is_file():
        return revision.read_text().strip()
    return resolve(ROOT, "HEAD") if (ROOT / ".git").exists() else "local"


def compile_board(image: Path, tmp: Path, cache: Path, board: str, version: str, log: Path,
                  *, hal: Path | None = None) -> None:
    cache.mkdir(parents=True, exist_ok=True)
    for part in ("session", "build", "home"):
        (tmp / part).mkdir()
    if hal is not None and not (hal / ".git").is_dir():
        raise ValueError("Missing pinned STM32 HAL checkout")
    for path in (tmp, cache, ROOT, image, hal):
        if any(char in str(path) for char in ":,\n"):
            raise ValueError("Unsupported Apptainer bind path")
    command = [
        "apptainer",
        "run",
        "--userns",
        "--net",
        "--network",
        "none",
        "--containall",
        "--cleanenv",
        "--no-eval",
        "--no-mount",
        "hostfs,bind-paths",
        "--workdir",
        tmp / "session",
        "--pwd",
        "/src",
        "--bind",
        f"{tmp}/src:/src:ro",
        "--bind",
        f"{tmp}/build:/build",
        "--bind",
        f"{cache}:/ccache",
        "--env",
        "CCACHE_DIR=/ccache",
        "--env",
        "CCACHE_MAXSIZE=1G",
    ]
    if hal is None:
        command.extend(["--bind", f"{ROOT}/firmware/compile.sh:/compile.sh:ro",
                        image, "bash", "/compile.sh", board, version])
    else:
        command.extend(["--bind", f"{ROOT}/firmware/ncs.py:/ncs.py:ro",
                        "--bind", f"{hal}:/extra/hal_stm32:ro",
                        "--bind", "/opt/omnibci-ci/keys/development:/keys:ro",
                        image, "python3", "-IB", "/ncs.py", version])
    # Pass no workflow token, SSH agent, APPTAINER_BIND or other caller configuration.
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": str(tmp / "home")}
    with log.open("wb") as stream:
        with subprocess.Popen(
            command,
            stdout=stream,
            stderr=subprocess.STDOUT,
            env=env,
            cwd=tmp,
            start_new_session=True,
        ) as process:
            try:
                status = process.wait(timeout=1200)
            except BaseException:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                raise
    if hal is not None:
        # The build can read development keys. Never export its stdout or stderr.
        if status:
            raise RuntimeError(f"NCS build or signature verification failed ({status})")
        return
    with log.open(encoding="utf-8", errors="replace") as stream:
        tail = deque(maxlen=60)
        for line in stream:
            tail.append(line[:512].rstrip())
            if re.fullmatch(
                r"(100% tests passed, 0 tests failed out of \d+|Ran \d+ tests? in [\d.]+s)", line.strip()
            ):
                print(line.strip(), flush=True)
    if status:
        # Never interpret compiler output as GitHub workflow commands.
        marker = secrets.token_hex(16)
        print(f"::stop-commands::{marker}", *tail, f"::{marker}::", sep="\n")
        raise RuntimeError(f"Firmware tests or compilation failed with exit status {status}")


def build(
    project: Project, board: str, repo: Path, commit: str, state: Path, images: Path, ci: bool,
    *, hal: Path = Path("/opt/omnibci-ci/hal_stm32"),
) -> Path:
    image = images / project.image
    if not image.is_file():
        raise ValueError(f"Missing toolchain {image}")
    now = datetime.now(UTC)
    run = now.strftime("local-%Y%m%dT%H%M%S%fZ")
    ref = commit
    if ci:
        if os.environ["GITHUB_REPOSITORY"] != project.repository or os.environ["GITHUB_SHA"] != commit:
            raise ValueError("CI commit or repository mismatch")
        if job_project() != project:
            raise ValueError("Wrong project for runner")
        parent_cache = Path(os.environ["OMNI_FW_ROOT"]) / "cache" / slot() / project.name
        run = f"{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
        if not re.fullmatch(r"\d+-\d+", run):
            raise ValueError("Invalid CI build ID")
        ref = os.environ["GITHUB_REF"]
    else:
        parent_cache = state / "cache"
    parent = state / "archive" / board / commit
    state.mkdir(parents=True, exist_ok=True)
    dest = parent / run
    if dest.exists():
        raise FileExistsError(dest)

    print(f"Building {project.repository}@{commit} for {board} with {image.name}", flush=True)
    with tempfile.TemporaryDirectory(dir=state) as work:
        tmp = Path(work)
        if ci:
            snapshot(project, commit, tmp / "src", os.environ.pop("OMNI_GITHUB_TOKEN"))
        else:
            export(repo, commit, tmp / "src")
        version = project.version(lambda name: (tmp / "src" / name).read_text(encoding="utf-8"))
        parent.mkdir(parents=True, exist_ok=True)
        metadata = {
            "commit": commit,
            "ref": ref,
            "run": run,
            "created_utc": now.isoformat(),
            "builder_commit": builder_revision(),
            "image_sha256": checksum(image),
        }
        if ci:
            metadata["runner"] = slot()
        result = tmp / "result"
        result.mkdir()
        log = result / "build.log"
        if project.ncs:
            compile_board(image, tmp, tmp / "ccache", board, version, tmp / "build.log", hal=hal)
            package_ncs(project, board, version, tmp / "build", result / "dist", metadata)
            log.write_bytes(NCS_LOG)
        else:
            try:
                compile_board(image, tmp, parent_cache / board, board, version, log)
                package(project, board, version, tmp / "build" / board, result / "dist", metadata)
            except Exception:
                if log.is_file() and ci:
                    publish(project, board, commit, run, log)
                elif log.is_file():
                    failed = state / "failed" / board / commit
                    failed.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(log, failed / f"{run}.log")
                raise
        if ci:
            publish(project, board, commit, run, log, result / "dist")
        result.rename(dest)
    print(f"Verified {dest}/dist")
    return dest / "dist"
