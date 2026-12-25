#!/usr/bin/python3 -IB
"""Build a deterministic pure-text release bundle and SHA256SUMS."""

import argparse
import hashlib
import io
import re
import sys
import tarfile
import tomllib
from pathlib import Path

REQUIRED_STATIC = (
    "fw-builder",
    "pyproject.toml",
    "README.md",
    "LICENSE",
    "deploy/apply.sh",
    "deploy/admin.py",
    "deploy/package_release.py",
    "deploy/README.md",
    "deploy/hooks/network.sh",
    "deploy/hooks/90-omnibci-fw-network.sh",
    "deploy/hooks/guard.sh",
    "deploy/hooks/cleanup.sh",
    "deploy/hooks/runner.path",
    "deploy/systemd/omnibci-fw-network.service",
    "deploy/systemd/omnibci-fw-pool@.service",
    "deploy/systemd/omnibci-fw-archive.socket",
    "deploy/systemd/omnibci-fw-archive@.service",
    "deploy/systemd/omnibci-fw-retention.service",
    "deploy/systemd/omnibci-fw-retention.timer",
)

EXECUTABLE_FILES = {
    "fw-builder",
    "deploy/apply.sh",
    "deploy/admin.py",
    "deploy/package_release.py",
    "deploy/hooks/network.sh",
    "deploy/hooks/90-omnibci-fw-network.sh",
    "deploy/hooks/guard.sh",
    "deploy/hooks/cleanup.sh",
}

FORBIDDEN_SUFFIXES = (
    ".sif",
    ".pem",
    ".key",
    ".bin",
    ".elf",
    ".hex",
    ".tar.gz",
    ".tar.xz",
    ".pyc",
    ".so",
)
FORBIDDEN_NAMES = {".runner", ".credentials", ".credentials_rsaparams", ".env"}


def collect_files(source_root: Path) -> list[tuple[str, Path]]:
    found: dict[str, Path] = {}
    for rel in REQUIRED_STATIC:
        path = source_root / rel
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"Missing required release file: {rel}")
        found[rel] = path
    for folder, pattern in (
        ("fw_builder", "*.py"),
        ("config", "*.toml"),
        ("tests", "*.py"),
    ):
        base = source_root / folder
        if not base.is_dir():
            raise ValueError(f"Missing directory: {folder}")
        for path in sorted(base.glob(pattern)):
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"Unexpected entry in {folder}: {path}")
            found[f"{folder}/{path.name}"] = path
    for rel, path in found.items():
        name = Path(rel).name
        if (
            rel.startswith("images/")
            or name in FORBIDDEN_NAMES
            or any(rel.endswith(s) for s in FORBIDDEN_SUFFIXES)
        ):
            raise ValueError(f"Forbidden file in release bundle: {rel}")
        raw = path.read_bytes()
        if b"\x00" in raw:
            raise ValueError(f"Binary content detected in release bundle: {rel}")
    return sorted(found.items())


def build_release(
    source_root: Path, output_dir: Path, tag: str, commit: str
) -> tuple[Path, Path]:
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise ValueError(f"Invalid release tag: {tag}")
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError(f"Invalid full commit SHA: {commit}")
    version = tag[1:]
    with (source_root / "pyproject.toml").open("rb") as stream:
        declared = str(tomllib.load(stream)["project"]["version"]).strip()
    if declared != version:
        raise ValueError(f"Tag {tag} does not match pyproject.toml version {declared}")

    files = collect_files(source_root)
    stem = f"omnibci-fw-builder-{tag}"
    output_dir.mkdir(parents=True, exist_ok=True)
    archive_path = output_dir / f"{stem}.tar.gz"
    sums_path = output_dir / "SHA256SUMS"

    import gzip

    with (
        archive_path.open("wb") as raw_out,
        gzip.GzipFile(filename="", mode="wb", fileobj=raw_out, mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tar,
    ):
        seen_dirs: set[str] = set()

        def add_dir(arc_dir: str) -> None:
            if arc_dir in seen_dirs:
                return
            parent = str(Path(arc_dir).parent).replace("\\", "/")
            if parent != "." and parent != arc_dir:
                add_dir(parent)
            info = tarfile.TarInfo(arc_dir)
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            info.mtime = 0
            tar.addfile(info)
            seen_dirs.add(arc_dir)

        def add_bytes(rel: str, data: bytes, mode: int) -> None:
            arc_name = f"{stem}/{rel}"
            parent = str(Path(arc_name).parent).replace("\\", "/")
            add_dir(parent)
            info = tarfile.TarInfo(arc_name)
            info.type = tarfile.REGTYPE
            info.mode = mode
            info.size = len(data)
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            info.mtime = 0
            tar.addfile(info, io.BytesIO(data))

        add_dir(stem)
        for rel, path in files:
            data = path.read_bytes().replace(b"\r\n", b"\n")
            mode = 0o755 if rel in EXECUTABLE_FILES else 0o644
            add_bytes(rel, data, mode)
        add_bytes("VERSION", f"{version}\n".encode("ascii"), 0o644)
        add_bytes("REVISION", f"{commit}\n".encode("ascii"), 0o644)

    digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    sums_path.write_text(f"{digest}  {archive_path.name}\n", encoding="ascii")
    return archive_path, sums_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--source", type=Path, default=Path(__file__).resolve().parents[1]
    )
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--commit", required=True)
    args = parser.parse_args(argv)
    try:
        archive_path, sums_path = build_release(
            args.source.resolve(), args.output_dir.resolve(), args.tag, args.commit
        )
    except (OSError, ValueError, KeyError) as exc:
        print(f"package_release: {exc}", file=sys.stderr)
        return 1
    print(f"Built {archive_path} and {sums_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
