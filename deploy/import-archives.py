"""One-time, non-destructive import into a fresh archive tree. Never run during publication."""

import argparse
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fw_builder.archive import inventory, verify
from fw_builder.config import PROJECTS, label


def migrate(source, target):
    if source == target or target.is_relative_to(source):
        raise ValueError("Use a separate destination")
    count = 0
    for key, project in PROJECTS.items():
        dest = target / key / "archive"
        dest.mkdir(parents=True, exist_ok=True)
        for run in (source / key / "archive").glob("*/*/*"):
            if not run.is_dir() or run.resolve() != run:
                raise ValueError("Unexpected legacy path")
            dist = run / "dist"
            group, commit, number = run.relative_to(source / key / "archive").parts
            files = inventory(dist)
            manifest = json.loads((dist / "manifest.json").read_bytes())
            identity = (key, project.repository, group, commit, number)
            if tuple(manifest[k] for k in ("project", "repository", "board", "commit", "run")) != identity:
                raise ValueError("Legacy identity mismatch")
            sums = "".join(f"{files[n]['sha256']}  {n}\n" for n in sorted(files) if n != "SHA256SUMS")
            if sums.encode() != (dist / "SHA256SUMS").read_bytes():
                raise ValueError("Damaged legacy package")
            path = dest / label(group) / label(commit) / label(number)
            if not path.exists():
                info = {k: manifest[k] for k in ("project", "repository", "commit", "run", "created_utc",
                                                 "ref", "builder_commit", "image_sha256")}
                info.update(name=group, environment=manifest["image"], files=files, imported=True)
                shutil.copytree(dist, path / "dist")
                (path / "build-info.json").write_text(json.dumps(info, indent=2))
            if verify(path)["files"] != files:
                raise ValueError("Imported bytes differ from source")
            count += 1
    print(f"Verified {count} imported bundles")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    migrate(args.source.resolve(), args.target.resolve())
