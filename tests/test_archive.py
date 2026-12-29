import io
import json
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from fw_builder import cli
from fw_builder.archive import inventory, verify
from fw_builder.config import PROJECTS, environment, revision
from fw_builder.publish import receive
from fw_builder.retention import lifetime, prune_group


@unittest.skipUnless(os.name == "posix", "Linux node")
class ArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.dist = self.root / "dist"
        self.dist.mkdir()
        (self.dist / "custom.dat").write_bytes(b"hello")
        self.project = p = next(iter(PROJECTS.values()))
        env = p.environments[0]
        _, image = environment(p, env)
        self.ident = {
            "image": image.name,
            "sha256": "b" * 64,
            "dev": 1,
            "ino": 2,
            "size": 3,
            "mtime_ns": 4,
            "ctime_ns": 5,
        }
        self.info = {
            "name": "new-target",
            "project": p.name,
            "repository": p.repository,
            "run": "1-1",
            "environment": env,
            "image_sha256": self.ident["sha256"],
            "commit": "a" * 40,
            "ref": "refs/heads/dev/test",
            "builder_commit": revision(),
            "runner": "test-fw-01",
            "files": inventory(self.dist),
        }

    def send(self, body=b"hello", *, ident=None):
        with patch(
            "fw_builder.publish.image_identity", return_value=ident or self.ident
        ):
            receive(
                io.BytesIO(json.dumps(self.info).encode() + b"\n" + body), self.root
            )

    def test_reject_bad_transfer(self):
        for body in (b"hell", b"helloo", b"jello"):
            with self.assertRaises(ValueError):
                self.send(body)
        for field in (
            "commit",
            "name",
            "run",
            "project",
            "image_sha256",
            "repository",
            "runner",
        ):
            with (
                patch.dict(self.info, {field: "../bad"}),
                self.assertRaises((KeyError, ValueError)),
            ):
                self.send()
        self.assertFalse(list(self.root.rglob("build-info.json")))

    def test_reject_image_change_during_receive(self):
        changed = dict(self.ident, sha256="c" * 64)
        with (
            patch(
                "fw_builder.publish.image_identity", side_effect=[self.ident, changed]
            ),
            self.assertRaises(ValueError),
        ):
            receive(io.BytesIO(json.dumps(self.info).encode() + b"\nhello"), self.root)
        self.assertFalse(list(self.root.rglob("build-info.json")))

    def test_file_safety(self):
        for name in ("bad/name", "a.pem", "sym"):
            p = self.dist / name
            if name == "sym":
                p.symlink_to("/etc/passwd")
            elif name == "a.pem":
                os.link(self.dist / "custom.dat", p)
            else:
                p.parent.mkdir()
            with self.assertRaises(ValueError):
                inventory(self.dist)
            if name == "bad/name":
                p.parent.rmdir()
            else:
                p.unlink()

    def test_retired_project_history_stays_read_only(self):
        self.assertNotIn("esp32-v2", PROJECTS)
        self.info.update(
            project="esp32-v2",
            repository="Omni-Intel/omnibci-fw-esp32-v2",
            name="v2",
            created_utc="2026-12-29T03:31:24+00:00",
        )
        with self.assertRaises(KeyError):
            self.send()
        run = self.root / "esp32-v2/archive/v2" / self.info["commit"] / "1-1"
        run.mkdir(parents=True)
        self.dist.rename(run / "dist")
        (run / "build-info.json").write_text(json.dumps(self.info), encoding="utf-8")
        with (
            patch("sys.argv", ["fw-builder", "history", "--root", str(self.root)]),
            patch("sys.stdout", new_callable=io.StringIO) as output,
            patch("os.umask"),
        ):
            self.assertEqual(cli.main(), 0)
        self.assertEqual(output.getvalue().strip(), f"{self.info['created_utc']} {run}")
        self.assertEqual(verify(run)["files"], self.info["files"])

    def test_storage_and_tampering(self):
        self.send()
        path = next(self.root.rglob("build-info.json")).parent
        self.assertEqual(verify(path)["files"], self.info["files"])
        with self.assertRaises(OSError):
            self.send()
        (path / "dist/custom.dat").write_bytes(b"jello")
        with self.assertRaises(ValueError):
            verify(path)

    def test_retention_limits(self):
        for i in range(12):
            self.info["run"] = f"{i + 1}-1"
            self.send()
        args = (
            self.root,
            self.project,
            "new-target",
            datetime.now(UTC) + timedelta(days=31),
        )
        self.assertEqual(prune_group(*args, False), 0)
        self.assertEqual(prune_group(*args, True), 2)
        self.assertEqual(len(list(self.root.rglob("build-info.json"))), 10)
        self.assertEqual(lifetime("refs/heads/master"), timedelta(days=180))
        self.assertEqual(lifetime("refs/heads/main"), timedelta(days=180))
        self.assertIsNone(lifetime("refs/tags/v2"))
        self.assertEqual(lifetime("refs/pull/42/merge"), timedelta(days=30))
