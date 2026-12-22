import hashlib
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from test_artifacts import images

from deploy.retention import directory, inspect_run, lifetime, main, prune_board, remove_run, verified_files
from firmware.artifacts import checksums
from firmware.projects import PROJECTS
from firmware.publish import receive


class LifetimeTests(unittest.TestCase):
    def test_cli_requires_explicit_apply(self):
        with patch("deploy.retention.prune_board") as prune, redirect_stdout(io.StringIO()):
            with patch("sys.argv", ["retention.py"]):
                main()
            count = sum(len(project.boards) for project in PROJECTS.values())
            self.assertEqual(prune.call_count, count)
            self.assertTrue(all(not call.args[-1] for call in prune.call_args_list))
            with patch("sys.argv", ["retention.py", "--a"]), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as exc:
                    main()
                self.assertEqual(exc.exception.code, 2)
            with patch("sys.argv", ["retention.py", "--apply"]):
                main()
            self.assertEqual(prune.call_count, count * 2)
            self.assertTrue(all(call.args[-1] for call in prune.call_args_list[count:]))

    def test_service_scans_explicit_state_directory(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, OMNI_FW_ROOT=root):
            with patch("deploy.retention.prune_board") as prune, patch("sys.argv", ["retention.py"]):
                with redirect_stdout(io.StringIO()):
                    main()
            self.assertTrue(prune.called)
            self.assertEqual({call.args[0] for call in prune.call_args_list}, {Path(root)})

    def test_only_exact_primary_branches_get_180_days(self):
        for name in ("main", "master"):
            self.assertEqual(lifetime(f"refs/heads/{name}"), timedelta(days=180))
        for ref in ("refs/heads/dev/main", "refs/heads/main-fix", "refs/pull/1/head", "refs/pull/42/merge"):
            self.assertEqual(lifetime(ref), timedelta(days=30))
        self.assertIsNone(lifetime("refs/tags/v2.00"))
        with self.assertRaises(ValueError):
            lifetime("HEAD")


