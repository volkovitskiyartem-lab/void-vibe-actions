import unittest
from pathlib import Path
import yaml

class RootRenameRunner(unittest.TestCase):
    def test_manual_exact_title_maintenance(self):
        s=Path('.github/workflows/forum-root-rename.yml').read_text();d=yaml.safe_load(s);triggers=d[True]
        self.assertEqual(set(triggers),{'workflow_dispatch','pull_request'})
        self.assertEqual(d['permissions'],{'contents':'read'})
        job=d['jobs']['rename'];gate=job['if']
        for part in ("github.event_name == 'workflow_dispatch'", "github.ref == 'refs/heads/main'", "vars.PUBLIC_RUNNER_ENABLED == 'true'", "vars.ROUTER_PAUSED != 'true'", "vars.MUSIC_TRANSFER_PAUSED == 'true'", "vars.FORUM_MASS_ENABLED == 'false'", "inputs.approved_digest != ''"):
            self.assertIn(part,gate)
        self.assertEqual(job['concurrency'],{'group':'music-router','cancel-in-progress':False})
        self.assertRegex(job['steps'][0]['with']['ref'],r'^[0-9a-f]{40}$')
        self.assertNotIn('secrets.',str(d['jobs']['offline_review']))
        self.assertNotIn('upload-artifact',s)
        self.assertNotIn('TG_DAILY_SESSION',s)
        self.assertNotIn('TG_DJ_SESSION',s)
        self.assertIn('git add -f data/forum-root-rename-report.json',s)
