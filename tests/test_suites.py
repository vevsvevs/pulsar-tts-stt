"""Contract between the diff selector and the commands that consume its plan."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import run_suites as runner
import test_plan as plan


class Routing(unittest.TestCase):
    def commands(self, *groups, arch="amd64", cached=True):
        with patch.object(runner, "run") as run, patch.object(Path, "is_file", return_value=cached):
            runner.checks("verified", plan.expand(set(groups)), arch)
        result = {call.args[0]: call for call in run.call_args_list}
        self.assertEqual(len(result), run.call_count, "repeated check")
        return result

    def test_isolated_changes(self):
        for path, groups in {
            "runtime/settings.html": {"ui"}, "runtime/monitor.py": {"monitor"},
            "runtime/scene_store.py": {"agent"}, "runtime/replacements.py": {"recognition"},
            "runtime/gigaam.py": {"stt"}, "runtime/graph_cache.py": {"lifecycle"},
            "runtime/frontend_pipeline.py": {"frontend"},
            "runtime/missing.py": {"all"}, "docs/haos.md": set()
        }.items():
            with self.subTest(path=path):
                self.assertEqual(plan.selection(path, b"old", b"new"), groups)
        for group in ("ui", "monitor"):
            commands = self.commands(group)
            self.assertIn("Mobile and desktop layout", commands)
            self.assertFalse(any("scripts/test-" in str(c) or "lite/test.sh" in str(c)
                                 for c in commands.values()))
        self.assertIn("GigaEdge (agent)", self.commands("agent"))
        self.assertNotIn("GigaAM (full)", self.commands("agent"))

    def test_stt_fixture_fallback_and_no_voice_matrix(self):
        quick = self.commands("recognition")
        self.assertEqual(quick["GigaAM (quick)"].kwargs, dict(STT_SUITE="quick", STT_EXTRA_TTS="false"))
        self.assertFalse(any("lite/test.sh" in str(c) for c in quick.values()))
        cold = self.commands("stt", "recognition", cached=False)
        self.assertIn("GigaAM (full)", cold)
        self.assertNotIn("GigaAM (quick)", cold)
        self.assertEqual(cold["Prepare two offline STT fixtures"].args[-1], "samples")
        self.assertFalse(any("GigaEdge" in name for name in cold))

    def test_voice_and_retention_dependencies(self):
        edge = self.commands("edge")
        self.assertIn("Alisa reference levels", edge)
        self.assertIn("GigaEdge (edge)", edge)
        self.assertNotIn("GigaAM (quick)", edge)
        both = self.commands("frontend", "edge")
        self.assertIn("Alisa and text representations", both)
        self.assertNotIn("Alisa reference levels", both)
        self.assertIn("GigaEdge (edge,frontend)", both)
        self.assertIn("--tts-only", self.commands("lifecycle")["process_retention_native"].args)
        shared = self.commands(*plan.SHARED)
        self.assertNotIn("process_retention_native", shared)
        self.assertEqual(shared["GigaAM (quick)"].kwargs["STT_EXTRA_TTS"], "true")
        self.assertNotIn("Alisa and text representations", shared)

    def test_all_exercises_every_unit_once_and_only_two_boot_targets(self):
        for arch in ("amd64", "arm64"):
            checks = self.commands("all", arch=arch, cached=False)
            self.assertTrue(runner.UNIT.keys() <= checks.keys())
            self.assertIn("GigaAM (full)", checks)
            self.assertIn("startup_native", checks)
            self.assertEqual(sum("scripts/boot.sh" in c.args for c in checks.values()), 2)
            self.assertEqual(checks["Offline restart (Supervisor Dev)"].args[-2:], ("pulsar-dev:check", "dev"))
            native, = (c for c in checks.values() if "scripts/test-gigaedge.sh" in c.args)
            self.assertEqual("cpu" in native.args[-1].split(","), arch == "amd64")
        with self.assertRaises(ValueError):
            plan.expand({"sttt"})

    def test_package_drift_and_fail_closed(self):
        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ, IMAGE="ci", VERSION="1",
                ARCH="amd64", MODE="full", SUITES="agent", MODEL_IMAGE="old",
                GITHUB_STEP_SUMMARY=work+"/log"), patch.object(runner, "checks", side_effect=RuntimeError) as checks:
            for new, groups in [(b"original", {"agent"}), (b"changed", plan.expand({"all"}))]:
                with patch.object(runner, "inventory", side_effect=[new, b"original"]):
                    with self.assertRaises(RuntimeError):
                        runner.execute()
                    checks.assert_called_with("ci:1", groups, "amd64")


if __name__ == "__main__":
    unittest.main()
