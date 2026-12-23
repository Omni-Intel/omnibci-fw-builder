import fnmatch
import hashlib
import io
import json
import os
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy import admin
from deploy.package_release import build_release


class FakeSysOps:
    """In-memory stand-in for systemd, runner registration, and doctor."""

    def __init__(self, paths: admin.Paths):
        self.paths = paths
        self.skip_account = True
        self.skip_systemd = False
        self.skip_doctor = False
        self.enabled: dict[str, bool] = {}
        self.state: dict[str, str] = {}
        self.activity: dict[str, str] = {}
        self.registered_calls: list[str] = []
        self.fail_doctor_once = False
        self.fail_drain_slots: set[str] = set()
        self.reloaded = 0

    def ensure_account(self, projects: dict, envs: dict) -> None:
        self.paths.runtime_root.mkdir(parents=True, exist_ok=True)
        self.paths.cache.mkdir(exist_ok=True)
        for project, env in admin.cache_pairs(projects, envs):
            (self.paths.cache / project / env).mkdir(parents=True, exist_ok=True)
        for p in projects:
            (self.paths.projects / p / "archive").mkdir(parents=True, exist_ok=True)

    def ensure_slot_dirs(self, slot: str) -> None:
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

    def check_resources_for_slots(self, slots: int) -> None:
        admin.validate_slots(slots)

    def unit_state(self, unit: str) -> str:
        return self.state.get(unit, "inactive")

    def unit_enabled(self, unit: str) -> bool:
        return self.enabled.get(unit, False)

    def list_active_units(self, pattern: str) -> list[str]:
        return sorted(
            u
            for u, st in self.state.items()
            if st in ("active", "activating") and fnmatch.fnmatch(u, pattern)
        )

    def enabled_units(self, pattern):
        return [
            u
            for u, enabled in self.enabled.items()
            if enabled and fnmatch.fnmatch(u, pattern)
        ]

    def enable_unit(self, unit):
        self.enabled[unit] = True

    def daemon_reload(self) -> None:
        self.reloaded += 1

    def verify_units(self, unit_files: list[Path]) -> None:
        return None

    def start_unit(self, unit: str, *, enable: bool = False) -> None:
        if enable:
            self.enabled[unit] = True
        self.state[unit] = "active"

    def disable_unit(self, unit: str) -> None:
        self.enabled[unit] = False

    def stop_unit_nowait(self, unit: str) -> None:
        self.state[unit] = "inactive"

    def stop_unit_sync(self, unit: str) -> None:
        self.state[unit] = "inactive"

    def drain_and_stop_slot(self, slot: str, *, disable: bool, timeout: float) -> None:
        if slot in self.fail_drain_slots:
            raise RuntimeError(f"Timed out waiting for {slot} to become idle")
        unit = f"omnibci-fw-pool@{slot}.service"
        if disable:
            self.enabled[unit] = False
        self.state[unit] = "inactive"

    def wait_for_aux_services_idle(self, timeout: float) -> None:
        return None

    def unpack_runner(self, slot: str, package: Path) -> None:
        self.ensure_slot_dirs(slot)

    def register_runner(self, slot: str, deps: dict, token: str) -> None:
        if not token:
            raise ValueError("Missing token")
        inst = self.paths.instances / slot
        (inst / ".runner").write_text(f'{{"agentName":"{slot}"}}\n', encoding="utf-8")
        (inst / ".credentials").write_text('{"scheme":"OAuth"}\n', encoding="utf-8")
        for name in (".credentials_rsaparams", ".path", "runsvc.sh"):
            (inst / name).touch()
        self.registered_calls.append(slot)

    def run_doctor(self) -> None:
        if self.fail_doctor_once:
            self.fail_doctor_once = False
            raise RuntimeError("Simulated doctor failure")

    def slot_activity(self, slot: str) -> str:
        return (
            "idle"
            if self.unit_state(f"omnibci-fw-pool@{slot}.service") == "active"
            else "stopped"
        )

    def local_runner_version(self, slot: str) -> str:
        return (
            "2.338.2"
            if (self.paths.instances / slot / ".runner").is_file()
            else "not-installed"
        )


