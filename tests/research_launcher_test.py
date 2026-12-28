"""Exercise the role boundary with throwaway layout markers and no network."""

from io import BytesIO
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import research  # noqa: E402
import release_identity  # noqa: E402


class Launcher(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.release = Path(temp.name).resolve() / "selected"
        runtime = self.release / "finance/python/fertile_finance/runtime/research"
        runtime.mkdir(parents=True)
        for module in ("distributed", "coverage", "paper_replay", "benchmark"):
            (runtime / (module + ".py")).touch()
        self.current = self.release.parent / "current"
        self.current.symlink_to(self.release, target_is_directory=True)
        self.prefix = ["--release", str(self.current)]
        self.config = "FINANCE_RESEARCH_DRIVE_CONFIG"
        env = patch.dict(
            os.environ,
            {
                self.config: "private",
                "PYTHONPATH": "ignored",
                "HTTP_PROXY": "ignored",
                "FINANCE_STRATEGY_BIN": "ignored",
                "FERTILE_DATA_ROOT": "ignored",
                "WEB_OPENAI_CALENDAR_KEY_FILE": "ignored",
                "WEB_OPENAI_CALENDAR_MODEL": "ignored",
                "WEB_OPENAI_CALENDAR_RESERVE_MICROUSD": "ignored",
                "WEB_ADMIN_TOKEN": "ignored",
                "WEB_RESEARCH_LIBRARY_FILE": "ignored",
                "OTHER_CONFIG": "ignored",
            },
            clear=True,
        )
        env.start()
        self.addCleanup(env.stop)

    def packaged(self, *args):
        argv, env = research.command([*self.prefix, *args])
        self.assertFalse({"PYTHONPATH", "HTTP_PROXY", "OTHER_CONFIG"} & env.keys())
        self.assertNotIn("ignored", env.values())
        self.assertNotIn(str(self.current), " ".join(argv))
        return argv, env

    def test_deployment_inventory_covers_the_actual_worker_packages(self):
        library = ROOT / "finance/python"
        sys.path.insert(0, str(library))
        self.addCleanup(sys.path.pop, 0)
        from fertile_finance.runtime.research import package

        sources = library / "fertile_finance"
        self.assertEqual(
            Path(package.__file__), sources / "runtime/research/package.py"
        )
        self.assertEqual(set(package.CATEGORIES), research.TEMPLATES)
        required = {
            package.DAILY_ENTRY,
            package.EVENT_ENTRY,
            package.SEARCH,
            "runtime/research/package.py",
            "runtime/research/exchange.py",
            "runtime/research/node.py",
        }
        for template in (package.TEMPLATE, *sorted(research.TEMPLATES)):
            daily = template == package.TEMPLATE
            modules = package.WORKER_MODULES if daily else package.EVENT_MODULES
            with (
                self.subTest(template=template),
                ZipFile(BytesIO(package.worker_package(template))) as archive,
            ):
                actual = {
                    name.removeprefix("fertile_finance/")
                    for name in archive.namelist()
                    if name != "__main__.py" and not name.endswith("/__init__.py")
                }
                self.assertEqual(actual, set(modules))
                if not daily:
                    self.assertIn("domain/event_returns.py", actual)
                for path in actual:
                    self.assertEqual(
                        archive.read("fertile_finance/" + path),
                        (sources / path).read_bytes(),
                    )
                required.update(actual)
        self.assertLessEqual(required, set(release_identity.RESEARCH_MODULES))
        for name in required:
            self.assertTrue((sources / name).is_file(), name)
        for name in (package.SEARCH, package.DAILY_ENTRY, package.EVENT_ENTRY):
            self.assertEqual(package.checked_source(name), (sources / name).read_bytes())

    def test_registry_is_local_and_explicit(self):
        root = str(self.release.parent / "inbox")
        args, env = self.packaged("list", root)
        self.assertEqual(args, [str(self.release / "bin/finance-api"), "research", "list", root])
        self.assertNotIn(self.config, env)
        for op in ("preview", "register", "control"):
            with self.assertRaises(ValueError):
                self.packaged(op, root)
        for op in ("list", "preview", "register", "control"):
            with self.assertRaises(ValueError):
                research.command([op, root])
            with self.assertRaises(ValueError):
                self.packaged(op, "relative")
        for args in (["--release", ".", "demo"], ["sync"], ["coverage", "match"]):
            with self.assertRaises(ValueError):
                research.command(args)

    def test_peer_can_use_the_pinned_source_without_a_package_or_gateway(self):
        with patch.object(
            research, "__file__", str(self.release / "scripts/research.py")
        ):
            for op in (
                "worker",
                "inspect",
                "demo",
                "measure",
                "qualify",
                "example",
                "weekly",
            ):
                args, env = research.command([op, "--help"])
                self.assertEqual(args[:4], [sys.executable, "-I", "-B", "-c"])
                self.assertEqual(
                    args[-3:],
                    ["fertile_finance.runtime.research.distributed", op, "--help"],
                )
                self.assertNotIn("FINANCE_STRATEGY_BIN", env)

    def test_transport_and_offline_evidence_are_disjoint(self):
        for op in ("worker", "sync", "inspect"):
            self.assertEqual(
                self.packaged(op, "--root", "state")[1][self.config], "private"
            )
            for flag in ("--fixture=store", "--drive-config=explicit"):
                args, env = self.packaged(op, "--root", "state", flag)
                self.assertNotIn(self.config, env)
                self.assertEqual(args[0], str(self.release / "runtime/venv/bin/python"))
        for op in (
            ["paper", "drill"],
            ["paper", "drill", "--help"],
            ["coverage", "check", "--previous", "a", "--previous=b"],
            ["weekly", "--paper", "a", "--paper=b"],
            ["demo"],
            ["qualify"],
        ):
            _, env = self.packaged(*op)
            self.assertNotIn(self.config, env)
            self.assertNotIn("FINANCE_STRATEGY_BIN", env)
        _, env = self.packaged("coverage", "match", "--proof", "binding")
        self.assertNotIn(self.config, env)
        self.assertEqual(
            env["FINANCE_STRATEGY_BIN"], str(self.release / "bin/finance-strategy")
        )

    def test_restricted_examples_and_opt_in_local_evidence_commands(self):
        for template in (
            "prediction-audit-v1",
            "drawdown-audit-v1",
            "expiry-pricing-v1",
            "intraday-direction-v1",
            "event-surprise-v1",
            "decision-window-v1",
            "news-window-v1",
        ):
            argv, env = self.packaged("example", "--template", template)
            self.assertEqual(argv[-3:], ["example", "--template", template])
            self.assertNotIn(self.config, env)
        sha = "b" * 64
        for op, options in (
            ("macro-input", {
                "spec": "/spec", "tape": "/tape", "config": "/catalog",
                "output": "/records", "checkpoint": sha, "tape-sha256": sha,
            }),
            ("review-input", {"spec": "/spec", "records": "/records", "input-sha256": sha}),
            ("project", {
                "spec": "/spec", "records": "/records", "approval": "/approval",
                "source": "/dev-vault", "holdout-source": "/final-vault",
            }),
            ("factors", {"root": "/research"}),
            ("factors", {"root": "/research", "head": sha}),
            ("factors", {"root": "/research", "data-root": "/read", "approval": "/approved"}),
        ):
            args = [op, *(f"--{k}={v}" for k, v in options.items())]
            with self.subTest(operation=op):
                argv, env = self.packaged(*args)
                self.assertEqual(argv[0], str(self.release / "runtime/venv/bin/python"))
                self.assertIn(str(self.release / "finance/python"), argv)
                self.assertEqual(argv[-len(args):], args)
                self.assertNotIn(self.config, env)
                self.assertNotIn("FINANCE_STRATEGY_BIN", env)
                with self.assertRaises(ValueError):
                    research.command(args)
                for extra in ("--drive-config=/untrusted", "--fixture=/untrusted", args[1]):
                    with self.assertRaises(ValueError):
                        self.packaged(*args, extra)

    def test_local_evidence_rejects_duplicate_or_ambiguous_access(self):
        for args in (
            ["example", "--template=arbitrary"],
            ["example", "--template=event-surprise-v1", "--template=news-window-v1"],
            ["example", "--templ=event-surprise-v1"],
            ["project", "--spec=/partial"],
            ["review-input", "--spec=/doc", "--records=/r", "--input-sha256=bad"],
            ["factors", "--root=/db", "--head=untrusted"],
            ["factors", "--root=/db", "--data-root=/read"],
            ["factors", "--root=/db", "--approval=/approval"],
            ["factors", "--root=/db", "--data-root=/read", "--approval=/a", "--head=" + "a" * 64],
            ["factors", "--root=relative"],
            ["factors", "--root=/catalog/../other"],
        ):
            with self.subTest(operation=args[0]), self.assertRaises(ValueError):
                self.packaged(*args)

    def test_benchmark_uses_the_frozen_synthetic_budget_without_transport(self):
        for flags in ([], ["--details"]):
            argv, env = self.packaged("benchmark", *flags)
            self.assertNotIn(self.config, env)
            self.assertNotIn("FINANCE_STRATEGY_BIN", env)
            self.assertEqual(
                argv[6:], ["fertile_finance.runtime.research.benchmark", *flags]
            )
        for flags in (["--budget", "42"], ["--fixture=test"], ["--det"], ["--grant=x"]):
            with self.assertRaises(ValueError):
                self.packaged("benchmark", *flags)

    def test_paper_compare_requires_a_private_standalone_mirror(self):
        # Keep this evidence outside checkouts even when TMPDIR is in one.
        outside = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(outside.cleanup)
        mirror = Path(outside.name).resolve() / "mirror"
        mirror.mkdir(mode=0o700)
        (mirror / "private-strategies").mkdir(mode=0o700)
        select = ["--mirror", str(mirror)]
        op = ["paper", "compare", "--grant", "approved"]
        args, env = self.packaged(*select, *op)
        self.assertEqual(env["FERTILE_DATA_ROOT"], str(mirror))
        self.assertEqual(
            env["FINANCE_STRATEGY_BIN"], str(self.release / "bin/finance-strategy")
        )
        self.assertNotIn(self.config, env)
        self.assertNotIn(str(mirror), args)
        self.assertEqual(args[-3:], op[1:])
        with self.assertRaises(ValueError):
            research.command([*select, *op])
        link = mirror.parent / "link"
        link.symlink_to(mirror, target_is_directory=True)
        for bad in (
            op,
            [*select, "paper", "drill"],
            [*select, "coverage", "match"],
            ["--mirror", str(link), *op],
            ["--mirror", "relative", *op],
        ):
            with self.assertRaises(ValueError):
                self.packaged(*bad)
        mirror.chmod(0o755)
        with self.assertRaises(ValueError):
            self.packaged(*select, *op)
        mirror.chmod(0o700)
        tracked = mirror.parent / "checkout"
        tracked.mkdir(mode=0o700)
        (tracked / ".git").write_text("gitdir: synthetic")
        tracked_mirror = tracked / "mirror"
        tracked_mirror.mkdir(mode=0o700)
        (tracked_mirror / "private-strategies").mkdir(mode=0o700)
        with self.assertRaises(ValueError):
            self.packaged("--mirror", str(tracked_mirror), *op)
        (mirror / "unrelated").touch()
        with self.assertRaises(ValueError):
            self.packaged(*select, *op)

    def test_transport_selection_is_local_explicit_and_scoped(self):
        binary = self.release / "rclone"
        binary.touch(mode=0o700)
        with patch.dict(os.environ, {"PATH": "not-forwarded"}):
            for op in ("worker", "sync", "inspect"):
                argv, env = self.packaged("--rclone", str(binary), op)
                self.assertEqual(env["PATH"], str(self.release))
                self.assertNotIn(str(binary), argv)
                self.assertEqual(self.packaged(op)[1]["PATH"], os.defpath)
            for tail in (["demo"], ["paper", "drill"], ["worker", "--fixture=x"]):
                with self.assertRaises(ValueError):
                    self.packaged("--rclone", str(binary), *tail)
            other = self.release / "other"
            other.touch(mode=0o700)
            unsafe = self.release / "dir:other" / "rclone"
            unsafe.parent.mkdir()
            unsafe.touch(mode=0o700)
            for invalid in (other, unsafe, Path("rclone"), self.release):
                with self.assertRaises(ValueError):
                    self.packaged("--rclone", str(invalid), "inspect")
            binary.chmod(0o600)
            with self.assertRaises(ValueError):
                self.packaged("--rclone", str(binary), "worker")

    def test_local_device_restrictions_are_preserved_for_acceleration_only(self):
        masks = {
            "CUDA_VISIBLE_DEVICES": "",
            "NVIDIA_VISIBLE_DEVICES": "none",
            "CUDA_DEVICE_ORDER": "PCI_BUS_ID",
        }
        with patch.dict(os.environ, {**masks, "CUDA_HOME": "ignored"}):
            for op in ("worker", "qualify"):
                env = self.packaged(op)[1]
                self.assertEqual({name: env[name] for name in masks}, masks)
            for args in (
                ["worker", "--fixture=local"],
                ["sync"],
                ["inspect"],
                ["demo"],
                ["benchmark"],
            ):
                self.assertFalse(masks.keys() & self.packaged(*args)[1].keys())

    def test_no_role_confusion_or_abbreviated_protected_inputs(self):
        for tail in (
            ["live"],
            ["paper", "start"],
            ["coverage", "publish"],
            ["coverage", "pull"],
            ["worker", "--registry", "other"],
            ["sync", "--fixture", "stage", "--paper=record"],
            ["worker", "--fixture", "stage", "--grant", "other"],
            ["worker", "--fix", "stage", "--proof", "other"],
            ["worker", "--fixture=stage", "--sour=other"],
            ["worker", "--fixture=stage", "--source=/private"],
            ["sync", "--fixture=stage", "--source=/private"],
            ["worker", "--fixture=stage", "--drive-config=other"],
            ["worker", "--root=state", "--root", "other"],
            ["worker", "--root", "--fixture", "stage"],
            ["inspect", "--brief=false"],
            ["example", "--", "-c"],
            ["paper", "compare", "--drive-config=other"],
        ):
            with self.subTest(operation=tail[0]), self.assertRaises(ValueError):
                self.packaged(*tail)

    def test_invalid_scalar_values_are_never_echoed_by_the_runtime_parser(self):
        for op, flag in (
            ("inspect", "request"),
            ("worker", "steps"),
            ("example", "expires-at"),
            ("weekly", "cadence"),
            ("weekly", "start"),
            ("weekly", "end"),
        ):
            value = "untrusted-argument"
            with self.subTest(field=flag):
                for tail in ([f"--{flag}", value], [f"--{flag}={value}"]):
                    with self.assertRaises(ValueError):
                        self.packaged(op, *tail)
        _, env = self.packaged("inspect", "--request", "b" * 64)
        self.assertEqual(env[self.config], "private")
        self.packaged("example", f"--expires-at={2**40}")
        for op, tail in (
            ("inspect", ["--request=" + value]),
            ("worker", ["--steps", value]),
        ):
            result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    ROOT / "scripts/research.py",
                    op,
                    "--root",
                    self.release,
                    "--fixture",
                    self.release.parent,
                    *tail,
                ],
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 2)
            self.assertFalse(result.stdout)
            self.assertNotIn(value.encode(), result.stderr)

    def test_invalid_roles_do_not_echo_values(self):
        out = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                ROOT / "scripts/research.py",
                "invalid-role",
                "untrusted-value",
            ],
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(out.returncode, 2)
        self.assertFalse(out.stdout)
        self.assertNotIn(b"untrusted-value", out.stderr)

    def test_unified_agent_sdk_and_migration_rehearsal_cli_boundaries(self):
        runtime = self.release / "finance/python/fertile_finance/runtime/research"
        (runtime / "agent_sdk.py").touch()
        data_layer = self.release / "finance/python/fertile_finance/data_layer"
        data_layer.mkdir(parents=True, exist_ok=True)
        (data_layer / "drive_library_migration.py").touch()

        ws = str(self.release.parent / "agent-ws")
        plan_file = str(self.release.parent / "plan.json")
        for sub, extra in (
            ("catalog", ["--category", "market_data", "--limit", "10"]),
            ("coverage", ["--category", "market_data"]),
            ("resolve", ["--kind", "dataset_bars", "--id", "eq", "--version", "1"]),
            ("sample", ["--kind", "dataset_bars", "--id", "eq", "--as-of-ns", "1700000000000000000"]),
            ("factors", ["--review-state", "candidate"]),
            ("lineage", ["--ref", "fertile://dataset_bars/eq@1#sha256:" + "a" * 64]),
            ("capacity", []),
            ("template", ["--task-type", "factor_mining"]),
            ("template", ["--task-type", "factor_mining", "--clock", "recorded",
                          "--decision-delay-ns", "59999999999"]),
            ("sample", ["--version", "1.0.0", "--clock", "public", "--as-of-ns", "1000"]),
            ("estimate", ["--plan-file", plan_file]),
            ("validate", ["--plan-file", plan_file]),
            ("submit", ["--plan-file", plan_file, "--mode", "publish"]),
            ("track", ["--limit", "5"]),
            ("pause", ["--plan", "a" * 64]),
            ("cancel", ["--plan", "a" * 64]),
            ("results", ["--plan", "a" * 64]),
            ("reuse", ["--upstream", "ref1", "--next-task", "factor_combination_search"]),
        ):
            with self.subTest(agent_subcommand=sub):
                argv, env = self.packaged("--workspace", ws, sub, *extra)
                self.assertNotIn(self.config, env)
                self.assertIn("fertile_finance.runtime.research.agent_sdk", argv)
                self.assertEqual(argv[7:10], ["--workspace", ws, sub])
                # Also accept `--workspace` placed after the subcommand name!
                argv_after, _ = self.packaged(sub, "--workspace", ws, *extra)
                self.assertEqual(argv_after, argv)

        mig_argv, mig_env = self.packaged(
            "rehearse-migration",
            "--source-root",
            ws,
            "--dry-run",
        )
        self.assertNotIn(self.config, mig_env)
        self.assertIn("fertile_finance.data_layer.drive_library_migration", mig_argv)

        for bad in (
            ["--workspace", "relative", "catalog"],
            ["--workspace", "/tmp/../escape", "catalog"],
            ["--workspace", ws, "--role", "superuser", "catalog"],
            ["--workspace", ws, "template", "--task-type", "arbitrary"],
            ["--workspace", ws, "sample", "--clock", "system"],
            ["--workspace", ws, "template", "--clock", "public", "--clock=recorded"],
            ["--workspace", ws, "template", "--decision-delay-ns", "60000000000"],
            ["--workspace", ws, "template", "--decision-delay-ns", "0.1"],
            ["--workspace", ws, "sample", "--decision-delay-ns", "1"],
            ["rehearse-migration", "--source-root", "relative", "--dry-run"],
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.packaged(*bad)


class BrowserDiagnostics(unittest.TestCase):
    def test_only_fixed_stage_codes_survive_exit_timeout_and_missing_handshake(self):
        with patch.object(sys, "path", [str(ROOT / "tests"), *sys.path]):
            import research_acceptance as acceptance

        private = b"untrusted payload and stack"
        failed = subprocess.CompletedProcess(
            [], 1, stdout=b"login\nprediction-row\n" + private, stderr=private
        )
        timeout = subprocess.TimeoutExpired(
            ["node"], 150, output=b"history-filter\n" + private, stderr=private
        )
        missing = subprocess.CompletedProcess([], 0, stdout=private, stderr=private)
        for outcome, native, stage in (
            (failed, False, "prediction-row"),
            (failed, True, "prediction-row"),
            (timeout, True, "history-filter"),
            (missing, True, "startup"),
        ):
            with (
                self.subTest(native=native, stage=stage),
                patch.object(acceptance.shutil, "which", return_value="browser"),
                patch.object(subprocess, "run", side_effect=[outcome]) as launch,
                self.assertRaises(acceptance.BrowserFailure) as error,
            ):
                acceptance.browser_step(
                    ROOT,
                    SimpleNamespace(origin="http://127.0.0.1:1"),
                    "synthetic-token",
                    change_permission=self.fail if native else None,
                    card={"study_ready": True},
                )
            case = "native" if native else "projection"
            self.assertEqual(
                str(error.exception), f"isolated {case} browser history failed at {stage}"
            )
            self.assertEqual(launch.call_args.kwargs["stderr"], subprocess.DEVNULL)
            self.assertEqual(launch.call_args.kwargs["timeout"], 150)


if __name__ == "__main__":
    unittest.main()
