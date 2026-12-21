"""Exercise the actual clock scripts with a virtual UTC clock and no network."""
import json
import os
from pathlib import Path
import subprocess
import unittest

import yaml


class MusicClock(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        text = (Path(__file__).resolve().parents[1] / ".github/workflows/music-clock.yml").read_text()
        cls.text = text
        cls.workflow = yaml.load(text, Loader=yaml.BaseLoader)
        cls.jobs = cls.workflow["jobs"]

    def shell(self, script, now, **env):
        mock = """
        date() { if [[ "$1" == +%s ]]; then echo "$NOW"; else :; fi; }
        sleep() { NOW=$((NOW + $1)); }
        """
        return subprocess.run(["bash", "-c", mock + script.replace('>> "$GITHUB_OUTPUT"', '>&1')], capture_output=True, text=True,
                              env=dict(os.environ, NOW=str(now), **env),
                              timeout=3)

    def plan(self, now, arm="true"):
        p = self.shell(self.jobs["plan"]["steps"][0]["run"], now, ARM=arm)
        self.assertEqual(p.returncode, 0, p.stderr)
        return dict(line.split("=", 1) for line in p.stdout.splitlines())

    def test_cross_midnight_and_late_plan(self):
        for now in (86400 - 1, 86400 + 1379, 86400 + 1380, 86400 + 1381, 1777777777):
            p = self.plan(now)
            first = int(p["due"])
            self.assertTrue(now < first <= now + 14400)
            self.assertEqual(first % 14400, 1380)
            delays = [int(v) for v in p["waits"].split(",") if v]
            self.assertTrue(0 <= first - now - 60 * sum(delays) < 480)
            self.assertEqual(json.loads(p["timers"]), [1, 240, 480, 720, 960, 1200])

    def test_alignment_order_and_permissions(self):
        self.assertEqual(self.workflow["permissions"], {})
        self.assertEqual(set(self.workflow["on"]), {"schedule", "workflow_dispatch"})
        needs = ["plan"]
        for n in (128, 64, 32, 16, 8):
            name = f"wait{n}"
            job = self.jobs[name]
            self.assertEqual(job["needs"], needs)
            self.assertIn(f"',{n},'", job["if"])
            self.assertEqual(job["environment"], {"name": f"music-delay-{n}", "deployment": "false"})
            needs.append(name)
        tick = self.jobs["tick"]
        self.assertEqual(tick["needs"], needs)
        self.assertEqual(tick["environment"]["deployment"], "false")
        self.assertEqual(tick["permissions"], {"actions": "write"})
        self.assertEqual(tick["strategy"]["fail-fast"], "false")
        self.assertNotIn("secrets.", self.text)
        self.assertNotIn("uses:", self.text)
        self.assertEqual(self.text.count("gh workflow run"), 1)

    def test_no_early_expired_or_unknown_tick(self):
        step = self.jobs["tick"]["steps"][0]["run"]
        for offset in (1, 240, 480, 720, 960, 1200):
            due = 87780 + (0 if offset == 1 else offset * 60)
            for delta in (-480, -479, -1, 0, 10, 14399, 14400):
                p = self.shell(step, due + delta, FIRST="87780", MINUTES=str(offset))
                self.assertEqual(p.returncode == 0, -480 < delta < 14400, (offset, delta, p.stderr))
        self.assertNotEqual(self.shell(step, 87780, FIRST="87780", MINUTES="0").returncode, 0)

    def test_dry_run_and_single_guarded_dispatch(self):
        self.assertEqual(self.plan(100000, "false"), {"due":"100060","timers":"[1]","waits":","})
        self.assertEqual(self.workflow["on"]["workflow_dispatch"]["inputs"]["arm"]["default"], "false")
        step = self.jobs["tick"]["steps"][1]
        self.assertIn("github.event_name == 'schedule' || inputs.arm", step["if"])
        for check in ["MUSIC_CLOCK_ENABLED == 'true'", "MUSIC_TRANSFER_PAUSED == 'false'",
                      "PUBLIC_RUNNER_ENABLED == 'true'", "ROUTER_PAUSED != 'true'",
                      "FORUM_MASS_ENABLED == 'false'"]:
            self.assertIn(check, self.jobs["plan"]["if"])
            self.assertIn(check, step["if"])
        self.assertIn("github.run_attempt == '1'", self.jobs["plan"]["if"])
        self.assertIn("refs/heads/main", self.jobs["plan"]["if"])
        self.assertEqual(step["run"], 'gh workflow run music.yml --repo "$GITHUB_REPOSITORY" --ref main -f mode=collect -f fallback=true')
