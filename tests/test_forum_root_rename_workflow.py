import unittest
from pathlib import Path
import yaml


WORKFLOW = Path(__file__).parents[1] / ".github" / "workflows" / "forum-root-rename.yml"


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
        self.assertEqual(self.workflow["concurrency"]["group"], "music-router")
        self.assertEqual(self.workflow["concurrency"]["cancel-in-progress"], "false")

    def test_runtime_requires_all_transfer_stops(self):
        condition = self.workflow["jobs"]["rename"]["if"]
        for guard in (
            "github.ref == 'refs/heads/main'",
            "vars.PUBLIC_RUNNER_ENABLED == 'true'",
            "vars.FORUM_MASS_ENABLED == 'false'",
            "vars.MUSIC_TRANSFER_PAUSED == 'true'",
            "vars.ROUTER_PAUSED != 'true'",
        ):
            self.assertIn(guard, condition)
        self.assertIn("github.event_name == 'workflow_dispatch'", condition)

    def test_private_checkout_is_pinned_and_non_persistent(self):
        steps = self.workflow["jobs"]["rename"]["steps"]
        private = next(s for s in steps if s.get("name") == "Checkout reviewed private rename engine")
        self.assertEqual(private["with"]["repository"], "volkovitskiyartem-lab/void-vibe-router")
        self.assertEqual(private["with"]["ref"], "bd7ea5947b60fba7725a445966175f74183ff57a")
        self.assertEqual(private["with"]["persist-credentials"], "false")
        self.assertIn("${{ secrets.PRIVATE_REPO_TOKEN }}", private["with"]["token"])

    def test_no_public_artifacts_or_write_permissions(self):
        serialized = str(self.workflow)
        self.assertNotIn("upload-artifact", serialized)
        self.assertNotIn("actions: write", serialized)
        self.assertNotIn("contents: write", serialized)

    def test_apply_requires_fresh_digest_and_private_script(self):
        steps = self.workflow["jobs"]["rename"]["steps"]
        run = next(s for s in steps if s.get("name") == "Run exact preview or approved title-only rename")
        script = run["run"]
        self.assertIn('ROOT_RENAME_MODE" == "apply"', script)
        self.assertIn("--approved", script)
        self.assertIn("app/forum_root_rename.py", script)
        self.assertIn("FORUM_MASS_ENABLED", run["env"])
        self.assertIn("MUSIC_TRANSFER_PAUSED", run["env"])


if __name__ == "__main__":
    unittest.main()
