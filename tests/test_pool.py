import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fw_builder.config import PROJECTS
from fw_builder.security import clean_slot, job_project, slot


class PoolTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_allowlist_and_context_must_agree(self):
        event = self.root / "event.json"
        for project in PROJECTS.values():
            repo = {
                "private": True,
                "full_name": project.repository,
                "id": project.repository_id,
            }
            event.write_text(json.dumps({"repository": repo}), encoding="utf-8")
            with patch.dict(
                os.environ,
                GITHUB_EVENT_PATH=str(event),
                GITHUB_EVENT_NAME="push",
                GITHUB_REPOSITORY=project.repository,
            ):
                self.assertEqual(job_project(), project)
                os.environ["GITHUB_REPOSITORY"] = "other/other"
                with self.assertRaises(ValueError):
                    job_project()

    def test_retired_v2_repository_cannot_start_jobs(self):
        self.assertIn("esp-idf-v6.1.1", PROJECTS["esp32"].environments)
        repo = {
            "private": True,
            "full_name": "Omni-Intel/omnibci-fw-esp32-v2",
            "id": 1479374803,
        }
        event = self.root / "event.json"
        event.write_text(json.dumps({"repository": repo}), encoding="utf-8")
        with (
            patch.dict(
                os.environ,
                GITHUB_EVENT_PATH=str(event),
                GITHUB_EVENT_NAME="push",
                GITHUB_REPOSITORY=repo["full_name"],
            ),
            self.assertRaisesRegex(ValueError, "Untrusted firmware job"),
        ):
            job_project()

    def test_slot_validation_uses_pool_config_prefix(self):
        with patch(
            "fw_builder.security.pool_config",
            return_value={"prefix": "alpha-fw", "slots": 2},
        ):
            with patch.dict(os.environ, FW_BUILDER_SLOT="alpha-fw-01"):
                self.assertEqual(slot(), "alpha-fw-01")
            with patch.dict(os.environ, FW_BUILDER_SLOT="alpha-fw-99"):
                self.assertEqual(slot(), "alpha-fw-99")
            for bad in ("alpha-fw-00", "alpha-fw-100", "tr-fw-01", "../projects"):
                with (
                    patch.dict(os.environ, FW_BUILDER_SLOT=bad),
                    self.assertRaises(ValueError),
                ):
                    slot()

    def test_clean_workspace_preserves_runner_diag_and_sibling(self):
        root = self.root / "test-fw-01"
        for folder in (
            "home",
            "jobs",
            "work/omnibci-fw-esp32",
            "work/omnibci-fw-stm32-wifi",
            "work/omnibci-fw-stm32",
            "diag",
            "runner",
        ):
            (root / folder).mkdir(parents=True)
            (root / folder / "scratch").touch()
        keep = (
            root / "runner/.runner",
            root / "runner/.credentials",
            root / "diag/scratch",
            self.root / "other",
        )
        for file in keep:
            file.touch()
        clean_slot(root)
        self.assertFalse((root / "home/scratch").exists())
        self.assertFalse((root / "jobs/scratch").exists())
        self.assertFalse((root / "work/omnibci-fw-esp32/scratch").exists())
        self.assertTrue((root / "runner/scratch").exists())
        self.assertTrue(all(file.exists() for file in keep))

    @unittest.skipIf(os.name == "nt", "Linux links")
    def test_refuse_linked_workspace(self):
        (self.root / "jobs").symlink_to(self.root.parent)
        with self.assertRaises(ValueError):
            clean_slot(self.root)
