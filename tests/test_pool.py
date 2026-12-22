import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fw_builder.security import clean_slot, job_project, slot
from fw_builder.config import PROJECTS


class PoolTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_allowlist_and_context_must_agree(self):
        event = self.root / "event.json"
        for project in PROJECTS.values():
            repo = dict(private=True, full_name=project.repository, id=project.repository_id)
            event.write_text(json.dumps(dict(repository=repo)))
            with patch.dict(os.environ, GITHUB_EVENT_PATH=str(event), GITHUB_EVENT_NAME="push",
                            GITHUB_REPOSITORY=project.repository):
                self.assertEqual(job_project(), project)
                os.environ["GITHUB_REPOSITORY"] = "other/other"
                with self.assertRaises(ValueError):
                    job_project()

    def test_slot_validation(self):
        with patch.dict(os.environ, FW_BUILDER_SLOT="tr-fw-01"):
            self.assertEqual(slot(), "tr-fw-01")
            os.environ["FW_BUILDER_SLOT"] = "../projects"
            with self.assertRaises(ValueError):
                slot()

    def test_clean_workspace_preserves_sibling_and_configuration(self):
        root = self.root / "tr-fw-01"
        for folder in ("home", "jobs", "runner/_work/omnibci-fw-esp32", "runner/_work/omnibci-fw-esp32-v2",
                       "runner/_work/omnibci-fw-stm32"):
            (root / folder).mkdir(parents=True)
            (root / folder / "scratch").touch()
        keep = (root / "runner/.runner", self.root / "other")
        for file in keep:
            file.touch()
        clean_slot(root)
        self.assertFalse(list(root.rglob("scratch")))
        self.assertTrue(all(file.exists() for file in keep))

    @unittest.skipIf(os.name == "nt", "Linux links")
    def test_refuse_linked_workspace(self):
        (self.root / "jobs").symlink_to(self.root.parent)
        with self.assertRaises(ValueError):
            clean_slot(self.root)
