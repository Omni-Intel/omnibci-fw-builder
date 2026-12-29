"""Provide offline execution and content-checked artifact storage."""

import argparse
import contextlib
import grp
import hashlib
import json
import os
import pwd
import stat
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from pathlib import Path

from .archive import metadata, read_info, verify
from .config import (
    CACHE_ROOT,
    DEPLOY_ROOT,
    ENVIRONMENTS,
    IMAGES,
    POOL_CONFIG,
    PROJECTS,
    PROJECTS_ROOT,
    RESOURCES,
    RUNTIME_ROOT,
    SHA256_RE,
    environment,
    image_identity,
    label,
    load,
    pool_config,
    revision,
    version,
)
from .publish import publish
from .runtime import execute
from .security import guard
from .workspace import Job, output

KEY_PARTS = ("stm32", "e73", "dongle")


def _check_dir(
    path: Path, *, mode: int, group: str | None = None, uid: int = 0
) -> None:
    if path.is_symlink() or path.resolve(strict=True) != path:
        raise ValueError(f"Linked directory: {path}")
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Missing directory: {path}")
    if os.name == "posix":
        expected_gid = grp.getgrnam(group).gr_gid if group else 0
        if (
            info.st_uid != uid
            or info.st_gid != expected_gid
            or stat.S_IMODE(info.st_mode) != mode
        ):
            raise ValueError(f"Unexpected ownership or mode on {path}")


def _verify_trust_file(path: Path) -> dict:
    if path.is_symlink() or path.resolve(strict=True) != path:
        raise ValueError(f"Linked resource: {path}")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or not os.access(path, os.R_OK):
        raise ValueError(f"Unreadable resource: {path}")
    if os.name == "posix" and (
        info.st_uid != 0 or info.st_gid != 0 or (stat.S_IMODE(info.st_mode) & 0o022)
    ):
        raise ValueError(f"Unexpected ownership or mode on {path}")
    with path.open("rb") as stream:
        pins = tomllib.load(stream)
    if set(pins) != set(KEY_PARTS):
        raise ValueError("Invalid development trust keys")
    for part in KEY_PARTS:
        if not isinstance(pins[part], str) or not SHA256_RE.fullmatch(pins[part]):
            raise ValueError(f"Invalid trust fingerprint for {part}")
    return pins


def _verify_keys_dir(keys_dir: Path, expected_pins: dict) -> None:
    _check_dir(keys_dir.parent, mode=0o750, group="github-runner")
    _check_dir(keys_dir, mode=0o750, group="github-runner")
    expected_names = {f"{part}-signing.pem" for part in KEY_PARTS}
    actual_names = {entry.name for entry in keys_dir.iterdir()}
    if actual_names != expected_names:
        raise ValueError("Unexpected entries in development keys directory")
    expected_gid = grp.getgrnam("github-runner").gr_gid if os.name == "posix" else 0
    for part in KEY_PARTS:
        key = keys_dir / f"{part}-signing.pem"
        if key.is_symlink() or key.resolve(strict=True) != key:
            raise ValueError(f"Linked key: {key}")
        info = key.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Invalid key file: {key}")
        if os.name == "posix" and (
            info.st_uid != 0
            or info.st_gid != expected_gid
            or stat.S_IMODE(info.st_mode) != 0o440
        ):
            raise ValueError(f"Unexpected ownership or mode on {key}")
        proc = subprocess.run(
            [
                "openssl",
                "pkey",
                "-passin",
                "pass:",
                "-in",
                str(key),
                "-pubout",
                "-outform",
                "DER",
            ],
            check=True,
            capture_output=True,
        )
        actual = hashlib.sha256(proc.stdout).hexdigest()
        if actual != expected_pins[part]:
            raise ValueError(f"Wrong development key fingerprint for {part}")


