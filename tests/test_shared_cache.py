import fcntl
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy import admin
from fw_builder import cli, config, runtime, security, workspace


class SharedCacheTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.paths = admin.Paths(deploy_root=self.root)
        self.enterContext(patch.object(workspace, "CACHE_ROOT", self.paths.cache))
        self.enterContext(
            patch.object(workspace, "RUNTIME_ROOT", self.paths.runtime_root)
        )
        self.enterContext(
            patch.object(security, "RUNTIME_ROOT", self.paths.runtime_root)
        )
        self.enterContext(
            patch.object(
                security, "pool_config", return_value={"prefix": "node", "slots": 2}
            )
        )
        self.enterContext(
            patch.dict(
                os.environ,
                GITHUB_SHA="a" * 40,
                GITHUB_RUN_ID="11",
                GITHUB_RUN_ATTEMPT="1",
                GITHUB_EVENT_NAME="push",
            )
        )
        self.env = "esp-idf-v6.1.1"
        self.image = self.root / "esp.sif"
        self.image.touch()

    def job(self, slot, project="esp32"):
        p = config.PROJECTS[project]
        event = self.root / f"{slot}.json"
        event.write_text(
            json.dumps(
                {
                    "repository": {
                        "private": True,
                        "id": p.repository_id,
                        "full_name": p.repository,
                    }
                }
            )
        )
        os.environ.update(
            FW_BUILDER_SLOT=slot,
            GITHUB_EVENT_PATH=str(event),
            GITHUB_REPOSITORY=p.repository,
        )
        job = workspace.Job()
        job.src.mkdir(parents=True)
        job.dist.mkdir()
        return job

    def cache_mount(self, job, env, *, verify=False, enabled=True):
        cfg = dict(config.ENVIRONMENTS[self.env], cache=enabled, cache_max_size="3G")
        with patch.object(runtime, "environment", return_value=(cfg, self.image)):
            argv = runtime.command(
                job,
                env,
                ["true"],
                job.path / "session",
                verify=verify,
                ident={"sha256": "b" * 64},
            )
        self.assertIn("FW_BUILDER_CACHE_DIR=/ccache", argv)
        self.assertIn("CCACHE_DIR=/ccache", argv)
        self.assertIn("CCACHE_MAXSIZE=3G", argv)
        self.assertIn("CCACHE_NOHARDLINK=1", argv)
        return Path(
            next(
                arg.removesuffix(":/ccache") for arg in argv if arg.endswith(":/ccache")
            )
        )

    def test_shared_across_slots_but_not_projects_or_toolchains(self):
        a, b = self.job("node-01"), self.job("node-02")
        self.assertNotEqual(a.path, b.path)
        self.assertEqual(a.path, self.root / "runtime/node-01/jobs/esp32/11-1")
        shared = self.cache_mount(a, self.env)
        self.assertEqual(shared, self.root / "cache/esp32" / self.env)
        self.assertEqual(shared, self.cache_mount(b, self.env))
        self.assertNotEqual(
            shared, self.cache_mount(self.job("node-02", "stm32-wifi"), self.env)
        )
        self.assertNotEqual(shared, self.cache_mount(b, "esp-idf-vNext"))
        self.assertEqual(
            self.cache_mount(b, self.env, verify=True), b.path / "session/cache"
        )
        self.assertEqual(self.cache_mount(b, self.env, enabled=False), b.path / "cache")
        (shared / "marker").touch()
        os.environ["FW_BUILDER_SLOT"] = "node-01"
        security.guard(completed=True)
        self.assertFalse(a.path.exists())
        self.assertTrue(b.src.is_dir())
        self.assertTrue((shared / "marker").exists())

    def test_all_toolchains_share_only_the_configured_cache(self):
        for project, env, size in (
            ("esp32", self.env, "1G"),
            ("ch585f", "ncs-v3.4.1", "2G"),
            ("stm32-wifi", "arm-gnu-v14.2.1", "1G"),
            ("bciband", "wch-riscv-gcc-v12.2.0", "1G"),
        ):
            with self.subTest(env=env), patch.object(config, "IMAGES", self.root):
                (self.root / config.ENVIRONMENTS[env]["image"]).touch()
                for slot in ("node-01", "node-02"):
                    job = self.job(slot, project)
                    for verify in (False, True):
                        scratch = job.path / "tmp"
                        argv = runtime.command(
                            job,
                            env,
                            ["true"],
                            scratch,
                            verify=verify,
                            ident={"sha256": "a" * 64},
                        )
                        expected = (
                            scratch / "cache"
                            if verify
                            else self.paths.cache / project / env
                        )
                        self.assertIn(f"{expected}:/ccache", argv)
                        self.assertIn("CCACHE_MAXSIZE=" + size, argv)

    def test_doctor_checks_ccache_only_for_enabled_environments(self):
        probe = ["my-tool", "argument with spaces"]
        cfg = {"cache": True, "probe": probe}
        with patch.object(cli.subprocess, "run") as run:
            run.return_value.returncode = 1
            run.return_value.stderr = "ccache unavailable"
            with self.assertRaisesRegex(ValueError, "ccache unavailable"):
                cli._probe_environment(self.env, cfg, self.image)
            argv = run.call_args.args[0]
            self.assertIn("CCACHE_DIR=/ccache", argv)
            self.assertIn("ccache --show-stats", argv[argv.index("fw-doctor") - 1])
            self.assertEqual(argv[-2:], probe)
            self.assertFalse(
                Path(argv[argv.index("--bind") + 1].split(":")[0]).exists()
            )
            run.return_value.returncode = 0
            cli._probe_environment(self.env, dict(cfg, cache=False), self.image)
            argv = run.call_args.args[0]
            self.assertEqual(argv[argv.index(str(self.image)) + 1 :], probe)
            self.assertNotIn("CCACHE_DIR=/ccache", argv)

    def test_invalid_policy_stops_pruning_before_deleting_data(self):
        cfg = self.paths.app / "config"
        cfg.mkdir(parents=True)
        (cfg / "access.toml").write_text(
            f'[repositories.esp32]\nenvironments = ["{self.env}"]\n'
        )
        marker = self.paths.cache / "esp32" / self.env / "keep"
        marker.parent.mkdir(parents=True)
        marker.touch()
        for bad in ({"cache": "true"}, {"cache_max_size": 1}, {"cache_max_size": "0G"}):
            with self.subTest(bad=bad):
                policy = dict(config.ENVIRONMENTS[self.env], **bad)
                (cfg / "environments.toml").write_text(
                    f'[environments."{self.env}"]\ncache = {json.dumps(policy["cache"])}\n'
                    f"cache_max_size = {json.dumps(policy['cache_max_size'])}\n"
                )
                with self.assertRaisesRegex(ValueError, "Invalid cache policy"):
                    admin.manage_cache(self.paths, "prune")
                self.assertTrue(marker.exists())
                with (
                    patch.dict(config.ENVIRONMENTS, {self.env: policy}),
                    self.assertRaises(ValueError),
                ):
                    config.environment(config.PROJECTS["esp32"], self.env)

    def test_reject_cache_symlink(self):
        job = self.job("node-01")
        job.cache.mkdir(parents=True)
        (job.cache / self.env).symlink_to(self.root)
        with self.assertRaisesRegex(ValueError, "Linked"):
            self.cache_mount(job, self.env)
        with (
            self.assertRaisesRegex(ValueError, "Linked"),
            runtime.cache_lease(job.cache / self.env),
        ):
            self.fail("Acquired a lock on a linked cache")

    def test_exec_holds_shared_lease_but_verification_does_not(self):
        job = self.job("node-01")
        cache = job.cache / self.env
        cache.mkdir(parents=True)
        ident = {"sha256": "a" * 64}
        (job.dist / "test.bin").write_bytes(b"firmware")

        def run(*args, **kwargs):
            fd = os.open(cache, os.O_DIRECTORY)
            try:
                if verify:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                else:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            finally:
                os.close(fd)
            return ["/bin/true"]

        with (
            patch.object(runtime, "command", side_effect=run),
            patch.object(runtime, "image_identity", return_value=ident),
        ):
            for verify in (False, True):
                self.assertEqual(
                    runtime.execute(job, self.env, ["true"], verify=verify), 0
                )

    def test_service_and_registration_paths(self):
        base = config.DEPLOY_ROOT
        self.assertEqual(config.RUNTIME_ROOT, base / "runtime")
        self.assertEqual(config.CACHE_ROOT, base / "cache")
        self.assertEqual(config.PROJECTS_ROOT, base / "projects")
        repo = Path(__file__).resolve().parents[1]
        units = repo / "deploy/systemd"
        pool = (units / "omnibci-fw-pool@.service").read_text()
        self.assertIn(f"HOME={base}/runtime/%i/home", pool)
        self.assertIn(f"BindPaths={base}/runtime/%i {base}/cache\n", pool)
        self.assertIn(f"InaccessiblePaths={base}/projects", pool)
        self.assertIn(f"{base}/runtime:ro", pool)
        self.assertIn(f"{base}/runner/instances:ro", pool)
        for name in ("archive@", "retention"):
            unit = (units / f"omnibci-fw-{name}.service").read_text()
            self.assertIn(f"BindPaths={base}/projects", unit)
            masks = [
                line
                for line in unit.splitlines()
                if line.startswith("InaccessiblePaths=")
            ]
            for child in ("runtime", "cache", "runner", "keys"):
                self.assertTrue(any(str(base / child) in line for line in masks))
        ops = admin.SystemOps(admin.Paths())
        deps = admin.load_toml(repo / "config/dependencies.toml")
        with patch.object(admin.subprocess, "run") as call:
            ops.register_runner("node-01", deps, "fixture")
        args = call.call_args.args[0]
        self.assertIn(f"WorkingDirectory={base}/runtime/node-01/runner", args)
        self.assertIn(f"HOME={base}/runtime/node-01/home", args)
        self.assertIn(
            (repo / "deploy/hooks/runner.path").read_text().strip(),
            next(a for a in args if a.startswith("PATH=")),
        )
        self.assertFalse(
            admin.busy_process(f"{base}/runtime/node-01/runner/bin/Runner.Listener run")
        )
        self.assertTrue(admin.busy_process(f"python3 {base}/app/fw-builder exec"))
        self.assertTrue(
            admin.busy_process(f"{base}/runtime/node-01/runner/bin/Runner.Worker spawn")
        )
