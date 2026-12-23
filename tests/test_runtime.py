import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fw_builder.archive import metadata
from fw_builder.config import PROJECTS, environment, label
from fw_builder.runtime import command, execute
from fw_builder.security import allowed_event


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name).resolve()
        self.job = SimpleNamespace(
            path=path,
            src=path / "source",
            dist=path / "out",
            cache=path / "cache",
            project=PROJECTS["stm32"],
            run="3-1",
            commit="a" * 40,
            slot="tr-fw-02",
            report=path / "verified.json",
        )
        self.job.src.mkdir()
        self.job.dist.mkdir()
        self.name = self.job.project.environments[0]
        (self.job.cache / self.name).mkdir(parents=True)
        self.ident = {
            "image": "ncs_v3.4.1.sif",
            "sha256": "a" * 64,
            "dev": 1,
            "ino": 2,
            "size": 3,
            "mtime_ns": 4,
            "ctime_ns": 5,
        }

    def test_cross_and_resource_policy(self):
        for key, allowed in {
            "stm32": ("ncs-v3.4.1",),
            "stm32-wifi": ("arm-gnu-v14.2.1", "esp-idf-v6.1.1"),
            "ch585f": ("wch-riscv-gcc-v12.2.0", "ncs-v3.4.1"),
            "bciband": ("wch-riscv-gcc-v12.2.0",),
        }.items():
            project = PROJECTS[key]
            self.assertEqual(project.environments, allowed)
            expected_resources = (
                ("development-keys", "development-trust") if key == "stm32" else ()
            )
            self.assertEqual(project.resources, expected_resources)
            for name in allowed:
                self.assertFalse(environment(project, name)[0]["network"])

    def test_authorization(self):
        p = self.job.project
        repo = {"private": True, "full_name": p.repository, "id": p.repository_id}
        for event in ("push", "workflow_dispatch"):
            self.assertTrue(allowed_event(p, event, {"repository": repo}))
        for head in (None, {"id": 1}, repo):
            data = {"repository": repo, "pull_request": {"head": {"repo": head}}}
            self.assertEqual(allowed_event(p, "pull_request", data), head == repo)
        self.assertFalse(allowed_event(p, "pull_request_target", data))
        with self.assertRaises(ValueError):
            environment(PROJECTS["esp32"], self.name)
        for bad in ("..", "/tmp", "bad/path", "bad\n"):
            with self.assertRaises(ValueError):
                label(bad)

    @unittest.skipUnless(os.name == "posix", "Linux mount syntax")
    def test_only_admin_mounts_and_literal_argv(self):
        job = self.job
        cfg = {"cache": True, "jobs": 4, "probe": ["true"]}
        resource = {
            "source": str(job.src),
            "target": "/keys",
            "readonly": True,
            "secret": True,
        }
        args = ["other-script", "--bind", "/tmp:/host", "$(echo hello)"]
        with (
            patch(
                "fw_builder.runtime.environment",
                return_value=(cfg, Path("/bin/sh").resolve()),
            ),
            patch(
                "fw_builder.runtime.RESOURCES",
                dict.fromkeys(job.project.resources, resource),
            ),
            patch("fw_builder.runtime.image_identity", return_value=self.ident),
        ):
            for verify, secrets in ((True, False), (False, True), (False, False)):
                argv = command(
                    job,
                    self.name,
                    args,
                    job.path / str(verify) / str(secrets),
                    secrets,
                    verify,
                )
                self.assertEqual(argv[-4:], args)
                self.assertEqual(argv[argv.index("--network") + 1], "none")
                self.assertIn(f"FW_BUILDER_IMAGE_SHA256={self.ident['sha256']}", argv)
                self.assertEqual(f"{job.src}:/keys:ro" in argv, secrets)
                self.assertEqual(f"{job.dist}:/out:ro" in argv, verify)
                self.assertIn(f"{job.src}:/src:ro", argv)
            with self.assertRaises(ValueError):
                command(job, self.name, args, job.path, True, True)

    @unittest.skipUnless(os.name == "posix", "Linux sandbox")
    def test_exit_invalidation_and_mid_job_image_change(self):
        job = self.job
        (job.dist / "image").write_bytes(b"firmware")
        changed = dict(self.ident, sha256="f" * 64)
        with (
            patch("fw_builder.runtime.image_identity", return_value=self.ident),
            patch("fw_builder.runtime.command", return_value=["/bin/true"]),
        ):
            self.assertEqual(execute(job, self.name, ["test"], verify=True), 0)
        self.assertTrue(job.report.exists())
        report = json.loads(job.report.read_text(encoding="utf-8"))
        self.assertEqual(report["image"], self.ident)

        # Archive metadata fails if image changed after verify.
        with (
            patch("fw_builder.archive.image_identity", return_value=changed),
            self.assertRaises(ValueError),
        ):
            metadata(job, "release")

        # Execute fails if image changed between calls in the same job.
        with (
            patch("fw_builder.runtime.image_identity", return_value=changed),
            self.assertRaises(ValueError),
        ):
            execute(job, self.name, ["test"])

        # Non-zero exit invalidates verified report.
        with (
            patch("fw_builder.runtime.image_identity", return_value=self.ident),
            patch("fw_builder.runtime.command", return_value=["/bin/false"]),
        ):
            self.assertEqual(execute(job, self.name, ["test"]), 1)
        self.assertFalse(job.report.exists())