def _probe_environment(name: str, cfg: dict, image: Path) -> None:
    probe = cfg.get("probe")
    if (
        not isinstance(probe, list)
        or not probe
        or not all(isinstance(p, str) and p for p in probe)
    ):
        raise ValueError(f"Missing probe for {name}")
    with tempfile.TemporaryDirectory(prefix="fw-doctor-") as tmp:
        session = Path(tmp) / "session"
        home = Path(tmp) / "home"
        session.mkdir()
        home.mkdir()
        cmd = [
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
            str(session),
            "--pwd",
            "/",
        ]
        if cfg["cache"]:
            cache = Path(tmp) / "cache"
            cache.mkdir()
            cmd.extend(["--bind", f"{cache}:/ccache", "--env", "CCACHE_DIR=/ccache"])
            # Exercise the image entrypoint in a disposable cache, never the live cache.
            probe = [
                "bash",
                "-ec",
                (
                    'test "$CCACHE_DIR" = /ccache && test -w /ccache && test -z "${CCACHE_DISABLE:-}" '
                    '&& ccache --show-stats >/dev/null || { echo "ccache unavailable" >&2; exit 1; }; exec "$@"'
                ),
                "fw-doctor",
                *probe,
            ]
        cmd.extend([str(image), *probe])
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "HOME": str(home),
        }
        result = subprocess.run(
            cmd,
            env=env,
            cwd=tmp,
            check=False,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip().splitlines()
            reason = detail[-1] if detail else f"exit {result.returncode}"
            raise ValueError(f"Probe failed for {name}: {reason}")


def _check_cache_dirs() -> None:
    uid = pwd.getpwnam("github-runner").pw_uid
    for project in PROJECTS.values():
        for name in project.environments:
            cfg, _ = environment(project, name)
            if not cfg["cache"]:
                continue
            parent = CACHE_ROOT / label(project.name)
            cache = parent / name
            _check_dir(parent, mode=0o750, group="github-runner")
            _check_dir(cache, mode=0o700, group="github-runner", uid=uid)
            if not os.access(cache, os.R_OK | os.W_OK | os.X_OK):
                raise ValueError(f"Unusable shared cache: {cache}")


def run_doctor() -> None:
    _check_dir(DEPLOY_ROOT, mode=0o755)
    _check_dir(DEPLOY_ROOT / "app", mode=0o755)
    _check_dir(IMAGES, mode=0o755)
    for path in (RUNTIME_ROOT, CACHE_ROOT, PROJECTS_ROOT):
        _check_dir(path, mode=0o750, group="github-runner")
    _check_cache_dirs()
    if POOL_CONFIG.exists() or POOL_CONFIG.is_symlink():
        pool = pool_config(POOL_CONFIG)
        print(f"pool {pool['prefix']} slots={pool['slots']} OK")
    else:
        raise ValueError(f"Missing pool configuration: {POOL_CONFIG}")
    subprocess.run(["apptainer", "--version"], check=True)
    for name, cfg in ENVIRONMENTS.items():
        image = IMAGES / cfg["image"]
        image_identity(image)
        _probe_environment(name, cfg, image)
        print(name, "OK")
    trust_pins = None
    if "development-trust" in RESOURCES:
        trust_pins = _verify_trust_file(Path(RESOURCES["development-trust"]["source"]))
        print("development-trust OK")
    for name, item in RESOURCES.items():
        if name == "development-trust":
            continue
        source = Path(item["source"])
        if name == "development-keys":
            if trust_pins is None:
                raise ValueError("Missing development-trust resource")
            _verify_keys_dir(source, trust_pins)
        else:
            if (
                source.is_symlink()
                or source.resolve(strict=True) != source
                or not os.access(source, os.R_OK)
            ):
                raise ValueError(f"Missing resource {name}")
        print(name, "OK")


def _inspect_environment(name: str) -> dict:
    cfg = dict(ENVIRONMENTS[name])
    image = IMAGES / cfg["image"]
    cfg["image_path"] = str(image)
    with contextlib.suppress(OSError, ValueError, KeyError):
        cfg["sha256"] = image_identity(image)["sha256"]
    return cfg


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
    history.add_argument("--root", type=Path, default=PROJECTS_ROOT)
    history.add_argument("--limit", type=int, default=20)
    argv = sys.argv[1:]
    pos = argv.index("--") if argv[:1] == ["exec"] and "--" in argv else len(argv)
    args = parser.parse_args(argv[:pos])
    try:
        if args.action == "env":
            print(
                json.dumps(_inspect_environment(args.name), indent=2)
                if args.op == "inspect"
                else "\n".join(ENVIRONMENTS)
            )
        elif args.action == "version":
            print(f"fw-builder {version()} ({revision()})")
        elif args.action == "doctor":
            run_doctor()
        elif args.action in ("guard", "cleanup"):
            guard(completed=args.action == "cleanup")
        elif args.action == "verify":
            print("Verified", verify(args.path.resolve())["commit"])
        elif args.action == "history":
            records = []
            retired = {label(name) for name in load("access").get("archive_only", [])}
            for project in PROJECTS.keys() | retired:
                records.extend(
                    (read_info(path.parent)["created_utc"], path.parent)
                    for path in (args.root / project / "archive").glob(
                        "*/*/*/build-info.json"
                    )
                )
            for date, path in sorted(records, reverse=True)[: args.limit]:
                print(date, path)
        else:
            job = Job()
            if args.action == "checkout":
                job.checkout()
            elif args.action == "exec":
                return execute(
                    job,
                    args.name,
                    argv[pos + 1 :],
                    secrets=args.with_secrets,
                    verify=args.verify,
                )
            elif args.action == "archive":
                data = metadata(job, args.name)
                publish(job.dist, data)
                output("dist", job.dist)
                print(f"Archived {data['name']} from {job.commit} on {job.slot}")
    except (
        OSError,
        KeyError,
        ValueError,
        RuntimeError,
        tarfile.TarError,
        subprocess.SubprocessError,
    ) as exc:
        print(f"fw-builder: {exc}", file=sys.stderr)
        return 1
    return 0
