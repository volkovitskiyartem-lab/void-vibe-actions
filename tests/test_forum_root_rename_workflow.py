import unittest
from pathlib import Path
import yaml


WORKFLOW = Path(__file__).parents[1] / ".github" / "workflows" / "forum-root-rename.yml"
PINNED_PRIVATE_MAIN = "bd7ea5947b60fba7725a445966175f74183ff57a"


class RenameWorkflowSafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)

    def test_manual_only_and_read_only_pr_review(self):
        triggers = self.workflow["on"]
        self.assertEqual(set(triggers), {"workflow_dispatch", "pull_request"})
        self.assertNotIn("schedule", triggers)
        self.assertNotIn("push", triggers)
        self.assertEqual(self.workflow["permissions"], {"contents": "read"})
        self.assertEqual(self.workflow["jobs"]["rename"]["concurrency"]["group"], "music-router")
        self.assertEqual(self.workflow["jobs"]["rename"]["concurrency"]["cancel-in-progress"], "false")
        self.assertIn("tests/test_forum_root_rename_workflow.py", triggers["pull_request"]["paths"])

    def test_runtime_requires_all_transfer_stops(self):
        condition = self.workflow["jobs"]["rename"]["if"]
        for guard in (
            "github.ref == 'refs/heads/main'",
            "vars.PUBLIC_RUNNER_ENABLED == 'true'",
            "vars.FORUM_MASS_ENABLED == 'false'",
            "vars.MUSIC_TRANSFER_PAUSED == 'true'",
            "vars.ROUTER_PAUSED != 'true'",
            "github.event_name == 'workflow_dispatch'",
        ):
            self.assertIn(guard, condition)
        self.assertIn("inputs.approved_digest != ''", condition)

    def test_private_checkout_is_pinned_and_non_persistent(self):
        steps = self.workflow["jobs"]["rename"]["steps"]
        private = next(s for s in steps if s.get("name") == "Checkout reviewed private rename engine")
        self.assertEqual(private["with"]["repository"], "volkovitskiyartem-lab/void-vibe-router")
        self.assertEqual(private["with"]["ref"], PINNED_PRIVATE_MAIN)
        self.assertEqual(private["with"]["persist-credentials"], "false")
        self.assertIn("${{ secrets.PRIVATE_REPO_TOKEN }}", private["with"]["token"])

    def test_private_logic_tests_run_before_telegram_session_is_loaded(self):
        steps = self.workflow["jobs"]["rename"]["steps"]
        names = [s.get("name") for s in steps]
        test_step = next(s for s in steps if s.get("name") == "Test title-only rename and routing invariance before Telegram access")
        run_step = next(s for s in steps if s.get("name") == "Run exact preview or approved title-only rename")
        self.assertIn("python -m unittest -v test_forum_root_rename", test_step["run"])
        self.assertNotIn("TG_SESSION", test_step.get("env", {}))
        self.assertLess(names.index(test_step["name"]), names.index(run_step["name"]))
        self.assertIn("--pilot ../progress/data/forum-pilot-receipts.json", run_step["run"])
        self.assertIn("--report ../progress/data/forum-root-rename-report.json", run_step["run"])

    def test_no_public_artifacts_or_write_permissions(self):
        serialized = str(self.workflow)
        self.assertNotIn("upload-artifact", serialized)
        self.assertNotIn("actions: write", serialized)
        self.assertNotIn("contents: write", serialized)
        self.assertNotIn("TG_DAILY_SESSION", serialized)
        self.assertNotIn("TG_DJ_SESSION", serialized)
        self.assertNotIn("secrets.", str(self.workflow["jobs"]["offline_review"]))

    def test_apply_requires_fresh_digest_and_private_script(self):
        steps = self.workflow["jobs"]["rename"]["steps"]
        run = next(s for s in steps if s.get("name") == "Run exact preview or approved title-only rename")
        script = run["run"]
        self.assertIn('ROOT_RENAME_MODE" == "apply"', script)
        self.assertIn("--approved", script)
        self.assertIn("python forum_root_rename.py", script)
        self.assertIn("FORUM_MASS_ENABLED", run["env"])
        self.assertIn("MUSIC_TRANSFER_PAUSED", run["env"])
        self.assertIn("ROOT_RENAME_APPROVED_DIGEST", run["env"])


if __name__ == "__main__":
    unittest.main()
