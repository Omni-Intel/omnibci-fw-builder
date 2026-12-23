"""Run an argument vector in the selected offline environment."""

import contextlib
import fcntl
import json
import os
import signal
import subprocess
import tempfile
from pathlib import Path

from .archive import inventory
from .config import RESOURCES, environment, image_identity, revision


def command(job, name, argv, scratch, secrets=False, verify=False, ident=None):
    cfg, image = environment(job.project, name)
    if not argv or (verify and secrets):
        raise ValueError("Invalid verification options or missing command")
    if not image.is_file() or image.is_symlink():
        raise ValueError("Missing trusted image")
    if ident is None:
        ident = image_identity(image)
    shared = scratch if verify else job.path
    build = shared / "build"
    cache = job.cache / name if cfg["cache"] and not verify else shared / "cache"
    mounts = [
        (job.src, "/src", True),
        (build, "/build", False),
        (job.dist, "/out", verify),
        (cache, "/ccache", False),
    ]
    for resource in job.project.resources:
        item = RESOURCES[resource]
        if item.get("secret") and not secrets:
            continue
        if item["readonly"] is not True:
            raise ValueError("Resource must be read-only")
        mounts.append((Path(item["source"]), item["target"], True))
    for folder in (build, cache, scratch / "session", scratch / "home"):
        if folder.resolve() != folder:
            raise ValueError("Linked workspace")
        folder.mkdir(parents=True, exist_ok=True)
    args = [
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
        str(scratch / "session"),
        "--pwd",
        "/src",
    ]
    for source, target, readonly in mounts:
        if source.resolve(strict=True) != source or any(
            c in str(source) + target for c in ":,\n"
        ):
            raise ValueError("Invalid bind path")
        args.extend(["--bind", f"{source}:{target}" + (":ro" if readonly else "")])
    variables = {
        "SOURCE_DIR": "/src",
        "BUILD_DIR": "/build",
        "OUTPUT_DIR": "/out",
        "CACHE_DIR": "/ccache",
        "JOBS": cfg["jobs"],
        "ENV": name,
        "COMMIT": job.commit,
        "REPOSITORY": job.project.repository,
        "RUN_ID": job.run.split("-")[0],
        "RUN_ATTEMPT": job.run.split("-")[1],
        "RUNNER": job.slot,
        "REVISION": revision(),
        "IMAGE_SHA256": ident["sha256"],
    }
    for key, value in variables.items():
        args.extend(["--env", f"FW_BUILDER_{key}={value}"])
    args.extend(
        [
            "--env",
            "CCACHE_DIR=/ccache",
            "--env",
            "CCACHE_NOHARDLINK=1",
            "--env",
            "CCACHE_MAXSIZE=" + cfg.get("cache_max_size", "1G"),
        ]
    )
    return [*args, str(image), *argv]


def _load_pins(path: Path) -> dict:
    if not path.exists():
        return {}
    if path.is_symlink() or not path.is_file():
        raise ValueError("Invalid job image pin file")
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict) or any(
        not isinstance(pin, dict) for pin in data.values()
    ):
        raise ValueError("Invalid job image pin file")
    return data


def _record_pin(path: Path, name: str, ident: dict) -> None:
    pins = _load_pins(path)
    previous = pins.get(name)
    if previous is not None and previous != ident:
        raise ValueError(f"Image for {name} changed during job; retry the build")
    if previous != ident:
        pins[name] = ident
        path.write_text(json.dumps(pins, indent=2) + "\n", encoding="utf-8")


@contextlib.contextmanager
def cache_lease(path):
    """Workers share the directory lock. Only administrative cleanup needs exclusive access."""
    if path is None:
        yield
        return
    if path.resolve(strict=True) != path:
        raise ValueError("Linked cache directory")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


def execute(job, name, argv, *, secrets=False, verify=False):
    cfg, image = environment(job.project, name)
    ident = image_identity(image)
    pins_file = job.path / "images.json"
    _record_pin(pins_file, name, ident)
    job.report.unlink(missing_ok=True)
    before = inventory(job.dist) if verify else None
    persistent_cache = job.cache / name if cfg["cache"] and not verify else None
    with (
        cache_lease(persistent_cache),
        tempfile.TemporaryDirectory(dir=job.path) as tmp,
    ):
        scratch = Path(tmp)
        args = command(job, name, argv, scratch, secrets, verify, ident=ident)
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "HOME": str(scratch / "home"),
        }
        # Never expose secret-bearing output. Suppress Actions commands in compiler text.
        marker = os.urandom(16).hex()
        print(f"::stop-commands::{marker}", flush=True)
        try:
            with subprocess.Popen(
                args,
                cwd=tmp,
                env=env,
                start_new_session=True,
                stdout=subprocess.DEVNULL if secrets else None,
                stderr=subprocess.STDOUT,
            ) as proc:
                try:
                    status = proc.wait(timeout=1200)
                except BaseException:
                    if proc.poll() is None:
                        os.killpg(proc.pid, signal.SIGKILL)
                    raise
        finally:
            print(f"::{marker}::", flush=True)
    if status:
        return status if status > 0 else 128 - status
    if image_identity(image) != ident:
        raise ValueError(f"Image for {name} changed during execution; retry the build")
    if verify:
        if before != inventory(job.dist):
            raise ValueError("Output changed during verification")
        job.report.write_text(
            json.dumps({"environment": name, "image": ident, "files": before}),
            encoding="utf-8",
        )
    return 0
