#!/usr/bin/python3 -IB
"""Unified administrator CLI for installing, scaling, upgrading, and checking fw-builder."""

import argparse
import contextlib
import ctypes
import dataclasses
import fcntl
import functools
import getpass
import grp
import hashlib
import http.client
import json
import os
import platform
import pwd
import re
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

UNIT_NAMES = (
    "omnibci-fw-pool@.service",
    "omnibci-fw-archive.socket",
    "omnibci-fw-archive@.service",
    "omnibci-fw-retention.service",
    "omnibci-fw-retention.timer",
)
SOCKET_UNIT = "omnibci-fw-archive.socket"
TIMER_UNIT = "omnibci-fw-retention.timer"
KEY_PARTS = ("stm32", "e73", "dongle")
ACTION_DIRS = ("actions_checkout", "actions_upload-artifact")
PREFIX_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,20}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
COMMIT_RE = re.compile(r"[0-9a-f]{40}")
VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
TAG_RE = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")
BUSY_MARKERS = ("Runner.Worker", "_update.sh", "SelfUpdate", "apptainer")
MIN_FREE_DISK_BYTES = 10 << 30
MIN_MEM_PER_SLOT_BYTES = 4 << 30
SERVICE_USER = "github-runner"


@dataclasses.dataclass(frozen=True)
class Paths:
    deploy_root: Path = Path("/opt/omnibci-fw-builder")
    systemd_dir: Path = Path("/etc/systemd/system")

    @property
    def runtime_root(self) -> Path:
        return self.deploy_root / "runtime"

    @property
    def cache(self) -> Path:
        return self.deploy_root / "cache"

    @property
    def projects(self) -> Path:
        return self.deploy_root / "projects"

    @property
    def app(self) -> Path:
        return self.deploy_root / "app"

    @property
    def runner(self) -> Path:
        return self.deploy_root / "runner"

    @property
    def packages(self) -> Path:
        return self.runner / "packages"

    @property
    def instances(self) -> Path:
        return self.runner / "instances"

    @property
    def pool_toml(self) -> Path:
        return self.runner / "pool.toml"

    @property
    def lib(self) -> Path:
        return self.deploy_root / "lib"

    @property
    def actions(self) -> Path:
        return self.deploy_root / "actions"

    @property
    def images(self) -> Path:
        return self.deploy_root / "images"

    @property
    def metadata(self) -> Path:
        return self.images / ".metadata.json"

    @property
    def keys(self) -> Path:
        return self.deploy_root / "keys"

    @property
    def dev_keys(self) -> Path:
        return self.keys / "development"

    @property
    def previous(self) -> Path:
        return self.deploy_root / ".previous"

    @property
    def lock_file(self) -> Path:
        return self.deploy_root / ".deploy.lock"

    @property
    def admin_script(self) -> Path:
        return self.deploy_root / "admin"


def load_toml(path: Path) -> dict:
    with path.open("rb") as stream:
        return tomllib.load(stream)


def sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def ensure_no_symlink(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing symlink path: {path}")
    if path.exists() and path.resolve(strict=True) != path:
        raise ValueError(f"Refusing linked parent in path: {path}")


def default_prefix() -> str:
    host = socket.gethostname().split(".")[0].lower()
    host = re.sub(r"[^a-z0-9-]", "-", host).strip("-") or "node"
    prefix = f"{host[:17].rstrip('-')}-fw"
    if not PREFIX_RE.fullmatch(prefix):
        return "node-fw"
    return prefix


def validate_prefix(prefix: str) -> str:
    if not isinstance(prefix, str) or not PREFIX_RE.fullmatch(prefix):
        raise ValueError(f"Invalid runner prefix: {prefix!r}")
    return prefix


def validate_slots(slots: int) -> int:
    if type(slots) is not int or not 0 <= slots <= 99:
        raise ValueError(f"Invalid slot count {slots!r}; expected integer 0..99")
    return slots


def slot_name(prefix: str, index: int) -> str:
    return f"{prefix}-{index:02d}"


def tree_digest(root: Path) -> dict[str, tuple[int, str]]:
    result: dict[str, tuple[int, str]] = {}
    if not root.is_dir():
        return result
    for path in sorted(root.rglob("*")):
        if (
            path.name == "__pycache__"
            or "__pycache__" in path.parts
            or path.suffix == ".pyc"
        ):
            continue
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            result[rel] = (0o120000, os.readlink(path))
        elif path.is_file():
            result[rel] = (stat.S_IMODE(path.lstat().st_mode), sha256_file(path))
    return result


def read_pool_toml(path: Path) -> dict | None:
    if not path.exists() and not path.is_symlink():
        return None
    ensure_no_symlink(path)
    data = load_toml(path)
    return {
        "prefix": validate_prefix(data["prefix"]),
        "slots": validate_slots(data["slots"]),
    }


def write_pool_toml(path: Path, prefix: str, slots: int) -> None:
    validate_prefix(prefix)
    validate_slots(slots)
    path.parent.mkdir(parents=True, exist_ok=True)
    ensure_no_symlink(path.parent)
    if path.is_symlink():
        raise ValueError(f"Refusing symlink pool config: {path}")
    text = f'prefix = "{prefix}"\nslots = {slots}\n'
    fd, tmp_name = tempfile.mkstemp(prefix=".pool-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        os.chmod(tmp_name, 0o644)
        if os.name == "posix" and os.geteuid() == 0:
            os.chown(tmp_name, 0, 0)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def metadata_entry(path: Path, digest: str | None = None) -> dict:
    ensure_no_symlink(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Image is not a regular file: {path}")
    return {
        "sha256": digest if digest is not None else sha256_file(path),
        "dev": info.st_dev,
        "ino": info.st_ino,
        "size": info.st_size,
        "mtime_ns": info.st_mtime_ns,
        "ctime_ns": info.st_ctime_ns,
    }


def write_image_metadata(images_dir: Path, entries: dict[str, dict]) -> None:
    images_dir.mkdir(parents=True, exist_ok=True)
    ensure_no_symlink(images_dir)
    meta = images_dir / ".metadata.json"
    if meta.is_symlink():
        raise ValueError(f"Refusing symlink metadata file: {meta}")
    payload = (
        json.dumps({"version": 1, "images": entries}, indent=2, sort_keys=True) + "\n"
    )
    fd, tmp_name = tempfile.mkstemp(prefix=".meta-", dir=images_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(payload)
        os.chmod(tmp_name, 0o644)
        if os.name == "posix" and os.geteuid() == 0:
            os.chown(tmp_name, 0, 0)
        os.replace(tmp_name, meta)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def verify_key_fingerprint(key_path: Path, expected: str) -> None:
    ensure_no_symlink(key_path)
    if not key_path.is_file():
        raise ValueError(f"Missing key file: {key_path}")
    proc = subprocess.run(
        [
            "openssl",
            "pkey",
            "-passin",
            "pass:",
            "-in",
            str(key_path),
            "-pubout",
            "-outform",
            "DER",
        ],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise ValueError(f"Invalid key file: {key_path}")
    actual = hashlib.sha256(proc.stdout).hexdigest()
    if actual != expected:
        raise ValueError(f"Wrong development key fingerprint for {key_path.name}")


def verify_key_set(source: Path, pins: dict) -> None:
    if set(pins) != set(KEY_PARTS):
        raise ValueError("Invalid development trust keys")
    for part in KEY_PARTS:
        verify_key_fingerprint(source / f"{part}-signing.pem", pins[part])


def verify_bundle(bundle: Path) -> tuple[str, str, dict, dict, dict, dict]:
    version_path = bundle / "VERSION"
    rev_path = bundle / "REVISION"
    if not version_path.is_file() or not rev_path.is_file():
        raise ValueError("Bundle missing VERSION or REVISION")
    version = version_path.read_text(encoding="utf-8").strip()
    revision = rev_path.read_text(encoding="utf-8").strip()
    if not VERSION_RE.fullmatch(version):
        raise ValueError(f"Invalid bundle VERSION: {version!r}")
    if not COMMIT_RE.fullmatch(revision):
        raise ValueError(f"Invalid bundle REVISION: {revision!r}")
    envs = load_toml(bundle / "config/environments.toml")["environments"]
    dev_pins = load_toml(bundle / "config/development.toml")
    deps = load_toml(bundle / "config/dependencies.toml")
    access = load_toml(bundle / "config/access.toml")["repositories"]
    return version, revision, envs, dev_pins, deps, access


def stage_app_dir(bundle: Path, dest: Path) -> None:
    (dest / "fw_builder").mkdir(parents=True)
    (dest / "config").mkdir()
    (dest / "deploy/hooks").mkdir(parents=True)
    (dest / "deploy/systemd").mkdir(parents=True)
    shutil.copyfile(bundle / "fw-builder", dest / "fw-builder")
    os.chmod(dest / "fw-builder", 0o755)
    for name in ("VERSION", "REVISION"):
        shutil.copyfile(bundle / name, dest / name)
        os.chmod(dest / name, 0o644)
    for src in sorted((bundle / "fw_builder").glob("*.py")):
        shutil.copyfile(src, dest / "fw_builder" / src.name)
        os.chmod(dest / "fw_builder" / src.name, 0o644)
    for src in sorted((bundle / "config").glob("*.toml")):
        shutil.copyfile(src, dest / "config" / src.name)
        os.chmod(dest / "config" / src.name, 0o644)
    for name in ("apply.sh", "admin.py", "package_release.py"):
        target = dest / "deploy" / name
        shutil.copyfile(bundle / "deploy" / name, target)
        os.chmod(target, 0o755)
    for src in sorted((bundle / "deploy/hooks").iterdir()):
        target = dest / "deploy/hooks" / src.name
        shutil.copyfile(src, target)
        os.chmod(target, 0o755 if src.suffix == ".sh" else 0o644)
    for src in sorted((bundle / "deploy/systemd").iterdir()):
        target = dest / "deploy/systemd" / src.name
        shutil.copyfile(src, target)
        os.chmod(target, 0o644)


def swap_directory(staged: Path, target: Path) -> None:
    """Publish a complete directory, keeping the old tree at staged until cleanup."""
    ensure_no_symlink(target)
    if not target.exists():
        os.rename(staged, target)
        return
    if not target.is_dir():
        raise ValueError(f"Expected a directory: {target}")
    # Linux renameat2(AT_FDCWD, ..., AT_FDCWD, ..., RENAME_EXCHANGE).
    exchange = ctypes.CDLL(None, use_errno=True).renameat2
    exchange.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    if exchange(-100, os.fsencode(staged), -100, os.fsencode(target), 2):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), str(target))


def _copy_private_key(src: Path, dst: Path) -> None:
    with (
        src.open("rb") as inp,
        os.fdopen(
            os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
        ) as out,
    ):
        shutil.copyfileobj(inp, out)


def _backup_keys(dev_keys: Path, dest: Path) -> None:
    if not dev_keys.is_dir() or dev_keys.is_symlink():
        return
    existing = [dev_keys / f"{part}-signing.pem" for part in KEY_PARTS]
    if not all(key.is_file() and not key.is_symlink() for key in existing):
        return
    dest.mkdir(mode=0o700)
    for key in existing:
        _copy_private_key(key, dest / key.name)


def install_keys(
    paths: Paths,
    source: Path,
    pins: dict,
    gid: int,
) -> None:
    ensure_no_symlink(paths.keys)
    ensure_no_symlink(paths.dev_keys)
    paths.keys.mkdir(mode=0o700, exist_ok=True)
    os.chown(paths.keys, os.geteuid(), gid)
    paths.keys.chmod(0o750)
    with tempfile.TemporaryDirectory(dir=paths.keys, prefix=".stage-") as tmp:
        staged = Path(tmp) / "development"
        staged.mkdir(mode=0o700)
        for part in KEY_PARTS:
            key = staged / f"{part}-signing.pem"
            _copy_private_key(source / key.name, key)
            verify_key_fingerprint(key, pins[part])
            os.chown(key, -1, gid)
            key.chmod(0o440)
        os.chown(staged, -1, gid)
        staged.chmod(0o750)
        swap_directory(staged, paths.dev_keys)


def stage_lib_dir(deps_dir: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    lib_src = deps_dir / "lib"
    if not lib_src.is_dir():
        raise ValueError(f"Missing lib/ directory in {deps_dir}")
    for entry in sorted(lib_src.iterdir()):
        if entry.is_symlink() or not entry.is_file():
            continue
        name = entry.name
        if not (
            re.fullmatch(r"libicu[a-z0-9]+\.so\.[0-9]+\.[0-9]+", name)
            or re.fullmatch(r"icudt[0-9]+l\.dat", name)
        ):
            continue
        shutil.copyfile(entry, dest / name)
        os.chmod(dest / name, 0o644)
        match = re.fullmatch(r"(libicu[a-z0-9]+\.so\.[0-9]+)\.[0-9]+", name)
        if match:
            link = dest / match.group(1)
            link.unlink(missing_ok=True)
            link.symlink_to(name)


def _tar_commit_id(archive: Path) -> str:
    with tarfile.open(archive, mode="r:gz") as tar:
        return tar.pax_headers.get("comment", "")


def stage_actions_dir(deps_dir: Path, dest: Path, allowed: list[str]) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    src_root = deps_dir / "actions"
    if not src_root.is_dir():
        raise ValueError(f"Missing actions/ directory in {deps_dir}")
    for name in allowed:
        src_dir = src_root / name
        if not src_dir.is_dir():
            continue
        for entry in sorted(src_dir.glob("*.tar.gz")):
            if entry.is_symlink() or not entry.is_file():
                continue
            expected = entry.name.removesuffix(".tar.gz")
            if not COMMIT_RE.fullmatch(expected):
                raise ValueError(f"Invalid action archive name: {entry}")
            target = dest / name / entry.name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(entry, target)
            os.chmod(target, 0o644)


def validate_deps(root: Path, allowed: list[str]) -> None:
    lib = root / "lib"
    ensure_no_symlink(lib)
    for name in ("libicuuc", "libicui18n"):
        candidates = list(lib.glob(f"{name}.so.*.*"))
        if not any(
            p.is_file()
            and not p.is_symlink()
            and p.stat().st_size
            and p.with_suffix("").is_symlink()
            and p.with_suffix("").readlink() == Path(p.name)
            for p in candidates
        ):
            raise ValueError(f"Missing ICU library: {name}")
    if not any(
        p.is_file() and not p.is_symlink() and p.stat().st_size
        for pattern in ("icudt*l.dat", "libicudata.so.*.*")
        for p in lib.glob(pattern)
    ):
        raise ValueError("Missing ICU data")
    for name in allowed:
        folder = root / "actions" / name
        ensure_no_symlink(folder)
        archives = list(folder.glob("*.tar.gz"))
        if not archives and name == "actions_upload-artifact":
            raise ValueError(f"Missing Action archives: {name}")
        for path in archives:
            ensure_no_symlink(path)
            commit = path.name.removesuffix(".tar.gz")
            if not COMMIT_RE.fullmatch(commit) or _tar_commit_id(path) != commit:
                raise ValueError(f"Invalid Action archive: {path}")


def copy_image_file(src: Path, dst: Path) -> str:
    ensure_no_symlink(src)
    if not src.is_file():
        raise ValueError(f"Missing image source: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    ensure_no_symlink(dst.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=".img-", dir=dst.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copyfile(src, tmp_path)
        os.chmod(tmp_path, 0o444)
        if os.name == "posix" and os.geteuid() == 0:
            os.chown(tmp_path, 0, 0)
        digest = sha256_file(tmp_path)
        os.replace(tmp_path, dst)
        return digest
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def https_download(url: str, dest: Path, max_bytes: int = 512 << 20) -> None:
    current = url
    for _ in range(5):
        parsed = urlsplit(current)
        if parsed.scheme != "https" or parsed.hostname not in (
            "github.com",
            "objects.githubusercontent.com",
            "release-assets.githubusercontent.com",
        ):
            raise ValueError(f"Refusing download URL: {current}")
        conn = http.client.HTTPSConnection(parsed.hostname, timeout=60)
        try:
            target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
            conn.request("GET", target, headers={"User-Agent": "omnibci-fw-builder"})
            resp = conn.getresponse()
            if resp.status in (301, 302, 303, 307, 308):
                current = resp.getheader("Location", "")
                continue
            if resp.status != 200:
                raise RuntimeError(f"Download failed (HTTP {resp.status}): {current}")
            total = 0
            with dest.open("wb") as out:
                while True:
                    chunk = resp.read(1 << 20)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(f"Downloaded file exceeded limit: {url}")
                    out.write(chunk)
            return
        finally:
            conn.close()
    raise RuntimeError(f"Too many redirects downloading {url}")


def runner_asset(deps: dict, arch: str | None = None) -> dict:
    machine = arch or platform.machine()
    packages = deps["runner"]["packages"]
    if machine not in packages:
        raise ValueError(f"Unsupported architecture for runner package: {machine}")
    return packages[machine]


def ensure_runner_package(
    paths: Paths,
    deps: dict,
    supplied: Path | None = None,
    *,
    allow_download: bool = True,
) -> Path:
    asset = runner_asset(deps)
    cached = paths.packages / asset["filename"]
    expected = asset["sha256"]
    if supplied is not None:
        ensure_no_symlink(supplied)
        if not supplied.is_file():
            raise ValueError(f"Missing runner package: {supplied}")
        if sha256_file(supplied) != expected:
            raise ValueError(f"Runner package checksum mismatch: {supplied}")
        paths.packages.mkdir(parents=True, exist_ok=True)
        ensure_no_symlink(paths.packages)
        if (
            cached.exists()
            and not cached.is_symlink()
            and sha256_file(cached) == expected
        ):
            return cached
        fd, tmp_name = tempfile.mkstemp(prefix=".runner-", dir=paths.packages)
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            shutil.copyfile(supplied, tmp_path)
            os.chmod(tmp_path, 0o644)
            if os.name == "posix" and os.geteuid() == 0:
                os.chown(tmp_path, 0, 0)
            os.replace(tmp_path, cached)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        return cached
    if cached.is_file() and not cached.is_symlink() and sha256_file(cached) == expected:
        return cached
    if not allow_download:
        raise ValueError(f"Runner package missing: {cached}")
    paths.packages.mkdir(parents=True, exist_ok=True)
    ensure_no_symlink(paths.packages)
    fd, tmp_name = tempfile.mkstemp(prefix=".runner-", dir=paths.packages)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        https_download(asset["url"], tmp_path)
        if sha256_file(tmp_path) != expected:
            raise ValueError("Downloaded runner package checksum mismatch")
        os.chmod(tmp_path, 0o644)
        if os.name == "posix" and os.geteuid() == 0:
            os.chown(tmp_path, 0, 0)
        os.replace(tmp_path, cached)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return cached


def _lock_ctx(lock_path: Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    ensure_no_symlink(lock_path.parent)
    if lock_path.is_symlink():
        raise ValueError(f"Refusing symlink lock file: {lock_path}")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        os.close(fd)
        raise RuntimeError(
            "Another fw-builder deployment operation is in progress"
        ) from exc
    return fd


def release_lock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def deployment_locked(func):
    @functools.wraps(func)
    def locked(paths, *args, **kwargs):
        fd = _lock_ctx(paths.lock_file)
        try:
            return func(paths, *args, **kwargs)
        finally:
            release_lock(fd)

    return locked


def node_access(paths: Paths, bundled: dict) -> dict:
    override = paths.deploy_root / "access.toml"
    ensure_no_symlink(override)
    if not override.exists():
        return bundled
    info = override.stat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != 0
        or info.st_gid != 0
        or info.st_mode & 0o022
    ):
        raise ValueError("Expected a root-owned, read-only node access policy")
    return load_toml(override)["repositories"]


def cache_pairs(projects: dict, envs: dict) -> set[tuple[str, str]]:
    if not projects:
        raise ValueError("Missing repository allowlist")
    pairs = set()
    for project, policy in projects.items():
        for name in (project, *policy["environments"]):
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}", name):
                raise ValueError(f"Invalid project or environment: {name!r}")
        for env in policy["environments"]:
            cfg = envs.get(env, {})
            size = cfg.get("cache_max_size", "1G")
            if (
                type(cfg.get("cache")) is not bool
                or not isinstance(size, str)
                or not re.fullmatch(r"[1-9][0-9]*[KMG]", size)
            ):
                raise ValueError(f"Invalid cache policy for {env}")
            if cfg["cache"]:
                pairs.add((project, env))
    return pairs


def manage_cache(paths: Paths, action: str, project: str | None = None) -> list[dict]:
    """Only clean idle environment directories. Keep active lock inodes stable."""
    if action not in ("status", "clean", "prune"):
        raise ValueError("Unknown cache operation")
    access = node_access(
        paths, load_toml(paths.app / "config/access.toml")["repositories"]
    )
    enabled = cache_pairs(
        access, load_toml(paths.app / "config/environments.toml")["environments"]
    )
    ensure_no_symlink(paths.cache)
    report = []
    for parent in sorted(paths.cache.iterdir()):
        if project is not None and project != parent.name:
            continue
        ensure_no_symlink(parent)
        for leaf in sorted(parent.iterdir()):
            ensure_no_symlink(leaf)
            current = (parent.name, leaf.name) in enabled
            entry = {
                "project": parent.name,
                "environment": leaf.name,
                "configured": current,
            }
            report.append(entry)
            fd = os.open(leaf, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    entry["state"] = "busy"
                    continue
                if action == "status" or (action == "prune" and current):
                    entry["state"] = "idle"
                    if action == "status":
                        entry["bytes"] = sum(
                            p.lstat().st_size
                            for p in leaf.rglob("*")
                            if not p.is_symlink() and p.is_file()
                        )
                    continue
                for child in leaf.iterdir():
                    if not child.is_symlink() and child.is_dir():
                        shutil.rmtree(child)
                    else:
                        child.unlink()
                if not current:
                    leaf.rmdir()
                entry["state"] = "cleaned"
            finally:
                os.close(fd)
    return report


def busy_process(cmdline: str) -> bool:
    # All instance executables now live below omnibci-fw-builder. Match the
    # builder script as a path component, not as part of the installation root.
    return any(marker in cmdline for marker in BUSY_MARKERS) or any(
        Path(arg).name == "fw-builder" for arg in cmdline.split()
    )


class SystemOps:
    """Wrapper over host account, systemd, cgroup, and runner operations."""

    def __init__(
        self,
        paths: Paths,
        *,
        skip_systemd: bool = False,
        skip_account: bool = False,
        skip_doctor: bool = False,
    ):
        self.paths = paths
        self.skip_systemd = skip_systemd
        self.skip_account = skip_account
        self.skip_doctor = skip_doctor

    def ensure_account(self, projects: dict, envs: dict) -> None:
        if self.skip_account:
            return
        shell = shutil.which("nologin") or "/usr/sbin/nologin"
        try:
            pw = pwd.getpwnam(SERVICE_USER)
        except KeyError:
            try:
                grp.getgrnam(SERVICE_USER)
                raise ValueError(
                    "Existing github-runner group without user; check ownership"
                )
            except KeyError:
                pass
            if any(
                d.exists() or d.is_symlink()
                for d in (
                    self.paths.runtime_root,
                    self.paths.cache,
                    self.paths.projects,
                )
            ):
                raise ValueError(
                    "Existing runtime root without github-runner user; check ownership"
                ) from None
            subprocess.run(
                [
                    "useradd",
                    "--system",
                    "--user-group",
                    "--home-dir",
                    "/nonexistent",
                    "--no-create-home",
                    "--shell",
                    shell,
                    SERVICE_USER,
                ],
                check=True,
            )
            subprocess.run(["passwd", "-l", SERVICE_USER], check=True)
            pw = pwd.getpwnam(SERVICE_USER)
        if Path(pw.pw_shell).name != "nologin" or pw.pw_uid == 0 or pw.pw_gid == 0:
            raise ValueError("Unexpected github-runner account configuration")
        for d in (self.paths.runtime_root, self.paths.cache, self.paths.projects):
            self._ensure_parent(d, pw.pw_gid)
        for project in projects:
            proj_dir = self.paths.projects / project
            self._ensure_private_runner_dir(proj_dir, pw.pw_uid, pw.pw_gid)
            archive_dir = proj_dir / "archive"
            ensure_no_symlink(archive_dir)
            archive_dir.mkdir(exist_ok=True)
            os.chown(archive_dir, pw.pw_uid, pw.pw_gid)
            os.chmod(archive_dir, 0o700)

        for project, env in cache_pairs(projects, envs):
            parent = self.paths.cache / project
            self._ensure_parent(parent, pw.pw_gid)
            self._ensure_private_runner_dir(parent / env, pw.pw_uid, pw.pw_gid)

    @staticmethod
    def _ensure_parent(path: Path, gid: int) -> None:
        ensure_no_symlink(path)
        path.mkdir(exist_ok=True)
        os.chown(path, 0, gid)
        os.chmod(path, 0o750)

    def _ensure_private_runner_dir(self, path: Path, uid: int, gid: int) -> None:
        ensure_no_symlink(path)
        if not path.exists():
            path.mkdir(parents=True)
            os.chown(path, uid, gid)
            os.chmod(path, 0o700)
        else:
            st = path.lstat()
            if (
                not stat.S_ISDIR(st.st_mode)
                or st.st_uid != uid
                or st.st_gid != gid
                or stat.S_IMODE(st.st_mode) != 0o700
            ):
                raise ValueError(f"Unexpected ownership or mode on {path}")

    def ensure_slot_dirs(self, slot: str) -> None:
        if self.skip_account:
            for d in (
                self.paths.instances / slot / "_work",
                self.paths.instances / slot / "_diag",
                self.paths.runtime_root / slot / "work",
                self.paths.runtime_root / slot / "diag",
                self.paths.runtime_root / slot / "home",
                self.paths.runtime_root / slot / "jobs",
                self.paths.runtime_root / slot / "runner",
            ):
                d.mkdir(parents=True, exist_ok=True)
            return
        pw = pwd.getpwnam(SERVICE_USER)
        self.paths.instances.mkdir(parents=True, exist_ok=True)
        ensure_no_symlink(self.paths.instances)
        os.chown(self.paths.instances, 0, 0)
        os.chmod(self.paths.instances, 0o755)
        inst = self.paths.instances / slot
        self._ensure_private_runner_dir(inst, pw.pw_uid, pw.pw_gid)
        for sub in ("_work", "_diag"):
            d = inst / sub
            ensure_no_symlink(d)
            d.mkdir(exist_ok=True)
            os.chown(d, pw.pw_uid, pw.pw_gid)
            os.chmod(d, 0o700)
        run_dir = self.paths.runtime_root / slot
        self._ensure_private_runner_dir(run_dir, pw.pw_uid, pw.pw_gid)
        for sub in ("work", "diag", "home", "jobs", "runner"):
            d = run_dir / sub
            ensure_no_symlink(d)
            d.mkdir(exist_ok=True)
            os.chown(d, pw.pw_uid, pw.pw_gid)
            os.chmod(d, 0o700)

    def check_resources_for_slots(self, slots: int) -> None:
        if slots == 0:
            return
        statvfs = os.statvfs(
            self.paths.runtime_root
            if self.paths.runtime_root.exists()
            else self.paths.deploy_root
        )
        free_bytes = statvfs.f_bavail * statvfs.f_frsize
        if free_bytes < MIN_FREE_DISK_BYTES:
            raise ValueError(
                f"Insufficient disk space: {free_bytes // (1 << 30)} GiB free, need at least {MIN_FREE_DISK_BYTES // (1 << 30)} GiB"
            )
        cpus = os.cpu_count() or 1
        if slots > cpus:
            print(
                f"Warning: {slots} runner slots exceed host CPU count ({cpus})",
                file=sys.stderr,
            )
        meminfo = Path("/proc/meminfo")
        if meminfo.is_file():
            for line in meminfo.read_text(encoding="utf-8").splitlines():
                if line.startswith("MemTotal:"):
                    total_bytes = int(line.split()[1]) * 1024
                    if total_bytes < slots * MIN_MEM_PER_SLOT_BYTES:
                        print(
                            f"Warning: host RAM ({total_bytes // (1 << 30)} GiB) is tight for {slots} slots",
                            file=sys.stderr,
                        )
                    break

    def unit_state(self, unit: str) -> str:
        if self.skip_systemd:
            return "inactive"
        res = subprocess.run(
            ["systemctl", "show", unit, "-p", "ActiveState", "--value"],
            check=False,
            capture_output=True,
            text=True,
        )
        return (res.stdout.strip() or "unknown") if res.returncode == 0 else "unknown"

    def unit_enabled(self, unit: str) -> bool:
        if self.skip_systemd:
            return False
        res = subprocess.run(
            ["systemctl", "is-enabled", unit],
            check=False,
            capture_output=True,
            text=True,
        )
        return res.stdout.strip() == "enabled"

    def list_active_units(self, pattern: str) -> list[str]:
        if self.skip_systemd:
            return []
        res = subprocess.run(
            [
                "systemctl",
                "list-units",
                "--no-legend",
                "--plain",
                "--state=active,activating,deactivating",
                pattern,
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        return [line.split()[0] for line in res.stdout.splitlines() if line.strip()]

    def enabled_units(self, pattern: str) -> list[str]:
        if self.skip_systemd:
            return []
        # list-unit-files reports the template, not individual enabled instances.
        wants = self.paths.systemd_dir / "multi-user.target.wants"
        return [p.name for p in wants.glob(pattern) if p.is_symlink()]

    def enable_unit(self, unit: str) -> None:
        if not self.skip_systemd:
            subprocess.run(["systemctl", "enable", unit], check=True)

    def daemon_reload(self) -> None:
        if not self.skip_systemd:
            subprocess.run(["systemctl", "daemon-reload"], check=True)

    def verify_units(self, unit_files: list[Path]) -> None:
        if not self.skip_systemd:
            subprocess.run(
                ["systemd-analyze", "verify", *[str(p) for p in unit_files]], check=True
            )

    def start_unit(self, unit: str, *, enable: bool = False) -> None:
        if self.skip_systemd:
            return
        cmd = (
            ["systemctl", "enable", "--now", unit]
            if enable
            else ["systemctl", "start", unit]
        )
        subprocess.run(cmd, check=True)
        deadline = time.monotonic() + 30
        while True:
            state = self.unit_state(unit)
            if state == "active" and (
                not unit.startswith("omnibci-fw-pool@")
                or len(self._listeners(self.cgroup_procs(unit))) == 1
            ):
                return
            if state not in ("active", "activating") or time.monotonic() >= deadline:
                raise RuntimeError(f"Unit failed to start: {unit} ({state})")
            time.sleep(0.25)

    def disable_unit(self, unit: str) -> None:
        if not self.skip_systemd:
            subprocess.run(["systemctl", "disable", unit], check=True)

    def stop_unit_nowait(self, unit: str) -> None:
        if not self.skip_systemd:
            subprocess.run(["systemctl", "stop", "--no-block", unit], check=True)

    def stop_unit_sync(self, unit: str) -> None:
        if not self.skip_systemd:
            subprocess.run(["systemctl", "stop", unit], check=True)

    def cgroup_procs(self, unit: str) -> list[tuple[int, str]]:
        if self.skip_systemd:
            return []
        res = subprocess.run(
            ["systemctl", "show", unit, "-p", "ControlGroup", "--value"],
            check=False,
            capture_output=True,
            text=True,
        )
        cg = res.stdout.strip()
        if res.returncode or not cg.startswith("/") or cg == "/":
            raise RuntimeError(f"Cannot determine cgroup for {unit}")
        procs_file = Path("/sys/fs/cgroup") / cg.lstrip("/") / "cgroup.procs"
        if not procs_file.is_file():
            raise RuntimeError(
                f"Cannot read cgroup process list for {unit}: {procs_file}"
            )
        items: list[tuple[int, str]] = []
        for raw in procs_file.read_text(encoding="utf-8").splitlines():
            if not raw.strip():
                continue
            pid = int(raw.strip())
            try:
                cmdline = (
                    Path(f"/proc/{pid}/cmdline")
                    .read_bytes()
                    .replace(b"\x00", b" ")
                    .decode("utf-8", "replace")
                    .strip()
                )
            except FileNotFoundError:
                continue  # Process exited between the cgroup and /proc reads.
            if not cmdline:
                raise RuntimeError(f"Cannot identify process {pid} for {unit}")
            items.append((pid, cmdline))
        return items

    def slot_activity(self, slot: str) -> str:
        unit = f"omnibci-fw-pool@{slot}.service"
        state = self.unit_state(unit)
        if state in ("inactive", "failed", "unknown"):
            return "stopped" if state != "unknown" else "unknown"
        try:
            procs = self.cgroup_procs(unit)
        except (OSError, RuntimeError):
            return "unknown"
        for _, cmdline in procs:
            if "_update.sh" in cmdline or "SelfUpdate" in cmdline:
                return "updating"
            if busy_process(cmdline):
                return "busy"
        jobs_dir = self.paths.runtime_root / slot / "jobs"
        if jobs_dir.is_dir() and any(jobs_dir.iterdir()):
            return "busy"
        return (
            "idle"
            if state == "active" and len(self._listeners(procs)) == 1
            else "unknown"
        )

    @staticmethod
    def _listeners(procs: list[tuple[int, str]]) -> list[int]:
        return [
            pid
            for pid, cmd in procs
            if Path(cmd.partition(" ")[0]).name == "Runner.Listener"
        ]

    def _wait_pid_exit(self, pid: int, timeout: float) -> None:
        remaining = max(0.0, timeout)
        if hasattr(os, "pidfd_open"):
            try:
                fd = os.pidfd_open(pid, 0)
            except OSError:
                return
            try:
                poller = select.poll()
                poller.register(fd, select.POLLIN)
                poller.poll(int(remaining * 1000))
                return
            finally:
                os.close(fd)
        deadline = time.monotonic() + remaining
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except OSError:
                return
            time.sleep(0.1)

    def drain_and_stop_slot(self, slot: str, *, disable: bool, timeout: float) -> None:
        unit = f"omnibci-fw-pool@{slot}.service"
        if self.skip_systemd:
            return
        state = self.unit_state(unit)
        if state in ("inactive", "failed"):
            if disable and self.unit_enabled(unit):
                self.disable_unit(unit)
            return
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(
                    f"Timed out waiting for {slot} to become idle; leaving it running"
                )
            if self.unit_state(unit) != "active":
                raise RuntimeError(
                    f"Cannot confirm active state for {slot}; refusing to stop"
                )
            procs = self.cgroup_procs(unit)
            busy = [(pid, cmd) for pid, cmd in procs if busy_process(cmd)]
            jobs_dir = self.paths.runtime_root / slot / "jobs"
            has_jobs = jobs_dir.is_dir() and any(jobs_dir.iterdir())
            if busy:
                self._wait_pid_exit(busy[0][0], min(remaining, 30.0))
                continue
            if has_jobs:
                time.sleep(min(remaining, 0.2))
                continue
            listeners = self._listeners(procs)
            if len(listeners) != 1:
                raise RuntimeError(
                    f"Cannot identify one listener for {slot}; refusing to stop"
                )
            pid = listeners[0]
            # Signal only the identified process, even if it exits and its PID is reused.
            fd = os.pidfd_open(pid)
            try:
                signal.pidfd_send_signal(fd, signal.SIGSTOP)
                try:
                    # SIGSTOP is asynchronous. Confirm the listener is stopped before
                    # checking for a worker that may have started since the first scan.
                    while True:
                        status = Path(f"/proc/{pid}/status").read_text()
                        if re.search(r"^State:\s+T\b", status, re.MULTILINE):
                            break
                        if time.monotonic() >= deadline:
                            raise RuntimeError(
                                f"Cannot confirm listener pause for {slot}"
                            )
                        time.sleep(0.02)
                    check_procs = self.cgroup_procs(unit)
                    if (
                        self._listeners(check_procs) != listeners
                        or self.unit_state(unit) != "active"
                    ):
                        raise RuntimeError(
                            f"Listener changed for {slot}; refusing to stop"
                        )
                    if any(busy_process(cmd) for _, cmd in check_procs):
                        continue
                    if jobs_dir.is_dir() and any(jobs_dir.iterdir()):
                        continue
                    self.stop_unit_nowait(unit)
                finally:
                    with contextlib.suppress(ProcessLookupError):
                        signal.pidfd_send_signal(fd, signal.SIGCONT)
            finally:
                os.close(fd)
            stop_deadline = time.monotonic() + 60.0
            while time.monotonic() < stop_deadline:
                if self.unit_state(unit) in ("inactive", "failed"):
                    if disable:
                        self.disable_unit(unit)
                    return
                time.sleep(0.2)
            raise RuntimeError(f"Runner {slot} did not stop cleanly within 60s")

    def wait_for_aux_services_idle(self, timeout: float) -> None:
        if self.skip_systemd:
            return
        deadline = time.monotonic() + timeout
        while True:
            active_archives = self.list_active_units("omnibci-fw-archive@*.service")
            retention = self.unit_state("omnibci-fw-retention.service")
            if not active_archives and retention in ("inactive", "failed"):
                return
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    "Timed out waiting for archive/retention jobs to finish"
                )
            time.sleep(0.2)

    def unpack_runner(self, slot: str, package: Path) -> None:
        inst = self.paths.instances / slot
        if _is_registered(self.paths, slot):
            return
        if any(
            (inst / f).exists()
            for f in (".runner", ".credentials", ".credentials_rsaparams")
        ):
            raise ValueError(
                f"Incomplete registration for {slot}; inspect its identity before retrying"
            )
        self.ensure_slot_dirs(slot)
        if self.skip_account:
            return
        run_dir = self.paths.runtime_root / slot
        cmd = [
            "runuser",
            "-u",
            SERVICE_USER,
            "--",
            "env",
            "-i",
            "PATH=/usr/local/bin:/usr/bin:/bin",
            "LANG=C.UTF-8",
            f"HOME={run_dir / 'home'}",
            f"LD_LIBRARY_PATH={self.paths.lib}",
            f"ICU_DATA={self.paths.lib}",
            "bash",
            "-ec",
            # config.sh can fail after extraction (e.g. expired token). Reuse
            # the unpacked installation only if its entry points still work.
            (
                'cd "$1"\n'
                "if [[ ! -e bin ]]; then\n"
                '  tar xzf "$2"\n'
                "  chmod 700 .\n"
                "  install -m 700 bin/runsvc.sh runsvc.sh\n"
                "fi\n"
                "test -x runsvc.sh\n"
                "test -x config.sh\n"
                "./config.sh --version"
            ),
            "bash",
            str(inst),
            str(package),
        ]
        subprocess.run(cmd, check=True)

    def register_runner(self, slot: str, deps: dict, token: str) -> None:
        if not token.strip():
            raise ValueError(f"Empty registration token for {slot}")
        runner_cfg = deps["runner"]
        labels = ",".join(runner_cfg["labels"])
        url = runner_cfg["organization_url"]
        group = runner_cfg["group"]
        inst = self.paths.instances / slot
        run_dir = self.paths.runtime_root / slot
        # Register using the exact same private mount view as omnibci-fw-pool@.service.
        cmd = [
            "systemd-run",
            # Bash must expand the token read from stdin, not the service manager.
            "--expand-environment=no",
            "--pipe",
            "--wait",
            "--quiet",
            "-p",
            f"User={SERVICE_USER}",
            "-p",
            f"Group={SERVICE_USER}",
            "-p",
            f"WorkingDirectory={run_dir / 'runner'}",
            "-p",
            "ProtectSystem=strict",
            "-p",
            "ProtectHome=tmpfs",
            "-p",
            "PrivateTmp=yes",
            "-p",
            "NoNewPrivileges=yes",
            "-p",
            f"TemporaryFileSystem={self.paths.runtime_root}:ro /run:ro {self.paths.instances}:ro",
            "-p",
            f"BindPaths={run_dir}",
            "-p",
            f"BindPaths={inst}:{run_dir / 'runner'}",
            "-p",
            f"BindPaths={run_dir / 'work'}:{run_dir / 'runner/_work'}",
            "-p",
            f"BindPaths={run_dir / 'diag'}:{run_dir / 'runner/_diag'}",
            "-p",
            f"InaccessiblePaths={self.paths.projects} {self.paths.cache} {self.paths.keys}",
            "/usr/bin/env",
            "-i",
            f"PATH={self.paths.app}:/usr/local/bin:/usr/bin:/bin",
            "LANG=C.UTF-8",
            f"HOME={run_dir / 'home'}",
            f"LD_LIBRARY_PATH={self.paths.lib}",
            f"ICU_DATA={self.paths.lib}",
            "bash",
            "-ec",
            (
                "IFS= read -rs token && export ACTIONS_RUNNER_INPUT_TOKEN=\"${token%$'\\r'}\" && unset token && "
                'exec ./config.sh --unattended --url "$1" --name "$2" --runnergroup "$3" '
                '--no-default-labels --labels "$4" --work _work'
            ),
            "bash",
            url,
            slot,
            group,
            labels,
        ]
        subprocess.run(cmd, input=(token.strip() + "\n").encode("utf-8"), check=True)

    def run_doctor(self) -> None:
        if self.skip_doctor:
            return
        # Load native libraries only under the unprivileged service account.
        rules = load_toml(self.paths.app / "config/dependencies.toml")
        validate_deps(self.paths.deploy_root, rules["actions"]["allowed"])
        libraries = sorted(
            p for p in self.paths.lib.glob("libicu*.so.*") if p.is_symlink()
        )
        if not libraries:
            raise ValueError("Missing ICU soname links")
        subprocess.run(
            [
                "runuser",
                "-u",
                SERVICE_USER,
                "--",
                "env",
                "-i",
                "PATH=/usr/bin:/bin",
                f"LD_LIBRARY_PATH={self.paths.lib}",
                f"ICU_DATA={self.paths.lib}",
                "python3",
                "-IBc",
                "import ctypes,sys; [ctypes.CDLL(p) for p in sys.argv[1:]]",
                *libraries,
            ],
            cwd="/",
            check=True,
        )
        subprocess.run(
            [
                "runuser",
                "-u",
                SERVICE_USER,
                "--",
                str(self.paths.app / "fw-builder"),
                "doctor",
            ],
            cwd="/",
            check=True,
        )

    def local_runner_version(self, slot: str) -> str:
        path = self.paths.instances / slot / "bin/Runner.Listener.deps.json"
        if not path.exists():
            return "not-installed"
        try:
            if path.resolve() != path or not path.is_file():
                return "unknown"
            with path.open("rb") as stream:
                libraries = json.loads(stream.read(8 << 20))["libraries"]
            for key in libraries:
                name, _, version = key.partition("/")
                if name == "Runner.Listener" and VERSION_RE.fullmatch(version):
                    return version
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return "unknown"


def _read_tokens(needed: list[str], *, from_stdin: bool = False) -> dict[str, str]:
    tokens: dict[str, str] = {}
    if not needed:
        return tokens
    if from_stdin or not sys.stdin.isatty():
        for slot in needed:
            line = sys.stdin.readline()
            if not line.strip():
                raise ValueError(
                    "Missing short-lived registration token for unregistered runner(s): "
                    + ", ".join(needed)
                )
            tokens[slot] = line.strip()
        return tokens
    for slot in needed:
        token = getpass.getpass(f"GitHub organization registration token for {slot}: ")
        if not token.strip():
            raise ValueError(
                "Missing short-lived registration token for unregistered runner(s): "
                + ", ".join(needed)
            )
        tokens[slot] = token.strip()
    return tokens


def _configured_slots(paths: Paths, prefix: str) -> list[str]:
    if not paths.instances.is_dir():
        return []
    pat = re.compile(rf"{re.escape(prefix)}-(?:0[1-9]|[1-9][0-9])")
    return sorted(
        p.name
        for p in paths.instances.iterdir()
        if p.is_dir() and pat.fullmatch(p.name)
    )


def managed_slots(paths: Paths, ops: SystemOps, prefix: str) -> set[str]:
    pattern = f"omnibci-fw-pool@{prefix}-*.service"
    units = ops.list_active_units(pattern) + ops.enabled_units(pattern)
    slots = set(_configured_slots(paths, prefix))
    for unit in units:
        slot = unit.removeprefix("omnibci-fw-pool@").removesuffix(".service")
        if re.fullmatch(rf"{re.escape(prefix)}-(?:0[1-9]|[1-9][0-9])", slot):
            slots.add(slot)
    return slots


def _is_registered(paths: Paths, slot: str) -> bool:
    inst = paths.instances / slot
    return all(
        (inst / name).is_file() and not (inst / name).is_symlink()
        for name in (
            ".runner",
            ".credentials",
            ".credentials_rsaparams",
            ".path",
            "runsvc.sh",
        )
    )


ADMIN_WRAPPER = """#!/bin/bash
set -euo pipefail
[[ $EUID == 0 ]] || { echo "Run as root" >&2; exit 1; }
ROOT="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)"
exec /usr/bin/python3 -IB "$ROOT/app/deploy/admin.py" --deploy-root "$ROOT" "$@"
"""


def _check_admin_target(paths: Paths) -> None:
    target = paths.admin_script
    ensure_no_symlink(target)
    if target.exists() and not target.is_file():
        raise ValueError(f"Expected a regular admin script: {target}")


def _ensure_admin_wrapper(paths: Paths) -> bool:
    _check_admin_target(paths)
    target = paths.admin_script
    if target.exists():
        info = target.lstat()
        if (
            stat.S_IMODE(info.st_mode) == 0o755
            and (os.geteuid() != 0 or (info.st_uid, info.st_gid) == (0, 0))
            and target.read_bytes() == ADMIN_WRAPPER.encode()
        ):
            return False
    fd, tmp_name = tempfile.mkstemp(prefix=".admin-", dir=paths.deploy_root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(ADMIN_WRAPPER)
        os.chmod(tmp_name, 0o755)
        if os.name == "posix" and os.geteuid() == 0:
            os.chown(tmp_name, 0, 0)
        os.replace(tmp_name, target)
        return True
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _check_missing_inputs(
    paths: Paths,
    bundle: Path,
    *,
    images_dir: Path | None,
    keys_dir: Path | None,
    deps_dir: Path | None,
    runner_package: Path | None,
    target_slots: int,
    prefix: str,
) -> tuple[list[str], dict, dict, dict, dict]:
    missing: list[str] = []
    version, revision, envs, dev_pins, deps, access = verify_bundle(bundle)
    del version, revision
    access = node_access(paths, access)
    cache_pairs(
        access, envs
    )  # Reject invalid policy paths before any service is stopped.
    for cfg in envs.values():
        sif_name = cfg["image"]
        src = (images_dir / sif_name) if images_dir else None
        dst = paths.images / sif_name
        if src is not None:
            if not src.is_file() or src.is_symlink():
                missing.append(f"image {sif_name} in {images_dir}")
        elif not dst.is_file() or dst.is_symlink():
            missing.append(f"image {sif_name} (pass --images)")
    for part in KEY_PARTS:
        key_name = f"{part}-signing.pem"
        src = (keys_dir / key_name) if keys_dir else None
        dst = paths.dev_keys / key_name
        if src is not None:
            if not src.is_file() or src.is_symlink():
                missing.append(f"key {key_name} in {keys_dir}")
        elif not dst.is_file() or dst.is_symlink():
            missing.append(f"key {key_name} (pass --keys)")
    if deps_dir is not None:
        if not (deps_dir / "lib").is_dir():
            missing.append(f"lib/ in {deps_dir}")
        if not (deps_dir / "actions").is_dir():
            missing.append(f"actions/ in {deps_dir}")
    else:
        if not paths.lib.is_dir():
            missing.append("lib/ (pass --deps)")
        if not paths.actions.is_dir():
            missing.append("actions/ (pass --deps)")
    unregistered = [
        slot_name(prefix, i)
        for i in range(1, target_slots + 1)
        if not _is_registered(paths, slot_name(prefix, i))
    ]
    if (
        unregistered
        and runner_package is not None
        and (not runner_package.is_file() or runner_package.is_symlink())
    ):
        missing.append(f"runner package {runner_package}")
    return missing, envs, dev_pins, deps, access


def _units_match(bundle: Path, systemd_dir: Path) -> bool:
    for name in UNIT_NAMES:
        installed = systemd_dir / name
        if not installed.is_file() or sha256_file(installed) != sha256_file(
            bundle / "deploy/systemd" / name
        ):
            return False
    return True


def _keys_unchanged(
    paths: Paths, keys_dir: Path | None, *, skip_account: bool = False
) -> bool:
    ensure_no_symlink(paths.keys)
    ensure_no_symlink(paths.dev_keys)
    if not paths.dev_keys.is_dir():
        return False
    uid = os.geteuid() if skip_account else 0
    gid = os.getgid() if skip_account else grp.getgrnam(SERVICE_USER).gr_gid

    def matches(path: Path, mode: int) -> bool:
        info = path.lstat()
        return (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (
            uid,
            gid,
            mode,
        )

    expected_names = {f"{part}-signing.pem" for part in KEY_PARTS}
    if {entry.name for entry in paths.dev_keys.iterdir()} != expected_names:
        if keys_dir is None:
            raise ValueError(
                "Unexpected entries in development keys directory; inspect it or pass --keys"
            )
        return False
    if not matches(paths.keys, 0o750) or not matches(paths.dev_keys, 0o750):
        return False
    for part in KEY_PARTS:
        name = f"{part}-signing.pem"
        dst = paths.dev_keys / name
        if dst.is_symlink() or not dst.is_file():
            return False
        if not matches(dst, 0o440):
            return False
        if keys_dir is not None and sha256_file(keys_dir / name) != sha256_file(dst):
            return False
    return True


def _images_unchanged(paths: Paths, envs: dict, images_dir: Path | None) -> bool:
    if not paths.metadata.is_file():
        return False
    try:
        meta = json.loads(paths.metadata.read_bytes())["images"]
    except (OSError, KeyError, ValueError):
        return False
    for cfg in envs.values():
        sif = cfg["image"]
        dst = paths.images / sif
        if not dst.is_file() or sif not in meta:
            return False
        actual_meta = metadata_entry(dst, digest=meta[sif].get("sha256", ""))
        if actual_meta != meta[sif]:
            return False
        if (
            images_dir is not None
            and sha256_file(images_dir / sif) != meta[sif]["sha256"]
        ):
            return False
    return True


@dataclasses.dataclass
class ServicePause:
    """Track only live services; stopping a later slot can fail before any files change."""

    ops: SystemOps
    runners: list[str] = dataclasses.field(default_factory=list)
    timer: bool = False
    socket: bool = False

    def stop(self, timeout: float) -> None:
        active = self.ops.list_active_units("omnibci-fw-pool@*.service")
        for unit in sorted(active, reverse=True):
            slot = unit.removeprefix("omnibci-fw-pool@").removesuffix(".service")
            self.runners.append(unit)
            self.ops.drain_and_stop_slot(slot, disable=False, timeout=timeout)
        self.timer = self.ops.unit_state("omnibci-fw-retention.timer") in (
            "active",
            "activating",
        )
        if self.timer:
            self.ops.stop_unit_sync("omnibci-fw-retention.timer")
        self.ops.wait_for_aux_services_idle(timeout)
        self.socket = self.ops.unit_state("omnibci-fw-archive.socket") in (
            "active",
            "activating",
        )
        if self.socket:
            self.ops.stop_unit_sync("omnibci-fw-archive.socket")

    def resume(self) -> None:
        units = ["omnibci-fw-archive.socket"] if self.socket else []
        units.extend(reversed(self.runners))
        if self.timer:
            units.append("omnibci-fw-retention.timer")
        failures = []
        for unit in units:
            try:
                state = self.ops.unit_state(unit)
                if state in ("inactive", "failed"):
                    self.ops.start_unit(unit)
                elif state not in ("active", "activating"):
                    failures.append(f"{unit}: state {state}")
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                failures.append(f"{unit}: {exc}")
        if failures:
            raise RuntimeError("Could not resume services: " + ", ".join(failures))


def _snapshot_previous(paths: Paths, stage_prev: Path) -> None:
    stage_prev.mkdir(mode=0o700, parents=True)
    for name in ("app", "lib", "actions"):
        path = paths.deploy_root / name
        if path.is_dir():
            shutil.copytree(path, stage_prev / name, symlinks=True)
    sys_dir = stage_prev / "systemd"
    sys_dir.mkdir()
    for name in UNIT_NAMES:
        unit = paths.systemd_dir / name
        if unit.is_file():
            shutil.copyfile(unit, sys_dir / name)
            os.chmod(sys_dir / name, 0o644)
    if paths.pool_toml.is_file():
        shutil.copyfile(paths.pool_toml, stage_prev / "pool.toml")
        os.chmod(stage_prev / "pool.toml", 0o644)


def _restore_previous(paths: Paths, sysops: SystemOps, saved_dir: Path) -> None:
    if not (saved_dir / "app").is_dir():
        raise ValueError("Missing application in recovery snapshot")
    with tempfile.TemporaryDirectory(dir=paths.deploy_root, prefix=".restore-") as tmp:
        for name in ("lib", "actions", "app"):
            if (saved_dir / name).is_dir():
                staged = Path(tmp) / name
                shutil.copytree(saved_dir / name, staged, symlinks=True)
                swap_directory(staged, paths.deploy_root / name)
    _ensure_admin_wrapper(paths)
    # A cache prune under the newer release may have removed directories
    # required by the restored policy. Recreate them before doctor and startup.
    envs = load_toml(paths.app / "config/environments.toml")["environments"]
    access = load_toml(paths.app / "config/access.toml")["repositories"]
    sysops.ensure_account(node_access(paths, access), envs)
    if (saved_dir / "systemd").is_dir():
        for src in (saved_dir / "systemd").iterdir():
            if src.is_file():
                shutil.copyfile(src, paths.systemd_dir / src.name)
                os.chmod(paths.systemd_dir / src.name, 0o644)
    saved_keys = saved_dir / "keys"
    if saved_keys.is_dir():
        saved_pins = load_toml(saved_dir / "app/config/development.toml")
        gid = os.getgid() if sysops.skip_account else pwd.getpwnam(SERVICE_USER).pw_gid
        install_keys(paths, saved_keys, saved_pins, gid)
    saved_images = saved_dir / "images"
    if saved_images.is_dir():
        # Copies have different inode and timestamps. Recompute identity only
        # after the final rename, and leave rollback inputs intact for retries.
        entries = {}
        for cfg in envs.values():
            name = cfg["image"]
            src = saved_images / name
            dst = paths.images / name
            digest = copy_image_file(src, dst) if src.is_file() else None
            entries[name] = metadata_entry(dst, digest)
        write_image_metadata(paths.images, entries)
    sysops.daemon_reload()


def reconcile_slots(
    paths: Paths,
    sysops: SystemOps,
    deps: dict,
    prefix: str,
    target_slots: int,
    *,
    runner_package: Path | None = None,
    wait_timeout: float = 1800.0,
    token_stdin: bool = False,
    token_provider=None,
) -> None:
    validate_prefix(prefix)
    validate_slots(target_slots)
    sysops.check_resources_for_slots(target_slots)

    existing_pool = read_pool_toml(paths.pool_toml)
    configured = managed_slots(paths, sysops, prefix)
    target_list = [slot_name(prefix, i) for i in range(1, target_slots + 1)]
    excess = sorted(configured.difference(target_list), reverse=True)

    pre_states: dict[str, tuple[bool, str]] = {}
    for s in sorted({*configured, *target_list, *excess}):
        unit = f"omnibci-fw-pool@{s}.service"
        pre_states[s] = (sysops.unit_enabled(unit), sysops.unit_state(unit))

    # Validate runner package and registration tokens before mutating any live instance.
    need_reg = [s for s in target_list if not _is_registered(paths, s)]
    pkg_path: Path | None = None
    tokens: dict[str, str] = {}
    if need_reg:
        pkg_path = ensure_runner_package(paths, deps, runner_package)
        if token_provider is not None:
            tokens = token_provider(need_reg)
        else:
            tokens = _read_tokens(need_reg, from_stdin=token_stdin)

    started_new: list[str] = []
    stopped_old: list[str] = []
    try:
        # Scale down excess instances from highest index to lowest.
        for s in excess:
            unit = f"omnibci-fw-pool@{s}.service"
            was_enabled, was_active = pre_states[s]
            if was_enabled or was_active not in ("inactive", "failed"):
                stopped_old.append(s)
                sysops.drain_and_stop_slot(s, disable=True, timeout=wait_timeout)

        # Ensure and start target instances 01..target_slots.
        for s in target_list:
            sysops.ensure_slot_dirs(s)
            if not _is_registered(paths, s):
                assert pkg_path is not None
                sysops.unpack_runner(s, pkg_path)
                sysops.register_runner(s, deps, tokens[s])
                if not _is_registered(paths, s):
                    raise RuntimeError(f"Incomplete registration for {s}")
            unit = f"omnibci-fw-pool@{s}.service"
            if not sysops.unit_enabled(unit) or sysops.unit_state(unit) not in (
                "active",
                "activating",
            ):
                started_new.append(s)
                sysops.start_unit(unit, enable=True)

        write_pool_toml(paths.pool_toml, prefix, target_slots)
    except BaseException:
        # Restore prior service state without destroying registered identities.
        for s in reversed(started_new + stopped_old):
            unit = f"omnibci-fw-pool@{s}.service"
            enabled, state = pre_states[s]
            if state in ("inactive", "failed") and sysops.unit_state(unit) not in (
                "inactive",
                "failed",
            ):
                sysops.drain_and_stop_slot(s, disable=not enabled, timeout=wait_timeout)
            if sysops.unit_enabled(unit) != enabled:
                (sysops.enable_unit if enabled else sysops.disable_unit)(unit)
            if state in ("active", "activating") and sysops.unit_state(unit) in (
                "inactive",
                "failed",
            ):
                sysops.start_unit(unit)
        if existing_pool is not None:
            write_pool_toml(
                paths.pool_toml, existing_pool["prefix"], existing_pool["slots"]
            )
        raise


def ensure_aux_services(ops: SystemOps) -> bool:
    if ops.skip_systemd:
        return False
    changed = False
    for unit in (SOCKET_UNIT, TIMER_UNIT):
        if not ops.unit_enabled(unit) or ops.unit_state(unit) != "active":
            ops.start_unit(unit, enable=True)
            changed = True
    return changed


@deployment_locked
def apply_bundle(
    paths: Paths,
    sysops: SystemOps,
    bundle: Path,
    *,
    images_dir: Path | None = None,
    keys_dir: Path | None = None,
    deps_dir: Path | None = None,
    runner_package: Path | None = None,
    slots: int | None = None,
    prefix: str | None = None,
    wait_timeout: float = 1800.0,
    token_stdin: bool = False,
    token_provider=None,
) -> dict:
    existing_pool = read_pool_toml(paths.pool_toml)
    if existing_pool is not None:
        if prefix is not None and prefix != existing_pool["prefix"]:
            raise ValueError(
                f"Cannot change registered pool prefix from {existing_pool['prefix']} to {prefix}"
            )
        eff_prefix = existing_pool["prefix"]
        eff_slots = existing_pool["slots"] if slots is None else validate_slots(slots)
    else:
        eff_prefix = validate_prefix(prefix if prefix is not None else default_prefix())
        eff_slots = 0 if slots is None else validate_slots(slots)

    missing, envs, dev_pins, deps, access = _check_missing_inputs(
        paths,
        bundle,
        images_dir=images_dir,
        keys_dir=keys_dir,
        deps_dir=deps_dir,
        runner_package=runner_package,
        target_slots=eff_slots,
        prefix=eff_prefix,
    )
    if missing:
        raise ValueError(
            "Missing required deployment inputs:\n  - " + "\n  - ".join(missing)
        )

    # Verify the actual input even on unattended upgrades. With no external
    # source, only reinstall the existing set if it matches the release pins.
    key_source = keys_dir if keys_dir is not None else paths.dev_keys
    verify_key_set(key_source, dev_pins)
    keys_changed = not _keys_unchanged(
        paths, keys_dir, skip_account=sysops.skip_account
    )

    with tempfile.TemporaryDirectory(prefix=".stage-", dir=paths.deploy_root) as tmp:
        stage = Path(tmp)
        stage_app_dir(bundle, stage / "app")
        allowed = deps["actions"]["allowed"]
        if deps_dir is not None:
            stage_lib_dir(deps_dir, stage / "lib")
            stage_actions_dir(deps_dir, stage / "actions", allowed)
        validate_deps(stage if deps_dir is not None else paths.deploy_root, allowed)
        deps_changed = deps_dir is not None and any(
            tree_digest(stage / name) != tree_digest(paths.deploy_root / name)
            for name in ("lib", "actions")
        )
        images_changed = not _images_unchanged(paths, envs, images_dir)
        replace_files = (
            existing_pool is None
            or keys_changed
            or deps_changed
            or images_changed
            or tree_digest(stage / "app") != tree_digest(paths.app)
            or not _units_match(bundle, paths.systemd_dir)
        )
        target = {slot_name(eff_prefix, i) for i in range(1, eff_slots + 1)}
        need_reg = sorted(s for s in target if not _is_registered(paths, s))
        tokens = {}
        if need_reg:
            runner_package = ensure_runner_package(paths, deps, runner_package)
            tokens = (
                token_provider(need_reg)
                if token_provider
                else _read_tokens(need_reg, from_stdin=token_stdin)
            )

        def activate():
            reconcile_slots(
                paths,
                sysops,
                deps,
                eff_prefix,
                eff_slots,
                runner_package=runner_package,
                wait_timeout=wait_timeout,
                token_stdin=token_stdin,
                token_provider=(lambda needed: tokens) if need_reg else None,
            )

        result = {"status": "applied", "prefix": eff_prefix, "slots": eff_slots}
        if not replace_files:
            sysops.ensure_account(access, envs)
            sysops.run_doctor()
            repaired = _ensure_admin_wrapper(paths)
            repaired = ensure_aux_services(sysops) or repaired
            known = managed_slots(paths, sysops, eff_prefix)
            if (
                not need_reg
                and existing_pool["slots"] == eff_slots
                and all(
                    sysops.unit_enabled(f"omnibci-fw-pool@{s}.service") == (s in target)
                    and sysops.unit_state(f"omnibci-fw-pool@{s}.service")
                    in (
                        ("active", "activating")
                        if s in target
                        else ("inactive", "failed")
                    )
                    for s in known | target
                )
            ):
                if not repaired:
                    result["status"] = "unchanged"
            else:
                activate()
            return result

        with deployment_transaction(
            paths, sysops, eff_prefix, wait_timeout, backup_keys=keys_changed
        ) as previous:
            sysops.ensure_account(access, envs)
            if keys_changed:
                gid = (
                    os.getgid()
                    if sysops.skip_account
                    else pwd.getpwnam(SERVICE_USER).pw_gid
                )
                install_keys(paths, key_source, dev_pins, gid)
            if deps_changed:
                for name in ("lib", "actions"):
                    swap_directory(stage / name, paths.deploy_root / name)
            if images_changed:
                install_images(paths, envs, images_dir, previous / "images")
            swap_directory(stage / "app", paths.app)
            _ensure_admin_wrapper(paths)
            paths.systemd_dir.mkdir(parents=True, exist_ok=True)
            for name in UNIT_NAMES:
                dst = paths.systemd_dir / name
                shutil.copyfile(paths.app / "deploy/systemd" / name, dst)
                dst.chmod(0o644)
            sysops.daemon_reload()
            sysops.verify_units([paths.systemd_dir / name for name in UNIT_NAMES])
            if existing_pool is None:
                write_pool_toml(paths.pool_toml, eff_prefix, eff_slots)
            sysops.run_doctor()
            # Start workers only after the auxiliary services are ready.
            ensure_aux_services(sysops)
            activate()
        return result


def install_images(
    paths: Paths, envs: dict, images_dir: Path | None, saved_images: Path
) -> None:
    saved_images.mkdir()
    paths.images.mkdir(parents=True, exist_ok=True)
    os.chmod(paths.images, 0o755)
    if os.name == "posix" and os.geteuid() == 0:
        os.chown(paths.images, 0, 0)
    entries: dict[str, dict] = {}
    old_meta = {}
    if paths.metadata.is_file():
        try:
            old_meta = json.loads(paths.metadata.read_bytes()).get("images", {})
        except (OSError, ValueError):
            old_meta = {}
    for cfg in envs.values():
        sif = cfg["image"]
        dst = paths.images / sif
        if images_dir is not None:
            src = images_dir / sif
            src_hash = sha256_file(src)
            old_entry = old_meta.get(sif, {})
            if (
                dst.is_file()
                and old_entry.get("sha256") == src_hash
                and metadata_entry(dst, digest=src_hash) == old_entry
            ):
                entries[sif] = old_entry
            else:
                if dst.is_file():
                    # Do not expose a partial backup on ENOSPC.
                    copy_image_file(dst, saved_images / sif)
                digest = copy_image_file(src, dst)
                entries[sif] = metadata_entry(dst, digest=digest)
        else:
            entries[sif] = metadata_entry(dst)
    write_image_metadata(paths.images, entries)


@contextlib.contextmanager
def deployment_transaction(
    paths: Paths,
    ops: SystemOps,
    prefix: str,
    timeout: float,
    *,
    backup_keys: bool = False,
):
    """Recover the pre-change deployment and service state on activation failure."""
    _check_admin_target(paths)
    pause = ServicePause(ops)
    units = {SOCKET_UNIT, TIMER_UNIT}
    units.update(
        f"omnibci-fw-pool@{s}.service" for s in managed_slots(paths, ops, prefix)
    )
    enabled = {unit for unit in units if ops.unit_enabled(unit)}
    work = Path(tempfile.mkdtemp(prefix=".recovery-", dir=paths.deploy_root))
    snapshot = work / "saved"
    keep = False
    try:
        # Keep incomplete copies outside the recovery snapshot. A copy failure
        # must leave both the live keys and the running services untouched.
        staged_keys = work / "keys"
        if backup_keys and paths.app.is_dir():
            _backup_keys(paths.dev_keys, staged_keys)
        try:
            pause.stop(timeout)
            _snapshot_previous(paths, snapshot)
            if staged_keys.is_dir():
                staged_keys.rename(snapshot / "keys")
        except BaseException:
            pause.resume()
            raise
        try:
            yield snapshot
            if (snapshot / "app").is_dir():
                swap_directory(snapshot, paths.previous)
        except BaseException:
            # A partial start may already have accepted a job. Drain before changing files.
            keep = True
            ServicePause(ops).stop(timeout)
            if (snapshot / "app").is_dir():
                _restore_previous(paths, ops, snapshot)
                if (snapshot / "pool.toml").is_file():
                    old = read_pool_toml(snapshot / "pool.toml")
                    write_pool_toml(paths.pool_toml, old["prefix"], old["slots"])
                ops.run_doctor()
            units.update(
                f"omnibci-fw-pool@{s}.service"
                for s in managed_slots(paths, ops, prefix)
            )
            for unit in units:
                if ops.unit_enabled(unit) != (unit in enabled):
                    (ops.enable_unit if unit in enabled else ops.disable_unit)(unit)
            pause.resume()
            keep = False
            raise
    finally:
        if keep:
            print(f"Recovery incomplete; retained snapshot in {work}", file=sys.stderr)
        else:
            shutil.rmtree(work, ignore_errors=True)


@deployment_locked
def rollback(paths: Paths, sysops: SystemOps, *, wait_timeout: float = 1800.0) -> dict:
    if not (paths.previous / "app").is_dir():
        raise ValueError("No previous version available to roll back")
    pool = read_pool_toml(paths.pool_toml)
    if pool is None:
        raise ValueError("Pool not initialized")
    saved_keys = paths.previous / "keys"
    ensure_no_symlink(saved_keys)
    restore_keys = saved_keys.is_dir()
    pins = load_toml(paths.previous / "app/config/development.toml")
    verify_key_set(saved_keys if restore_keys else paths.dev_keys, pins)
    with deployment_transaction(
        paths, sysops, pool["prefix"], wait_timeout, backup_keys=restore_keys
    ) as current:
        saved_images = paths.previous / "images"
        if saved_images.is_dir():
            (current / "images").mkdir()
            for saved in saved_images.glob("*.sif"):
                live = paths.images / saved.name
                if live.is_file():
                    copy_image_file(live, current / "images" / saved.name)
        _restore_previous(paths, sysops, paths.previous)
        sysops.run_doctor()
        ensure_aux_services(sysops)
        for i in range(1, pool["slots"] + 1):
            sysops.start_unit(
                f"omnibci-fw-pool@{slot_name(pool['prefix'], i)}.service", enable=True
            )
    return {"status": "rolled_back", "pool": pool}


def status_report(paths: Paths, sysops: SystemOps) -> dict:
    pool = read_pool_toml(paths.pool_toml)
    if pool is None:
        return {"installed": False}
    prefix, target = pool["prefix"], pool["slots"]
    configured = managed_slots(paths, sysops, prefix)
    target_set = {slot_name(prefix, i) for i in range(1, target + 1)}
    slots_info = []
    enabled_count = 0
    running_count = 0
    for slot in sorted(set(configured) | target_set):
        unit = f"omnibci-fw-pool@{slot}.service"
        enabled = sysops.unit_enabled(unit)
        state = sysops.unit_state(unit)
        activity = sysops.slot_activity(slot)
        if enabled:
            enabled_count += 1
        if state == "active":
            running_count += 1
        slots_info.append(
            {
                "slot": slot,
                "configured": _is_registered(paths, slot),
                "enabled": enabled,
                "state": state,
                "activity": activity,
                "version": sysops.local_runner_version(slot),
                "remote": "unknown",
            }
        )
    return {
        "installed": True,
        "prefix": prefix,
        "target_slots": target,
        "configured_slots": sum(s["configured"] for s in slots_info),
        "enabled_slots": enabled_count,
        "running_slots": running_count,
        "archive_socket": sysops.unit_state("omnibci-fw-archive.socket"),
        "retention_timer": sysops.unit_state("omnibci-fw-retention.timer"),
        "slots": slots_info,
    }


def _download_and_extract_release(repo: str, tag: str | None, dest: Path) -> Path:
    if tag is None:
        conn = http.client.HTTPSConnection("api.github.com", timeout=30)
        try:
            conn.request(
                "GET",
                f"/repos/{repo}/releases/latest",
                headers={
                    "User-Agent": "omnibci-fw-builder",
                    "Accept": "application/vnd.github+json",
                },
            )
            resp = conn.getresponse()
            if resp.status != 200:
                raise RuntimeError(
                    f"Failed to query latest release (HTTP {resp.status})"
                )
            tag = json.loads(resp.read())["tag_name"]
        finally:
            conn.close()
    if not isinstance(tag, str) or not TAG_RE.fullmatch(tag):
        raise ValueError(f"Invalid release tag: {tag!r}")
    archive_name = f"omnibci-fw-builder-{tag}.tar.gz"
    base_url = f"https://github.com/{repo}/releases/download/{tag}"
    archive_path = dest / archive_name
    sums_path = dest / "SHA256SUMS"
    https_download(f"{base_url}/{archive_name}", archive_path, max_bytes=32 << 20)
    https_download(f"{base_url}/SHA256SUMS", sums_path, max_bytes=65536)
    expected = None
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == archive_name:
            expected = parts[0]
            break
    if not expected or sha256_file(archive_path) != expected:
        raise ValueError("Release tarball checksum mismatch")
    with tarfile.open(archive_path, mode="r:gz") as tar:
        tar.extractall(dest, filter="data")
    extracted = dest / f"omnibci-fw-builder-{tag}"
    if not extracted.is_dir():
        raise ValueError("Unexpected release archive structure")
    version, *_ = verify_bundle(extracted)
    if tag != f"v{version}":
        raise ValueError("Release version does not match requested tag")
    return extracted


def _parse_int_slots(value: str) -> int:
    if not re.fullmatch(r"[0-9]+", value):
        raise argparse.ArgumentTypeError("Expected integer 0..99")
    parsed = int(value)
    if not 0 <= parsed <= 99:
        raise argparse.ArgumentTypeError("Expected integer 0..99")
    return parsed


def main(argv: list[str] | None = None) -> int:
    os.umask(0o022)
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    # The installed launcher supplies its own root before the subcommand.
    parser.add_argument(
        "--deploy-root", type=Path, default=Paths.deploy_root, help=argparse.SUPPRESS
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--deploy-root", type=Path, default=argparse.SUPPRESS)
        p.add_argument("--systemd-dir", type=Path, default=Path("/etc/systemd/system"))
        p.add_argument("--skip-systemd", action="store_true", help=argparse.SUPPRESS)
        p.add_argument("--skip-account", action="store_true", help=argparse.SUPPRESS)
        p.add_argument("--skip-doctor", action="store_true", help=argparse.SUPPRESS)

    p_apply = sub.add_parser("apply")
    add_common(p_apply)
    p_apply.add_argument(
        "--bundle", type=Path, default=Path(__file__).resolve().parents[1]
    )
    p_apply.add_argument("--images", type=Path)
    p_apply.add_argument("--keys", type=Path)
    p_apply.add_argument("--deps", type=Path)
    p_apply.add_argument("--runner-package", type=Path)
    p_apply.add_argument("--slots", type=_parse_int_slots)
    p_apply.add_argument("--prefix")
    p_apply.add_argument("--wait-timeout", type=float, default=1800.0)
    p_apply.add_argument("--token-stdin", action="store_true")

    p_scale = sub.add_parser("scale")
    add_common(p_scale)
    p_scale.add_argument("slots", type=_parse_int_slots)
    p_scale.add_argument("--runner-package", type=Path)
    p_scale.add_argument("--wait-timeout", type=float, default=1800.0)
    p_scale.add_argument("--token-stdin", action="store_true")

    p_cache = sub.add_parser("cache")
    add_common(p_cache)
    p_cache.add_argument("action", choices=("status", "clean", "prune"))
    p_cache.add_argument("--project")

    p_status = sub.add_parser("status")
    add_common(p_status)
    p_status.add_argument("--json", action="store_true")

    p_check = sub.add_parser("check")
    add_common(p_check)

    p_upgrade = sub.add_parser("upgrade")
    add_common(p_upgrade)
    p_upgrade.add_argument("--version")
    p_upgrade.add_argument("--wait-timeout", type=float, default=1800.0)

    p_rollback = sub.add_parser("rollback")
    add_common(p_rollback)
    p_rollback.add_argument("--wait-timeout", type=float, default=1800.0)

    args = parser.parse_args(argv)
    paths = Paths(
        deploy_root=args.deploy_root.resolve(),
        systemd_dir=args.systemd_dir.resolve(),
    )
    sysops = SystemOps(
        paths,
        skip_systemd=args.skip_systemd,
        skip_account=args.skip_account,
        skip_doctor=args.skip_doctor,
    )
    try:
        if (
            os.name == "posix"
            and os.geteuid() != 0
            and not (args.skip_systemd and args.skip_account)
        ):
            raise PermissionError("Run as root")
        if args.command == "apply":
            result = apply_bundle(
                paths,
                sysops,
                args.bundle.resolve(),
                images_dir=args.images.resolve() if args.images else None,
                keys_dir=args.keys.resolve() if args.keys else None,
                deps_dir=args.deps.resolve() if args.deps else None,
                runner_package=args.runner_package.resolve()
                if args.runner_package
                else None,
                slots=args.slots,
                prefix=args.prefix,
                wait_timeout=args.wait_timeout,
                token_stdin=args.token_stdin,
            )
            print(json.dumps(result, indent=2))
        elif args.command == "scale":
            lock_fd = _lock_ctx(paths.lock_file)
            try:
                pool = read_pool_toml(paths.pool_toml)
                if pool is None:
                    raise ValueError("Pool not initialized; run deploy/apply.sh first")
                deps = load_toml(paths.app / "config/dependencies.toml")
                reconcile_slots(
                    paths,
                    sysops,
                    deps,
                    pool["prefix"],
                    args.slots,
                    runner_package=args.runner_package.resolve()
                    if args.runner_package
                    else None,
                    wait_timeout=args.wait_timeout,
                    token_stdin=args.token_stdin,
                )
            finally:
                release_lock(lock_fd)
            print(json.dumps({"prefix": pool["prefix"], "slots": args.slots}, indent=2))
        elif args.command == "cache":
            lock_fd = _lock_ctx(paths.lock_file)
            try:
                print(
                    json.dumps(manage_cache(paths, args.action, args.project), indent=2)
                )
            finally:
                release_lock(lock_fd)
        elif args.command == "status":
            report = status_report(paths, sysops)
            if args.json:
                print(json.dumps(report, indent=2))
            elif not report["installed"]:
                print("fw-builder is not installed")
            else:
                print(
                    f"prefix={report['prefix']} target={report['target_slots']} "
                    f"configured={report['configured_slots']} enabled={report['enabled_slots']} "
                    f"running={report['running_slots']} archive={report['archive_socket']} "
                    f"retention={report['retention_timer']}"
                )
                for s in report["slots"]:
                    print(
                        f"  {s['slot']} configured={s['configured']} enabled={s['enabled']} "
                        f"state={s['state']} activity={s['activity']} version={s['version']} remote={s['remote']}"
                    )
        elif args.command == "check":
            sysops.run_doctor()
            env = dict(os.environ, FW_BUILDER_ARCHIVES=str(paths.projects))
            if not sysops.skip_account:
                subprocess.run(
                    [
                        "runuser",
                        "-u",
                        SERVICE_USER,
                        "--",
                        "env",
                        f"FW_BUILDER_ARCHIVES={paths.projects}",
                        "python3",
                        "-EBs",
                        "-m",
                        "fw_builder.retention",
                    ],
                    cwd=str(paths.app),
                    env=env,
                    check=True,
                )
            print("check OK")
        elif args.command == "upgrade":
            deps = load_toml(paths.app / "config/dependencies.toml")
            repo = deps["release"]["repository"]
            with tempfile.TemporaryDirectory(prefix="fw-upgrade-") as tmp:
                extracted = _download_and_extract_release(repo, args.version, Path(tmp))
                result = apply_bundle(
                    paths, sysops, extracted, wait_timeout=args.wait_timeout
                )
                print(json.dumps(result, indent=2))
        elif args.command == "rollback":
            print(
                json.dumps(
                    rollback(paths, sysops, wait_timeout=args.wait_timeout), indent=2
                )
            )
    except (
        OSError,
        ValueError,
        KeyError,
        RuntimeError,
        tarfile.TarError,
        subprocess.SubprocessError,
    ) as exc:
        print(f"admin: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
