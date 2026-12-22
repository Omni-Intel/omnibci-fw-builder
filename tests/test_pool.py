import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from firmware.ci import clean_slot, job_project, slot
from firmware.cli import state_dir
from firmware.projects import PROJECTS
from firmware.publish import receive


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

    def test_isolated_slots_and_projects(self):
        paths = set()
        with patch.dict(os.environ, OMNI_FW_ROOT=str(self.root)):
            for name in ("tr-fw-01", "tr-fw-02"):
                os.environ["OMNI_FW_SLOT"] = name
                for project in PROJECTS:
                    paths.add(state_dir(project))
            self.assertEqual(len(paths), 2 * len(PROJECTS))
            os.environ["OMNI_FW_SLOT"] = "../projects"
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

    def test_reject_invalid_transfers(self):
        header = ["esp32", "v1", "a" * 40, "123-1", [["build.log", 2]]]
        for index, bad in ((0, "../esp32"), (1, "v2"), (2, ".."), (3, "local-1"),
                           (4, [["../file", 2]]), (4, [["build.log", 1 << 30]])):
            msg = header.copy()
            msg[index] = bad
            with self.assertRaises((ValueError, KeyError)):
                receive(io.BytesIO(json.dumps(msg).encode() + b"\nxx"), self.root)
        for data in (b"x", b"xxx"):
            with self.assertRaises(ValueError):
                receive(io.BytesIO(json.dumps(header).encode() + b"\n" + data), self.root)
        self.assertFalse(list(self.root.rglob("*.log")))

    def test_failed_run_log_is_write_once(self):
        header = ["esp32", "legacy", "a" * 40, "123-1", [["build.log", 2]]]
        msg = json.dumps(header).encode() + b"\n"
        receive(io.BytesIO(msg + b"ok"), self.root)
        with self.assertRaises(FileExistsError):
            receive(io.BytesIO(msg + b"no"), self.root)
        self.assertEqual(next(self.root.rglob("123-1.log")).read_bytes(), b"ok")