@unittest.skipUnless(os.name == "posix", "POSIX deployment tests")
class AdminLifecycleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.paths = admin.Paths(
            deploy_root=self.root / "opt/omnibci-fw-builder",
            systemd_dir=self.root / "etc/systemd/system",
        )
        self.ops = FakeSysOps(self.paths)
        self.repo = Path(__file__).resolve().parents[1]
        self.bundle = self._make_bundle("v1.0.0", "a" * 40)
        self.images_dir = self.root / "in-images"
        self.images_dir.mkdir()
        for name in (
            "esp-idf_v6.1.1.sif",
            "ncs_v3.4.1.sif",
            "arm-gnu_v14.2.1.sif",
            "wch-riscv-gcc_v12.2.0.sif",
        ):
            (self.images_dir / name).write_bytes(f"image:{name}:v1".encode())
        self.keys_dir = self.root / "in-keys"
        self.keys_dir.mkdir()
        for part in admin.KEY_PARTS:
            (self.keys_dir / f"{part}-signing.pem").write_bytes(f"key:{part}".encode())
        self.deps_dir = self.root / "in-deps"
        (self.deps_dir / "lib").mkdir(parents=True)
        (self.deps_dir / "lib/libicuuc.so.77.1").write_bytes(b"icu")
        (self.deps_dir / "lib/libicui18n.so.77.1").write_bytes(b"i18n")
        (self.deps_dir / "lib/icudt77l.dat").write_bytes(b"data")
        for name in admin.ACTION_DIRS:
            self._action(name, "a" * 40)
        self.runner_pkg = self.root / "runner.tar.gz"
        self.runner_pkg.write_bytes(b"fake-runner-tarball")
        self.runner_sha = hashlib.sha256(b"fake-runner-tarball").hexdigest()

    def _action(self, name, commit):
        folder = self.deps_dir / "actions" / name
        folder.mkdir(parents=True, exist_ok=True)
        with tarfile.open(
            folder / (commit + ".tar.gz"), "w:gz", pax_headers={"comment": commit}
        ) as tf:
            tf.addfile(tarfile.TarInfo("action/action.yml"))

    def _make_bundle(self, tag: str, commit: str) -> Path:
        out = self.root / f"pkg-{tag}-{commit[:6]}"
        # Temporarily copy repo if testing a different version
        src = self.repo
        if tag != "v1.0.0":
            src = self.root / f"src-{tag}"
            shutil.copytree(
                self.repo, src, ignore=shutil.ignore_patterns(".git", "__pycache__")
            )
            py = src / "pyproject.toml"
            py.write_text(
                py.read_text(encoding="utf-8").replace(
                    'version = "1.0.0"', f'version = "{tag[1:]}"'
                ),
                encoding="utf-8",
            )
        archive_path, _ = build_release(src, out, tag, commit)
        extracted = out / "extracted"
        with tarfile.open(archive_path, mode="r:gz") as tar:
            tar.extractall(extracted, filter="data")
        return extracted / f"omnibci-fw-builder-{tag}"

    def _patch_deps_and_keys(self):
        return (
            patch.object(admin, "verify_key_fingerprint", return_value=None),
            patch.object(
                admin,
                "runner_asset",
                return_value={
                    "filename": "actions-runner.tar.gz",
                    "url": "https://github.com/actions/runner/x",
                    "sha256": self.runner_sha,
                },
            ),
        )

    def _install_two(self):
        for patcher in self._patch_deps_and_keys():
            self.enterContext(patcher)
        admin.apply_bundle(
            self.paths,
            self.ops,
            self.bundle,
            images_dir=self.images_dir,
            keys_dir=self.keys_dir,
            deps_dir=self.deps_dir,
            runner_package=self.runner_pkg,
            prefix="test-fw",
            slots=2,
            token_provider=lambda slots: dict.fromkeys(slots, "fixture"),
        )

    def test_shared_cache_survives_scale_upgrade_and_prunes_only_idle_data(self):
        from fw_builder.runtime import cache_lease

        self._install_two()
        p = self.paths
        self.assertEqual(p.runtime_root, p.deploy_root / "runtime")
        self.assertTrue((p.projects / "bciband/archive").is_dir())
        self.assertEqual(
            {str(d.relative_to(p.cache)) for d in p.cache.glob("*/*")},
            {
                "esp32/esp-idf-v6.1.1",
                "esp32-v2/esp-idf-v6.1.1",
                "stm32/ncs-v3.4.1",
                "stm32-wifi/esp-idf-v6.1.1",
                "stm32-wifi/arm-gnu-v14.2.1",
                "ch585f/ncs-v3.4.1",
                "ch585f/wch-riscv-gcc-v12.2.0",
                "bciband/wch-riscv-gcc-v12.2.0",
            },
        )
        env = "esp-idf-v6.1.1"
        cache = p.cache / "esp32" / env
        other = p.cache / "esp32-v2" / env
        for leaf in (cache, other):
            (leaf / "marker").write_bytes(b"obj")
        admin.apply_bundle(p, self.ops, self.bundle, slots=0)
        admin.apply_bundle(p, self.ops, self._make_bundle("v1.0.1", "c" * 40), slots=2)
        admin.rollback(p, self.ops)
        self.assertEqual(admin.manage_cache(p, "status", "esp32")[0]["bytes"], 3)
        with cache_lease(cache), cache_lease(cache):
            self.assertEqual(
                admin.manage_cache(p, "clean", "esp32")[0]["state"], "busy"
            )
        retired = p.cache / "esp32" / "old-version"
        retired.mkdir()
        (retired / "marker").touch()
        with cache_lease(retired):
            admin.manage_cache(p, "prune")
            self.assertTrue(retired.exists())
        admin.manage_cache(p, "prune")
        self.assertFalse(retired.exists())
        self.assertTrue((cache / "marker").exists())
        admin.manage_cache(p, "clean", "esp32")
        self.assertFalse((cache / "marker").exists())
        self.assertTrue((other / "marker").exists())
        self.assertTrue(cache.is_dir())
        (p.cache / "esp32/linked").symlink_to(other)
        with self.assertRaises(ValueError):
            admin.manage_cache(p, "prune")
        self.assertTrue((other / "marker").exists())

    def test_cache_policy_requires_safe_names(self):
        for key, env in (("../keys", "valid"), ("valid", "../keys")):
            with self.assertRaisesRegex(ValueError, "Invalid project"):
                admin.cache_pairs(
                    {key: {"environments": [env]}}, {env: {"cache": True}}
                )

    def test_installed_archive_execstart_loads_local_module(self):
        self._install_two()
        unit = self.paths.systemd_dir / "omnibci-fw-archive@.service"
        command = next(
            line.split("=", 1)[1]
            for line in unit.read_text().splitlines()
            if line.startswith("ExecStart=")
        )
        # Empty input reaches the receiver's header check without touching host archives.
        proc = subprocess.run(
            shlex.split(command),
            cwd=self.paths.app,
            input=b"",
            capture_output=True,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b"Invalid header", proc.stderr, proc.stderr)
        self.assertIn(
            str(self.paths.app / "fw_builder/publish.py").encode(), proc.stderr
        )

    def test_partial_drain_timeout_restores_prior_runners(self):
        self._install_two()
        v2 = self._make_bundle("v1.0.1", "b" * 40)
        admin.apply_bundle(self.paths, self.ops, v2)
        original = self.ops.state.copy()
        self.ops.fail_drain_slots.add("test-fw-01")
        for change in (admin.apply_bundle, admin.rollback):
            with (
                self.subTest(change=change.__name__),
                self.assertRaisesRegex(RuntimeError, "Timed out"),
            ):
                if change is admin.rollback:
                    change(self.paths, self.ops)
                else:
                    change(self.paths, self.ops, self.bundle)
            self.assertEqual(self.ops.state, original)
            self.assertEqual((self.paths.app / "VERSION").read_text().strip(), "1.0.1")

    def test_auxiliary_wait_failure_and_unchanged_apply_repair(self):
        self._install_two()
        original = self.ops.state.copy()
        with (
            patch.object(
                self.ops, "wait_for_aux_services_idle", side_effect=RuntimeError("busy")
            ),
            self.assertRaisesRegex(RuntimeError, "busy"),
        ):
            admin.apply_bundle(
                self.paths, self.ops, self._make_bundle("v1.0.1", "b" * 40)
            )
        self.assertEqual(self.ops.state, original)
        self.ops.state["omnibci-fw-pool@test-fw-02.service"] = "inactive"
        admin.apply_bundle(self.paths, self.ops, self.bundle)
        self.assertEqual(self.ops.state, original)
        self.assertEqual(len(self.ops.registered_calls), 2)

    def test_replaced_image_rollback_rebuilds_identity(self):
        self._install_two()
        name = "ncs_v3.4.1.sif"
        image = self.paths.images / name
        old = image.read_bytes()
        (self.images_dir / name).write_bytes(b"replacement")
        original = self.ops.state.copy()

        def check_restored():
            self.assertEqual(image.read_bytes(), old)
            entries = json.loads(self.paths.metadata.read_bytes())["images"]
            for filename, entry in entries.items():
                self.assertEqual(
                    entry, admin.metadata_entry(self.paths.images / filename)
                )
            self.assertEqual(self.ops.state, original)

        self.ops.fail_doctor_once = True
        with patch.object(self.ops, "run_doctor", wraps=self.ops.run_doctor) as doctor:
            with self.assertRaisesRegex(RuntimeError, "Simulated doctor"):
                admin.apply_bundle(
                    self.paths, self.ops, self.bundle, images_dir=self.images_dir
                )
            self.assertEqual(doctor.call_count, 2)
        check_restored()

        admin.apply_bundle(
            self.paths, self.ops, self.bundle, images_dir=self.images_dir
        )
        self.assertEqual(image.read_bytes(), b"replacement")
        self.assertEqual((self.paths.previous / "images" / name).read_bytes(), old)
        admin.rollback(self.paths, self.ops)
        check_restored()

    def test_drain_requires_reliable_unit_and_listener(self):
        ops = admin.SystemOps(self.paths)
        for state, procs in (
            ("unknown", []),
            ("active", []),
            ("active", [(1, "runsvc.sh")]),
            ("active", [(2, "Runner.Listener"), (3, "Runner.Listener")]),
        ):
            with (
                self.subTest(state=state, procs=procs),
                patch.object(ops, "unit_state", return_value=state),
                patch.object(ops, "cgroup_procs", return_value=procs),
                patch.object(ops, "disable_unit") as disable,
                patch.object(ops, "stop_unit_nowait") as stop,
                patch.object(admin.os, "pidfd_open") as signal_target,
            ):
                with self.assertRaises(RuntimeError):
                    ops.drain_and_stop_slot("test-fw-01", disable=True, timeout=1)
                signal_target.assert_not_called()
                stop.assert_not_called()
                disable.assert_not_called()
        for status, path in ((0, ""), (1, "/not-a-unit")):
            with (
                patch.object(
                    subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], status, path),
                ),
                self.assertRaises(RuntimeError),
            ):
                ops.cgroup_procs("test.service")

    def test_listener_resumed_if_second_scan_fails(self):
        ops = admin.SystemOps(self.paths)
        with (
            patch.object(ops, "unit_state", return_value="active"),
            patch.object(
                ops,
                "cgroup_procs",
                side_effect=[[(123, "/bin/Runner.Listener run")], []],
            ),
            patch.object(ops, "stop_unit_nowait") as stop,
            patch.object(os, "pidfd_open", return_value=12),
            patch.object(os, "close"),
            patch.object(Path, "read_text", return_value="State:\tT (stopped)\n"),
            patch.object(admin.signal, "pidfd_send_signal") as send,
        ):
            with self.assertRaisesRegex(RuntimeError, "Listener changed"):
                ops.drain_and_stop_slot("test-fw-01", disable=True, timeout=1)
            self.assertEqual(
                [c.args[1] for c in send.call_args_list],
                [admin.signal.SIGSTOP, admin.signal.SIGCONT],
            )
            stop.assert_not_called()

    def test_registration_passes_token_only_through_stdin(self):
        ops = admin.SystemOps(self.paths)
        deps = admin.load_toml(self.repo / "config/dependencies.toml")
        token = "fixture-$USER-123"
        with patch.object(subprocess, "run") as run:
            ops.register_runner("test-fw-01", deps, token + "\r\n")

        cmd = run.call_args.args[0]
        stdin = run.call_args.kwargs["input"]
        # systemd otherwise expands the Bash expression before stdin is read.
        self.assertIn("--expand-environment=no", cmd[1 : cmd.index("/usr/bin/env")])
        self.assertNotIn(token, " ".join(cmd))
        self.assertEqual(stdin, (token + "\n").encode())

        # Run the actual registration shell without systemd, GitHub or credentials.
        script = self.root / "config.sh"
        script.write_text(
            "#!/bin/bash\n"
            "set -eu\n"
            "test \"$ACTIONS_RUNNER_INPUT_TOKEN\" = 'fixture-$USER-123'\n"
            'test "$5" = test-fw-01\n'
        )
        script.chmod(0o755)
        subprocess.run(
            cmd[cmd.index("/usr/bin/env") :], input=stdin, cwd=self.root, check=True
        )

    def test_unpacked_runner_can_retry_registration(self):
        slot = "test-fw-01"
        inst = self.paths.instances / slot
        self.ops.ensure_slot_dirs(slot)
        ops = admin.SystemOps(self.paths)
        # Use real tar and bash with a fixture package. Never invoke runuser or GitHub.
        fixture = self.root / "fixture"
        (fixture / "bin").mkdir(parents=True)
        for entry in ("bin/runsvc.sh", "config.sh"):
            script = fixture / entry
            script.write_text('#!/bin/bash\ntest "$1" = --version\n')
            script.chmod(0o755)
        with tarfile.open(self.runner_pkg, "w:gz") as tar:
            for name in ("config.sh", "bin"):
                tar.add(fixture / name, arcname=name)
        run = subprocess.run

        def as_test_user(argv, **kw):
            return run(argv[argv.index("bash") :], **kw)

        def attempt(token):
            admin.reconcile_slots(
                self.paths,
                self.ops,
                {},
                "test-fw",
                1,
                token_provider=lambda slots: {slot: token},
            )

        with (
            patch.object(ops, "ensure_slot_dirs"),
            patch.object(self.ops, "unpack_runner", side_effect=ops.unpack_runner),
            patch.object(admin, "ensure_runner_package", return_value=self.runner_pkg),
            patch.object(subprocess, "run", side_effect=as_test_user),
        ):
            with (
                patch.object(
                    self.ops,
                    "register_runner",
                    side_effect=RuntimeError("expired token"),
                ),
                self.assertRaisesRegex(RuntimeError, "expired token"),
            ):
                attempt("expired")
            self.assertFalse(admin._is_registered(self.paths, slot))
            self.runner_pkg.unlink()  # A retry must not re-extract the package.
            attempt("fresh")
            self.assertTrue(admin._is_registered(self.paths, slot))
            self.assertEqual(self.ops.registered_calls, [slot])
            self.assertTrue(self.ops.unit_enabled("omnibci-fw-pool@test-fw-01.service"))
            (inst / ".runner").unlink()
            (inst / ".credentials").write_text("partial")
            with self.assertRaisesRegex(ValueError, "Incomplete registration"):
                ops.unpack_runner(slot, self.runner_pkg)
            self.assertEqual((inst / ".credentials").read_text(), "partial")

    def test_key_permissions_during_copy_and_on_failure(self):
        keys = self.paths.keys
        keys.parent.mkdir(parents=True)
        pins = dict.fromkeys(admin.KEY_PARTS, "dummy")
        copy = shutil.copyfileobj

        def check(src, dst):
            self.assertEqual(os.fstat(dst.fileno()).st_mode & 0o777, 0o600)
            self.assertEqual(keys.stat().st_mode & 0o777, 0o750)
            self.assertEqual(next(keys.glob(".stage-*")).stat().st_mode & 0o777, 0o700)
            copy(src, dst)

        with (
            patch.object(admin, "verify_key_fingerprint"),
            patch.object(shutil, "copyfileobj", check),
        ):
            admin.install_keys(self.paths, self.keys_dir, pins, os.getgid())
        before = admin.tree_digest(keys)
        self.assertEqual(self.paths.dev_keys.stat().st_mode & 0o777, 0o750)
        self.assertEqual([mode for mode, _ in before.values()], [0o440] * 3)
        with (
            patch.object(
                admin, "verify_key_fingerprint", side_effect=ValueError("invalid key")
            ),
            self.assertRaisesRegex(ValueError, "invalid key"),
        ):
            admin.install_keys(self.paths, self.keys_dir, pins, os.getgid())
        self.assertEqual(before, admin.tree_digest(keys))

    def test_deps_only_upgrade_rejection_and_rollback(self):
        self._install_two()
        p = self.paths
        original = [admin.tree_digest(d) for d in (p.lib, p.actions)]
        (self.deps_dir / "lib/libicuuc.so.77.1").write_bytes(b"updated")
        self._action("actions_upload-artifact", "c" * 40)

        def apply():
            return admin.apply_bundle(p, self.ops, self.bundle, deps_dir=self.deps_dir)[
                "status"
            ]

        self.ops.fail_doctor_once = True
        with self.assertRaisesRegex(RuntimeError, "Simulated doctor"):
            apply()
        self.assertEqual(original, [admin.tree_digest(d) for d in (p.lib, p.actions)])
        self.assertEqual(apply(), "applied")
        self.assertEqual(apply(), "unchanged")
        self.assertEqual((p.lib / "libicuuc.so.77.1").read_bytes(), b"updated")
        self.assertTrue(
            (p.actions / "actions_upload-artifact" / ("c" * 40 + ".tar.gz")).exists()
        )
        admin.rollback(p, self.ops)
        self.assertEqual(original, [admin.tree_digest(d) for d in (p.lib, p.actions)])
        with patch.object(self.ops, "drain_and_stop_slot") as stop:
            shutil.rmtree(self.deps_dir / "actions/actions_upload-artifact")
            with self.assertRaisesRegex(ValueError, "Missing Action"):
                apply()
            (self.deps_dir / "lib/libicuuc.so.77.1").unlink()
            with self.assertRaisesRegex(ValueError, "Missing ICU"):
                apply()
            stop.assert_not_called()

    def test_late_start_failure_restores_exact_pool_and_units(self):
        self._install_two()
        p, ops = self.paths, self.ops
        v2 = self._make_bundle("v1.0.1", "d" * 40)
        original_start = ops.start_unit
        extra = "omnibci-fw-pool@test-fw-03.service"
        for failing in (admin.SOCKET_UNIT, admin.TIMER_UNIT, extra):

            def fail(unit, *, enable=False, target=failing):
                original_start(unit, enable=enable)
                if unit == target and enable:
                    raise RuntimeError("failed after enabling")

            with (
                self.subTest(failing=failing),
                patch.object(ops, "start_unit", side_effect=fail),
            ):
                with self.assertRaisesRegex(RuntimeError, "failed after enabling"):
                    admin.apply_bundle(
                        p,
                        ops,
                        v2,
                        slots=3,
                        token_provider=lambda slots: dict.fromkeys(slots, "test"),
                    )
                self.assertEqual((p.app / "VERSION").read_text().strip(), "1.0.0")
                self.assertEqual(admin.read_pool_toml(p.pool_toml)["slots"], 2)
                self.assertEqual(ops.unit_state(extra), "inactive")
                self.assertFalse(ops.unit_enabled(extra))
                for unit in (
                    admin.SOCKET_UNIT,
                    admin.TIMER_UNIT,
                    "omnibci-fw-pool@test-fw-01.service",
                    "omnibci-fw-pool@test-fw-02.service",
                ):
                    self.assertEqual(ops.unit_state(unit), "active")
                    self.assertTrue(ops.unit_enabled(unit))

    def test_failed_manual_rollback_restores_current_release(self):
        self._install_two()
        self.paths.admin_script.unlink()
        admin.apply_bundle(self.paths, self.ops, self._make_bundle("v1.0.1", "d" * 40))
        self.assertTrue(os.access(self.paths.admin_script, os.X_OK))
        self.ops.fail_doctor_once = True
        with self.assertRaisesRegex(RuntimeError, "Simulated doctor"):
            admin.rollback(self.paths, self.ops)
        self.assertEqual((self.paths.app / "VERSION").read_text().strip(), "1.0.1")
        self.assertEqual(
            (self.paths.previous / "app/VERSION").read_text().strip(), "1.0.0"
        )
        self.assertEqual(admin.status_report(self.paths, self.ops)["running_slots"], 2)

    def test_deployment_local_admin_script(self):
        self._install_two()
        p = self.paths
        script = p.deploy_root / "admin"
        self.assertTrue(script.is_file())
        self.assertFalse(script.is_symlink())
        self.assertEqual(script.stat().st_mode & 0o777, 0o755)
        if os.geteuid() == 0:
            self.assertEqual((script.stat().st_uid, script.stat().st_gid), (0, 0))
        content = script.read_text()
        self.assertNotIn(str(p.deploy_root), content)
        self.assertNotIn("/usr/local/bin", content)
        self.assertIn('"$ROOT/app/deploy/admin.py"', content)
        subprocess.run(["bash", "-n", script], check=True)
        result = subprocess.run(
            ["./admin", "status", "--json", "--skip-systemd", "--skip-account"],
            cwd=p.deploy_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if os.geteuid() == 0:
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["prefix"], "test-fw")
        else:
            self.assertEqual(result.returncode, 1)
            self.assertIn("Run as root", result.stderr)

        # Local asset updates use the installed app as the bundle.
        inode = script.stat().st_ino
        self.assertEqual(admin.apply_bundle(p, self.ops, p.app)["status"], "unchanged")
        self.assertEqual(script.stat().st_ino, inode)
        (self.images_dir / "ncs_v3.4.1.sif").write_bytes(b"replacement")
        admin.apply_bundle(p, self.ops, p.app, images_dir=self.images_dir)
        self.assertEqual((p.images / "ncs_v3.4.1.sif").read_bytes(), b"replacement")
        script.chmod(0o644)
        admin.rollback(p, self.ops)
        self.assertEqual(script.stat().st_mode & 0o777, 0o755)
        self.assertEqual(script.read_text(), content)

    def test_linked_admin_refused_before_stopping_workers(self):
        self._install_two()
        p = self.paths
        p.admin_script.unlink()
        other = self.root / "other"
        other.write_text("untouched")
        p.admin_script.symlink_to(other)
        with patch.object(self.ops, "drain_and_stop_slot") as drain:
            with self.assertRaisesRegex(ValueError, "symlink"):
                admin.apply_bundle(p, self.ops, self._make_bundle("v1.0.1", "e" * 40))
            drain.assert_not_called()
        self.assertEqual(other.read_text(), "untouched")

    def test_same_release_repairs_service_state_and_admin_script(self):
        self._install_two()
        p, ops = self.paths, self.ops
        p.admin_script.unlink()
        for unit in (admin.SOCKET_UNIT, admin.TIMER_UNIT):
            ops.stop_unit_sync(unit)
            ops.disable_unit(unit)
        extra = "omnibci-fw-pool@test-fw-08.service"
        ops.enable_unit(extra)
        self.assertEqual(admin.apply_bundle(p, ops, self.bundle)["status"], "applied")
        for unit in (admin.SOCKET_UNIT, admin.TIMER_UNIT):
            self.assertEqual(ops.unit_state(unit), "active")
            self.assertTrue(ops.unit_enabled(unit))
        self.assertFalse(ops.unit_enabled(extra))
        self.assertTrue(os.access(p.admin_script, os.X_OK))
        p.admin_script.write_text("outdated")
        self.assertEqual(admin.apply_bundle(p, ops, self.bundle)["status"], "applied")
        self.assertEqual(p.admin_script.read_text(), admin.ADMIN_WRAPPER)
        self.assertEqual(admin.apply_bundle(p, ops, self.bundle)["status"], "unchanged")

    def test_lock_precedes_pool_reads(self):
        self._install_two()
        fd = admin._lock_ctx(self.paths.lock_file)
        try:
            with patch.object(admin, "read_pool_toml") as read:
                with self.assertRaisesRegex(RuntimeError, "in progress"):
                    admin.apply_bundle(self.paths, self.ops, self.bundle)
                read.assert_not_called()
        finally:
            admin.release_lock(fd)

    def test_status_inspects_metadata_without_executing_runner(self):
        self._install_two()
        p = self.paths
        slot = "test-fw-01"
        inst = p.instances / slot
        (inst / "bin").mkdir()
        path = inst / "bin/Runner.Listener.deps.json"
        path.write_text(json.dumps({"libraries": {"Runner.Listener/2.338.2": {}}}))
        (inst / ".credentials_rsaparams").unlink()
        with patch.object(
            subprocess, "run", side_effect=AssertionError("Unexpected subprocess")
        ):
            ops = admin.SystemOps(p, skip_systemd=True)
            report = admin.status_report(p, ops)
            self.assertEqual(report["configured_slots"], 1)
            self.assertFalse(report["slots"][0]["configured"])
            self.assertEqual(report["slots"][0]["version"], "2.338.2")
            path.write_text("invalid json")
            self.assertEqual(ops.local_runner_version(slot), "unknown")

    def test_release_tag_matches_embedded_version(self):
        tag = "v1.0.1"
        name = f"omnibci-fw-builder-{tag}.tar.gz"
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            tf.add(self.bundle, arcname=name.removesuffix(".tar.gz"))
        blob = buf.getvalue()
        sums = f"{hashlib.sha256(blob).hexdigest()}  {name}".encode()

        def download(url, dest, **kwargs):
            dest.write_bytes(blob if dest.name == name else sums)

        with (
            patch.object(admin, "https_download", side_effect=download),
            self.assertRaisesRegex(ValueError, "version does not match"),
        ):
            admin._download_and_extract_release("test/repo", tag, self.root)

    def test_first_registration_retry_restores_auxiliary_services(self):
        for mock in self._patch_deps_and_keys():
            self.enterContext(mock)
        p, ops = self.paths, self.ops
        args = {
            "images_dir": self.images_dir,
            "keys_dir": self.keys_dir,
            "deps_dir": self.deps_dir,
            "prefix": "test-fw",
            "slots": 1,
            "runner_package": self.runner_pkg,
            "token_provider": lambda slots: dict.fromkeys(slots, "dummy"),
        }
        with (
            patch.object(ops, "register_runner", side_effect=RuntimeError("expired")),
            self.assertRaisesRegex(RuntimeError, "expired"),
        ):
            admin.apply_bundle(p, ops, self.bundle, **args)
        admin.apply_bundle(p, ops, self.bundle, **args)
        for unit in (
            admin.TIMER_UNIT,
            admin.SOCKET_UNIT,
            "omnibci-fw-pool@test-fw-01.service",
        ):
            self.assertEqual(ops.unit_state(unit), "active")
            self.assertTrue(ops.unit_enabled(unit))

    def test_zero_slots_disables_stale_unit_without_registration(self):
        for mock in self._patch_deps_and_keys():
            self.enterContext(mock)
        unit = "omnibci-fw-pool@test-fw-01.service"
        self.ops.enable_unit(unit)
        admin.apply_bundle(
            self.paths,
            self.ops,
            self.bundle,
            prefix="test-fw",
            slots=0,
            images_dir=self.images_dir,
            keys_dir=self.keys_dir,
            deps_dir=self.deps_dir,
        )
        self.assertFalse(self.ops.unit_enabled(unit))
        self.assertFalse(self.ops.registered_calls)

    def test_inactive_enabled_template_instance_is_discovered(self):
        wants = self.paths.systemd_dir / "multi-user.target.wants"
        wants.mkdir(parents=True)
        for slot in ("test-fw-02", "other-fw-01", "test-fw-00", "test-fw-wrong"):
            (wants / f"omnibci-fw-pool@{slot}.service").symlink_to(
                "../omnibci-fw-pool@.service"
            )
        ops = admin.SystemOps(self.paths)
        with patch.object(ops, "list_active_units", return_value=[]):
            self.assertEqual(
                admin.managed_slots(self.paths, ops, "test-fw"), {"test-fw-02"}
            )

    def test_unit_immediately_failed_is_not_ready(self):
        ops = admin.SystemOps(self.paths)
        with (
            patch.object(subprocess, "run"),
            patch.object(ops, "unit_state", return_value="failed"),
            self.assertRaisesRegex(RuntimeError, "failed to start"),
        ):
            ops.start_unit("omnibci-fw-pool@test-fw-01.service", enable=True)

    def test_failed_atomic_exchange_leaves_installed_tree_in_place(self):
        self._install_two()
        before = admin.tree_digest(self.paths.app)
        staged = self.root / "next"
        staged.mkdir()
        with patch.object(admin.ctypes, "CDLL") as libc:
            libc.return_value.renameat2.return_value = -1
            with self.assertRaises(OSError):
                admin.swap_directory(staged, self.paths.app)
        self.assertEqual(before, admin.tree_digest(self.paths.app))
        self.assertTrue(staged.is_dir())

    def test_fresh_install_lists_all_missing_inputs_at_once(self):
        with self.assertRaises(ValueError) as ctx:
            admin.apply_bundle(
                self.paths, self.ops, self.bundle, prefix="test-fw", slots=2
            )
        msg = str(ctx.exception)
        for item in (
            "esp-idf_v6.1.1.sif",
            "ncs_v3.4.1.sif",
            "stm32-signing.pem",
            "lib/",
            "actions/",
        ):
            self.assertIn(item, msg)

    def test_full_lifecycle_scaling_upgrade_and_rollback(self):
        p1, p2 = self._patch_deps_and_keys()
        with p1, p2:
            # Fresh install with 2 slots.
            res = admin.apply_bundle(
                self.paths,
                self.ops,
                self.bundle,
                images_dir=self.images_dir,
                keys_dir=self.keys_dir,
                deps_dir=self.deps_dir,
                runner_package=self.runner_pkg,
                prefix="test-fw",
                slots=2,
                token_provider=lambda needed: {s: f"tok-{s}" for s in needed},
            )
            self.assertEqual(res["status"], "applied")
            self.assertEqual(self.ops.registered_calls, ["test-fw-01", "test-fw-02"])
            self.assertTrue((self.paths.images / ".metadata.json").is_file())
            self.assertEqual(
                admin.read_pool_toml(self.paths.pool_toml),
                {"prefix": "test-fw", "slots": 2},
            )

            # Idempotent re-run does nothing.
            re_res = admin.apply_bundle(self.paths, self.ops, self.bundle)
            self.assertEqual(re_res["status"], "unchanged")

            # Same-name image replacement refreshes metadata without changing git.
            old_meta = json.loads(self.paths.metadata.read_text(encoding="utf-8"))[
                "images"
            ]["ncs_v3.4.1.sif"]
            (self.images_dir / "ncs_v3.4.1.sif").write_bytes(b"image:ncs_v3.4.1.sif:v2")
            img_res = admin.apply_bundle(
                self.paths, self.ops, self.bundle, images_dir=self.images_dir
            )
            self.assertEqual(img_res["status"], "applied")
            new_meta = json.loads(self.paths.metadata.read_text(encoding="utf-8"))[
                "images"
            ]["ncs_v3.4.1.sif"]
            self.assertNotEqual(old_meta["sha256"], new_meta["sha256"])

            # Scale 2 -> 4 -> 4 -> 1 -> 0 -> upgrade preserves 0 -> scale back to 2.
            deps = admin.load_toml(self.paths.app / "config/dependencies.toml")
            admin.reconcile_slots(
                self.paths,
                self.ops,
                deps,
                "test-fw",
                4,
                token_provider=lambda needed: {s: f"tok-{s}" for s in needed},
            )
            self.assertEqual(
                self.ops.registered_calls,
                ["test-fw-01", "test-fw-02", "test-fw-03", "test-fw-04"],
            )
            admin.reconcile_slots(self.paths, self.ops, deps, "test-fw", 4)
            self.assertEqual(len(self.ops.registered_calls), 4)

            # Busy slot timeout prevents stopping or updating pool.toml.
            self.ops.fail_drain_slots.add("test-fw-04")
            with self.assertRaises(RuntimeError):
                admin.reconcile_slots(
                    self.paths, self.ops, deps, "test-fw", 1, wait_timeout=1.0
                )
            self.assertEqual(admin.read_pool_toml(self.paths.pool_toml)["slots"], 4)
            self.ops.fail_drain_slots.clear()

            admin.reconcile_slots(self.paths, self.ops, deps, "test-fw", 1)
            self.assertEqual(
                self.ops.unit_state("omnibci-fw-pool@test-fw-01.service"), "active"
            )
            self.assertEqual(
                self.ops.unit_state("omnibci-fw-pool@test-fw-02.service"), "inactive"
            )
            self.assertTrue(
                (self.paths.instances / "test-fw-04/.credentials").is_file()
            )

            admin.reconcile_slots(self.paths, self.ops, deps, "test-fw", 0)
            self.assertEqual(admin.read_pool_toml(self.paths.pool_toml)["slots"], 0)
            self.assertEqual(self.ops.unit_state("omnibci-fw-archive.socket"), "active")
            self.assertEqual(
                self.ops.unit_state("omnibci-fw-retention.timer"), "active"
            )

            # Cross-version upgrade preserves slots = 0 and failed doctor auto-rolls back.
            bundle_v2 = self._make_bundle("v1.0.1", "b" * 40)
            self.ops.fail_doctor_once = True
            with self.assertRaises(RuntimeError):
                admin.apply_bundle(self.paths, self.ops, bundle_v2)
            self.assertEqual(
                (self.paths.app / "VERSION").read_text(encoding="utf-8").strip(),
                "1.0.0",
            )
            self.assertEqual(admin.read_pool_toml(self.paths.pool_toml)["slots"], 0)

            up_res = admin.apply_bundle(self.paths, self.ops, bundle_v2)
            self.assertEqual(up_res["status"], "applied")
            self.assertEqual(
                (self.paths.app / "VERSION").read_text(encoding="utf-8").strip(),
                "1.0.1",
            )
            self.assertEqual(admin.read_pool_toml(self.paths.pool_toml)["slots"], 0)

            # Scale back to 2 reuses existing registrations (no new tokens required).
            admin.reconcile_slots(self.paths, self.ops, deps, "test-fw", 2)
            self.assertEqual(len(self.ops.registered_calls), 4)
            self.assertEqual(
                self.ops.unit_state("omnibci-fw-pool@test-fw-01.service"), "active"
            )
            self.assertEqual(
                self.ops.unit_state("omnibci-fw-pool@test-fw-02.service"), "active"
            )

            # Manual rollback returns to 1.0.0.
            rb = admin.rollback(self.paths, self.ops)
            self.assertEqual(rb["status"], "rolled_back")
            self.assertEqual(
                (self.paths.app / "VERSION").read_text(encoding="utf-8").strip(),
                "1.0.0",
            )

            # Prefix change is forbidden.
            with self.assertRaises(ValueError):
                admin.apply_bundle(self.paths, self.ops, self.bundle, prefix="other-fw")

            # Concurrent lock is rejected.
            fd = admin._lock_ctx(self.paths.lock_file)
            try:
                with self.assertRaises(RuntimeError):
                    admin._lock_ctx(self.paths.lock_file)
            finally:
                admin.release_lock(fd)

            # Missing registration token fails cleanly without modifying existing slots.
            with patch("sys.stdin", io.StringIO("")), self.assertRaises(ValueError):
                admin.reconcile_slots(
                    self.paths, self.ops, deps, "test-fw", 5, token_stdin=True
                )
            self.assertEqual(admin.read_pool_toml(self.paths.pool_toml)["slots"], 2)

    def test_key_rotation_permission_repair_and_rollback(self):
        with patch.object(admin, "verify_key_fingerprint"):
            self._install_two()
            p = self.paths
            old_tree = admin.tree_digest(p.dev_keys)

            # Drifted key permissions are repaired when --keys is passed.
            stm32_key = p.dev_keys / "stm32-signing.pem"
            stm32_key.chmod(0o644)
            repaired = admin.apply_bundle(
                p, self.ops, self.bundle, keys_dir=self.keys_dir
            )
            self.assertEqual(repaired["status"], "applied")
            self.assertEqual(stm32_key.stat().st_mode & 0o777, 0o440)

            # Rotating keys fails safely and restores prior keys if doctor fails.
            new_keys = self.root / "in-keys-v2"
            new_keys.mkdir()
            for part in admin.KEY_PARTS:
                (new_keys / f"{part}-signing.pem").write_bytes(
                    f"key:{part}:v2".encode()
                )
            bundle_v2 = self._make_bundle("v1.0.1", "c" * 40)
            self.ops.fail_doctor_once = True
            with self.assertRaises(RuntimeError):
                admin.apply_bundle(p, self.ops, bundle_v2, keys_dir=new_keys)
            self.assertEqual(admin.tree_digest(p.dev_keys), old_tree)

            # Successful rotation installs new keys with 0440 and manual rollback restores old keys.
            rotated = admin.apply_bundle(p, self.ops, bundle_v2, keys_dir=new_keys)
            self.assertEqual(rotated["status"], "applied")
            self.assertEqual(
                (p.dev_keys / "stm32-signing.pem").read_bytes(), b"key:stm32:v2"
            )
            self.assertEqual(
                (p.dev_keys / "stm32-signing.pem").stat().st_mode & 0o777, 0o440
            )
            self.assertTrue((p.previous / "keys/stm32-signing.pem").is_file())
            self.assertEqual((p.previous / "keys").stat().st_mode & 0o777, 0o700)
            self.assertEqual(
                (p.previous / "keys/stm32-signing.pem").stat().st_mode & 0o777, 0o600
            )

            rb = admin.rollback(p, self.ops)
            self.assertEqual(rb["status"], "rolled_back")
            self.assertEqual(admin.tree_digest(p.dev_keys), old_tree)
