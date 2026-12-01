import io
import json
import os
import shutil
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import rsi
from rsi_agents.batch import _read_tasks
from rsi_docker import DockerBackend
from rsi_sandbox_runs import _stage_verifier
from rsi_tasks import save_task
from rsi_workspaces import edit_workspace, remove_workspace


class TaskBatchTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.project = Path(temporary.name).resolve()
        project_patch = patch.object(rsi, "PROJECT", self.project)
        project_patch.start()
        self.addCleanup(project_patch.stop)
        source = self.project / "source"
        source.mkdir()
        (source / "value.txt").write_text("42", encoding="utf-8")
        self.cli("workspace", "add", "shared", str(source))
        self.script = self.project / "verifier.py"
        for name, value in (("first", 1), ("second", 0.5)):
            self.make_verifier(value)
            self.cli("verifier", "add", name, str(self.script))
            self.cli("task", "add", name, "--workspace", "shared", "--verifier", name, "--prompt", name)

    def make_verifier(self, value):
        self.script.write_text(
            "import json, sys\nfrom pathlib import Path\n"
            "assert (Path(sys.argv[1]) / 'value.txt').read_text() == '42'\n"
            f"Path('score.json').write_text(json.dumps({{'score': {value}}}))\n", encoding="utf-8")

    def cli(self, *arguments):
        output = io.StringIO()
        with patch.object(sys, "argv", ["rsi.py", *arguments]), redirect_stdout(output):
            rsi.main()
        return output.getvalue().strip()

    def test_registry_and_selection(self):
        manifest = self.project / "selection.json"
        manifest.write_text('["SECOND", "first"]', encoding="utf-8-sig")
        self.assertEqual([t["verifier"] for t in _read_tasks(manifest, self.project)], ["second", "first"])
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            _read_tasks(["first", "FIRST"], self.project)
        with self.assertRaisesRegex(ValueError, "Unknown"):
            _read_tasks(["first", "unknown"], self.project)
        self.cli("task", "edit", "first", "--name", "renamed", "--prompt", "updated", "--verifier", "second")
        self.assertEqual(_read_tasks(["renamed"], self.project)[0],
                         dict(name="renamed", prompt="updated", workspace="shared", verifier="second"))
        self.assertEqual(json.loads(self.cli("workspace", "list", "--json"))[0]["tasks"], ["renamed", "second"])

    def test_invalid_edit_preserves_bindings(self):
        with self.assertRaisesRegex(ValueError, "Verifier is not registered"):
            save_task(self.project, "first", edit=True, new_name="changed", verifier="missing")
        self.assertEqual(_read_tasks(["first"], self.project)[0]["verifier"], "first")
        with self.assertRaisesRegex(ValueError, "first, second"):
            edit_workspace(self.project, "shared", new_name="renamed")
        with self.assertRaisesRegex(ValueError, "first, second"):
            remove_workspace(self.project, "shared")

    def test_historical_batch_uses_recorded_verifier(self):
        entry = {"id": "historic", "workspace_name": "shared", "verifier": "first"}
        self.cli("task", "edit", "first", "--verifier", "second")
        metadata = _stage_verifier(self.project, entry, self.project / "staged", None, self.project)
        self.assertEqual(metadata["name"], "first")
        self.assertIn("'score': 1", (self.project / "staged" / "verifier.py").read_text())

    @unittest.skipUnless(os.environ.get("RSI_TEST_DOCKER") == "1", "set RSI_TEST_DOCKER=1 to run Docker integration")
    def test_docker_batch_keeps_original_task_and_grader(self):
        source = Path(rsi.__file__).resolve().parent
        for directory in ("docker", "rsi_agents"):
            shutil.copytree(source / directory, self.project / directory)
        shutil.copy2(source / "rsi_workspaces.py", self.project)
        reply = ({"role": "assistant", "content": "Done."}, {"total_tokens": 1})
        with patch.object(DockerBackend, "request_model", return_value=reply) as model:
            index = Path(self.cli("run-batch", "--tasks", "second", "first", "--no-live"))
        self.assertEqual(model.call_count, 2)
        entries = json.loads(index.read_text(encoding="utf-8"))["tasks"]
        self.assertEqual([e["id"] for e in entries], ["second", "first"])
        self.assertNotEqual(entries[0]["workspace"], entries[1]["workspace"])
        self.cli("task", "edit", "first", "--verifier", "second", "--prompt", "new prompt")
        self.make_verifier(0)
        self.cli("verifier", "update", "first", str(self.script))
        report = Path(self.cli("verify", "--batch", str(index)))
        results = json.loads(report.read_text(encoding="utf-8"))["tasks"]
        self.assertEqual([e["score"] for e in results], [0.5, 1])
        self.assertEqual([e["verifier"]["revision"] for e in results], [e["verifier_revision"] for e in entries])
