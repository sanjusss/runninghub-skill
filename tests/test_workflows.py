"""GitHub Actions 安全约束的静态回归测试。"""
from pathlib import Path
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


class WorkflowSafetyTests(unittest.TestCase):
    def test_model_update_uses_default_branch_and_has_timeout(self):
        workflow = yaml.safe_load(
            (WORKFLOWS / "update-models.yml").read_text(encoding="utf-8"))
        job = workflow["jobs"]["update"]
        self.assertEqual(job["timeout-minutes"], 30)
        checkout = job["steps"][0]["with"]
        self.assertEqual(checkout["ref"], "${{ github.event.repository.default_branch }}")

    def test_model_update_large_removal_requires_explicit_input(self):
        text = (WORKFLOWS / "update-models.yml").read_text(encoding="utf-8")
        self.assertIn("allow_large_removal:", text)
        self.assertIn("inputs.allow_large_removal && '--allow-large-removal'", text)

    def test_basemodel_issue_is_updated_and_closed(self):
        workflow = yaml.safe_load(
            (WORKFLOWS / "check-basemodels.yml").read_text(encoding="utf-8"))
        self.assertEqual(workflow["permissions"]["contents"], "read")
        self.assertEqual(workflow["concurrency"]["group"], "check-basemodels")
        text = (WORKFLOWS / "check-basemodels.yml").read_text(encoding="utf-8")
        self.assertIn("gh issue edit", text)
        self.assertIn("gh issue close", text)
        self.assertIn("host mismatch", text)

    def test_pull_request_runs_offline_tests(self):
        text = (WORKFLOWS / "test.yml").read_text(encoding="utf-8")
        self.assertIn("pull_request:", text)
        self.assertIn("python3 -m unittest discover -s tests -v", text)
        self.assertIn("validate_registry(registry)", text)
        self.assertIn("validate_basemodel_map(basemodel_map)", text)


if __name__ == "__main__":
    unittest.main()