@unittest.skipUnless(os.name == "posix", "Linux node maintenance")
class RetentionTests(unittest.TestCase):
    now = datetime(2026, 12, 1, tzinfo=UTC)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = PROJECTS["esp32-v2"]
        self.folder = self.root / self.project.name / "archive/v2"
        self.commit = self.folder / ("c" * 40)
        self.output = io.StringIO()

    def run_dir(self, run, days, ref="refs/heads/dev/test", *, seconds=0, **override):
        path = self.commit / run
        dist = path / "dist"
        dist.mkdir(parents=True)
        (path / "build.log").write_text("success")
        factory, ota = images()
        artifacts = {}
        for name, data in (("factory", factory), ("ota", ota), ("symbols", b"\x7fELF")):
            (dist / name).write_bytes(data)
            artifacts[name] = {"file": name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        record = {
            "project": self.project.name,
            "repository": self.project.repository,
            "device": self.project.boards["v2"],
            "board": "v2",
            "version": "V2.00",
            "commit": self.commit.name,
            "run": run,
            "ref": ref,
            "created_utc": (self.now - timedelta(days=days, seconds=seconds)).isoformat(),
            "signed": False,
            "artifacts": artifacts,
            **override,
        }
        (dist / "manifest.json").write_text(json.dumps(record))
        (dist / "SHA256SUMS").write_text(checksums(dist))
        return path

    def prune(self, apply=True):
        with redirect_stdout(self.output), redirect_stderr(self.output):
            return prune_board(self.root, self.project, "v2", self.now, apply)

    def recent(self, count=10):
        return [self.run_dir(f"{100 + i}-1", i) for i in range(count)]

    def test_duplicate_publication_keeps_original_run(self):
        from concurrent.futures import ThreadPoolExecutor

        run = self.run_dir("45-1", 0)
        files = [run / "build.log", *(run / "dist").iterdir()]
        header = ["esp32-v2", "v2", self.commit.name, run.name, [[p.name, p.stat().st_size] for p in files]]
        msg = json.dumps(header).encode() + b"\n" + b"".join(p.read_bytes() for p in files)
        root = self.root / "pool"
        with ThreadPoolExecutor(2) as executor:
            jobs = [executor.submit(receive, io.BytesIO(msg), root) for _ in range(2)]
        self.assertEqual(sum(job.exception() is None for job in jobs), 1)
        self.assertEqual((root / run.relative_to(self.root) / "build.log").read_text(), "success")

    def test_cutoffs_preview_apply_and_repeat(self):
        keep = self.recent()
        for i, (ref, days) in enumerate(
            [
                ("refs/heads/topic", 30),
                ("refs/pull/2/merge", 30),
                ("refs/heads/main", 180),
                ("refs/heads/master", 180),
            ]
        ):
            keep.append(self.run_dir(f"{i + 1}-1", days, ref, seconds=-1))
            self.run_dir(f"{i + 1}-2", days, ref)
        keep.append(self.run_dir("5-1", 3650, "refs/tags/v2.00"))
        keep.append(self.run_dir("local-20200501T000000Z", 500, self.commit.name))
        before = set(self.root.rglob("*"))
        self.assertEqual(self.prune(apply=False), 0)
        self.assertIn("Would remove", self.output.getvalue())
        self.assertEqual(before, set(self.root.rglob("*")))
        self.assertEqual(self.prune(), 4)
        self.assertEqual(set(self.commit.iterdir()), set(keep))
        self.assertEqual(self.prune(), 0)

    def test_keep_last_ten_even_if_all_expired(self):
        runs = [self.run_dir(f"42-{i}", 400) for i in range(1, 12)]
        self.assertEqual(self.prune(), 1)
        self.assertEqual(set(self.commit.iterdir()), set(runs[1:]))

    def test_invalid_records_cannot_displace_valid_builds(self):
        self.recent(9)
        valid = self.run_dir("1-1", 700)
        self.run_dir("2-1", 3, board="legacy")
        self.run_dir("3-1", 3, commit="a" * 40)
        self.run_dir("4-1", 3, signed=True)
        self.run_dir("5-1", 3, created_utc="2026-11-30")
        self.run_dir("6-1", -1)
        self.run_dir("7-1", 3, "unknown")
        broken = self.run_dir("8-1", 3)
        (broken / "dist/ota").write_bytes(b"corrupt")
        (self.run_dir("9-1", 3) / "dist/manifest.json").write_text("{")
        self.run_dir("10-1", 3, version=42)
        self.assertEqual(self.prune(), 0)
        self.assertTrue(valid.is_dir())
        self.assertIn("protected=10", self.output.getvalue())

    def test_extra_files_links_and_unrelated_data_survive(self):
        self.recent()
        outside = self.root / "outside"
        outside.write_text("do not touch")
        (self.run_dir("1-1", 400) / "notes").touch()
        (self.run_dir("2-1", 400) / "dist/new").touch()
        link = self.run_dir("3-1", 400) / "build.log"
        link.unlink()
        link.symlink_to(outside)
        other = self.root / "other"
        path = self.run_dir("4-1", 400)
        path.rename(other)
        path.symlink_to(other, target_is_directory=True)
        (self.folder / ("a" * 40)).symlink_to(self.commit, target_is_directory=True)
        (self.commit / "5-1").mkdir()
        self.run_dir("6-1", 400, repository="example/wrong")
        manifest = self.run_dir("7-1", 400) / "dist/manifest.json"
        manifest.unlink()
        manifest.symlink_to(manifest)
        snapshot = set(self.root.rglob("*"))
        self.assertEqual(self.prune(), 0)
        self.assertEqual(snapshot, set(self.root.rglob("*")))
        self.assertEqual(outside.read_text(), "do not touch")

    def test_changed_manifest_blocks_removal(self):
        path = self.run_dir("1-1", 400)
        build = inspect_run(path, self.project, "v2", self.now)
        files = verified_files(build)
        (path / "dist/manifest.json").write_text("{}")
        with self.assertRaises(RuntimeError):
            remove_run(build, files)
        self.assertEqual({p.name for p in (path / "dist").iterdir()}, files)

    def test_refuse_linked_board_and_concurrent_prune(self):
        import fcntl

        self.recent()
        self.run_dir("1-1", 400)
        with directory(self.folder) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                self.prune()
        alternate = self.root / "alternate"
        self.folder.rename(alternate)
        self.folder.symlink_to(alternate, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.prune()
        self.assertTrue((self.commit / "1-1").exists())
