"""Offline contract for the regular queue. No Telegram imports."""
import json
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import scheduled_transfer as queue


class QueueGate(unittest.TestCase):
    def setUp(self):
        self.live = dict(GITHUB_RUN_ATTEMPT="1", GITHUB_EVENT_NAME="schedule",
                         GITHUB_REPOSITORY="volkovitskiyartem-lab/void-vibe-actions",
                         GITHUB_REF="refs/heads/main", PUBLIC_RUNNER_ENABLED="true",
                         FORUM_MASS_ENABLED="false", FORUM_COMPACT_ROUTING="true",
                         ARCHIVE_RETENTION_CHECKS="true", IMPORT_RECEIPTS="true",
                         RUN_MODE="collect", MUSIC_TRANSFER_PAUSED="false")

    def test_guards_fail_closed(self):
        self.assertEqual(queue.admission(self.live), "collect")
        for key in self.live:
            with self.subTest(key=key), self.assertRaises(queue.PilotBlocked):
                queue.admission({**self.live, key:"invalid"})
        with self.assertRaises(queue.PilotBlocked):
            queue.admission(dict(self.live, ROUTER_PAUSED="true"))
        self.assertEqual(queue.admission(dict(self.live, MUSIC_TRANSFER_PAUSED="true",
                                              RUN_MODE="verify", GITHUB_EVENT_NAME="workflow_dispatch")), "verify")

    def test_18_roots_only(self):
        roots = {1,33,11045,3091, *range(100,114)}
        self.assertEqual(queue.music_roots({"root_topic_ids": {str(k):k for k in roots}}),
                         set(range(100,114)))
        with self.assertRaises(queue.PilotBlocked):
            queue.music_roots({"root_topic_ids":{"a":1}})

    def test_continue_only_after_progress(self):
        pending = dict(queue_counts={"pending":72})
        self.assertEqual(queue.next_mode("collect", dict(pending, progress=True, limit_reached=1)), "collect")
        self.assertEqual(queue.next_mode("collect", dict(pending, progress=False, limit_reached=1)), "publish")
        self.assertEqual(queue.next_mode("publish", dict(pending, attempted=65)), "collect")
        self.assertEqual(queue.PUBLISH_SLICE_SECONDS, 12 * 60)
        self.assertEqual(queue.next_mode("publish", dict(pending, attempted=0)), "")
        self.assertEqual(queue.next_mode("publish", dict(pending, attempted=1, publication_priority_paused=True)), "")
        self.assertEqual(queue.next_mode("publish", dict(queue_counts={"pending":0}, attempted=99)), "")
        self.assertEqual(queue.next_mode("verify", pending), "")

    def test_floodwait_only_defers_clean_durable_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "import_receipts.json").write_text(json.dumps({"items":{"a":{"phase":"verified"}}}))
            db = sqlite3.connect(":memory:")
            self.addCleanup(db.close)
            db.executescript("""
                CREATE TABLE import_cursors(source TEXT,last_scanned_id INTEGER);
                INSERT INTO import_cursors VALUES ('a',100);
                CREATE TABLE drip_meta(key TEXT,value TEXT);
                INSERT INTO drip_meta VALUES ('telegram_resume_at','123456');
                CREATE TABLE drip_queue(status TEXT);
                INSERT INTO drip_queue VALUES ('pending');
            """)
            mirror = Mock()
            initial = {"a":100}
            summary = {"resume_at":123456,"verified":26}
            queue.defer_clean_floodwait("publish",state,db,initial,{},0,summary,mirror)
            self.assertEqual(summary,{"resume_at":123456,"verified":26,"phase":"cooldown",
                                      "deferred":"floodwait","pending":1,"continuation":""})
            mirror.check.assert_called_once()
            for active,sent in (({"key":"a"},0),({},1)):
                with self.assertRaises(queue.PilotBlocked):
                    queue.defer_clean_floodwait("publish",state,db,initial,active,sent,summary,mirror)
            (state/"IN_PROGRESS").touch()
            with self.assertRaises(queue.PilotBlocked):
                queue.defer_clean_floodwait("publish",state,db,initial,{},0,summary,mirror)
            (state/"IN_PROGRESS").unlink()
            (state/"import_receipts.json").write_text(json.dumps({"items":{"a":{"phase":"intent"}}}))
            with self.assertRaises(queue.PilotBlocked):
                queue.defer_clean_floodwait("publish",state,db,initial,{},0,summary,mirror)
            (state/"import_receipts.json").write_text(json.dumps({"items":{"a":{"phase":"verified"}}}))
            db.execute("UPDATE import_cursors SET last_scanned_id=101")
            with self.assertRaises(queue.PilotBlocked):
                queue.defer_clean_floodwait("publish",state,db,initial,{},0,summary,mirror)
            queue.defer_clean_floodwait("collect",state,db,initial,{},0,summary,mirror)
            with self.assertRaises(queue.PilotBlocked):
                queue.defer_clean_floodwait("collect",state,db,initial,{},0,{"resume_at":0},mirror)

    def test_no_push_publication_or_unbounded_archive(self):
        doc = yaml.load((ROOT/".github/workflows/music.yml").read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(set(doc["on"]), {"workflow_dispatch","schedule"})
        self.assertEqual(doc["on"]["schedule"], [{"cron":"2,17,32,47 * * * *"}])
        self.assertEqual(doc["concurrency"], {"group":"void-vibe-music-transfer","cancel-in-progress":"false"})
        self.assertIn("github.event_name == 'workflow_dispatch'",doc["jobs"]["transfer"]["if"])
        job=doc["jobs"]["queue"]
        self.assertEqual(job["concurrency"], {"group":"music-router","cancel-in-progress":"false"})
        self.assertEqual(job["env"]["FORUM_COMPACT_ROUTING"], "true")
        self.assertIn("vars.MUSIC_TRANSFER_PAUSED == 'false'",job["if"])
        self.assertIn("vars.FORUM_MASS_ENABLED == 'false'",job["if"])
        # Receipt-enabled production sends pass request_key to Telegram. Legacy
        # test doubles must only see the offline configuration.
        live = next(s for s in job["steps"] if s.get("id") == "live")
        for name in ("IMPORT_RECEIPTS", "ARCHIVE_RETENTION_CHECKS"):
            self.assertNotIn(name,job["env"])
            self.assertEqual(live["env"][name], "true")
        for step in job["steps"]:
            if step.get("uses","").startswith("actions/checkout"):
                self.assertEqual(step["with"]["persist-credentials"], "false")
                if "repository" in step["with"]:
                    self.assertRegex(step["with"]["ref"], r"^[0-9a-f]{40}$")
            self.assertNotIn("upload-artifact",step.get("uses",""))
        self.assertIn("success()", job["steps"][-1]["if"])
