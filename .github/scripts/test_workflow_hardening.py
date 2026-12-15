"""Static release workflow checks: python -m unittest discover -s .github/scripts."""
from __future__ import annotations

import re
import unittest
from pathlib import Path


WORKFLOWS = Path(__file__).resolve().parents[1] / "workflows"
RELEASE_WORKFLOWS = ("publish.yml", "release-please.yml", "promote.yml", "pr-title-lint.yml")


class WorkflowHardeningTests(unittest.TestCase):
    def _uses_lines(self, workflow_name: str) -> list[str]:
        path = WORKFLOWS / workflow_name
        self.assertTrue(path.is_file(), f"Missing workflow: {workflow_name}")
        text = path.read_text(encoding="utf-8")
        self.assertNotIn("\t", text, f"Tab indentation found in {workflow_name}")
        lines = []
        for raw in text.splitlines():
            m = re.match(r"^\s*(?:-\s*)?(uses:\s*\S.*)$", raw)
            if m:
                lines.append(m.group(1))
        return lines

    def test_release_workflows_pin_every_external_action_to_full_sha(self):
        pinned = re.compile(
            r"^uses:\s+[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40}\s+#\s*v\S*$"
        )
        for name in RELEASE_WORKFLOWS:
            uses_lines = self._uses_lines(name)
            self.assertTrue(uses_lines, f"Expected external action references in {name}")
            for line in uses_lines:
                if re.match(r"^uses:\s*\./", line):
                    continue
                with self.subTest(workflow=name, line=line):
                    self.assertRegex(line, pinned)

    def test_publish_keeps_repository_dispatch_and_validate_tag(self):
        text = (WORKFLOWS / "publish.yml").read_text(encoding="utf-8")
        self.assertIn("repository_dispatch:", text)
        self.assertIn("release_guard.py validate-tag", text)

    def test_all_local_uses_paths_exist(self):
        repo_root = WORKFLOWS.parents[1]
        for wf in sorted(WORKFLOWS.glob("*.yml")):
            for line in wf.read_text(encoding="utf-8").splitlines():
                m = re.match(r"^\s*(?:-\s*)?uses:\s*(\./\S+)", line)
                if m:
                    target = repo_root / m.group(1)
                    self.assertTrue(target.exists(), f"{wf.name}: missing local action {m.group(1)}")


if __name__ == "__main__":
    unittest.main()
