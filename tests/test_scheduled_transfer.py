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
        self.assertEqual(queue.PUBLISH_SLICE_SECONDS, 60 * 60)
        self.assertLess(queue.PUBLISH_SLICE_SECONDS, 75 * 60)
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


    def test_collection_window_tracks_completed_reads_only(self):
        start = 23 * 60
        slot = queue.collection_window(start)
        self.assertEqual(queue.collection_window(start - 1), slot - 1)
        self.assertEqual(queue.collection_window(start + 4*3600 - 1), slot)
        self.assertEqual(queue.collection_window(start + 4*3600), slot + 1)
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE drip_meta(key TEXT PRIMARY KEY, value TEXT)")
        primary = {"GITHUB_EVENT_NAME":"schedule"}
        backup = {"GITHUB_EVENT_NAME":"workflow_dispatch","COLLECTION_FALLBACK":"true"}
        for first, late in [(primary, backup), (backup, primary)]:
            db.execute("DELETE FROM drip_meta")
            self.assertFalse(queue.already_collected(db,"collect",first,slot))
            queue.mark_collection(db, {"limit_reached": 1},slot)
            self.assertFalse(queue.already_collected(db,"collect",late,slot))
            queue.mark_collection(db, {"limit_reached": 0},slot)
            self.assertTrue(queue.already_collected(db,"collect",late,slot))
            self.assertFalse(queue.already_collected(db,"collect",late,slot+1))
            self.assertFalse(queue.already_collected(db,"publish",late,slot))
            self.assertFalse(queue.already_collected(db,"collect",{"GITHUB_EVENT_NAME":"workflow_dispatch"},slot))

    def test_guarded_collection_fallback(self):
        read = lambda name: yaml.load((ROOT/".github/workflows"/name).read_text(), Loader=yaml.BaseLoader)
        job = read("music.yml")["jobs"]["queue"]
        live = next(s for s in job["steps"] if s.get("id") == "live")
        self.assertIn("inputs.fallback",live["env"]["COLLECTION_FALLBACK"])
        doc = read("publish-watchdog.yml")
        self.assertEqual(set(doc["on"]), {"schedule","workflow_run"})
        self.assertEqual(doc["on"]["schedule"], [{"cron":"53 1,5,9,13,17,21 * * *"}])
        fallback = doc["jobs"]["dispatch-publication"]
        for guard in ("vars.PUBLIC_RUNNER_ENABLED == 'true'", "vars.ROUTER_PAUSED != 'true'",
                      "vars.MUSIC_TRANSFER_PAUSED == 'false'", "vars.FORUM_MASS_ENABLED == 'false'",
                      "github.run_attempt == '1'", "refs/heads/main"):
            self.assertIn(guard, fallback["if"])
        timer, daily = fallback["steps"]
        self.assertEqual(timer["if"],"github.event_name == 'schedule'")
        self.assertIn("mode=collect -f fallback=true",timer["run"])
        self.assertEqual(daily["if"],"github.event_name == 'workflow_run'")
        self.assertIn("mode=publish",daily["run"])
        self.assertNotIn("TG_SESSION",str(fallback))

    def test_no_push_publication_or_unbounded_archive(self):
        doc = yaml.load((ROOT/".github/workflows/music.yml").read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(set(doc["on"]), {"workflow_dispatch","schedule"})
        self.assertEqual(doc["on"]["schedule"], [{"cron":"23 */4 * * *"}])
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


class InterruptedPair(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from types import SimpleNamespace as NS
        self.item = dict(card_id=10, topic_id=7, media_key="m", caption="title",
                         phase="cover_ready", track_key="t")
        self.card = NS(id=10, photo=True, raw_text="title", topic=7, out=True)
        self.audio = NS(id=12, media="m", topic=7, raw_text="", out=True,
                        reply_to=NS(reply_to_msg_id=10))
        self.router = Mock()
        self.router.message_topic = lambda x: x.topic
        self.router.make_media_key = lambda x: x.media
        self.router.is_audio_message = lambda x: hasattr(x, "media")
        self.marker = {"audio_attempted":False}

    async def inspect(self, *messages):
        from unittest.mock import AsyncMock
        client = Mock(get_messages=AsyncMock(return_value=self.card),
                      get_me=AsyncMock(return_value=__import__("types").SimpleNamespace(id=99)))
        async def history(*args, **kwargs):
            for msg in messages:
                if isinstance(msg, Exception):
                    raise msg
                yield msg
        client.iter_messages = history
        return await queue.inspect_pair(client, self.router, object(), self.item, self.marker)

    async def test_crash_after_cover_only(self):
        self.assertEqual(await self.inspect(), ("resume", None))
        self.marker["audio_attempted"] = True
        self.assertEqual(await self.inspect(), ("review", None))
        self.marker.clear()
        self.assertEqual(await self.inspect(), ("review", None))

    async def test_lost_audio_receipt_and_repeated_readback(self):
        self.marker.clear()
        self.assertEqual(await self.inspect(self.audio), ("adopt", 12))
        self.item.update(target_id=12, phase="verified")
        self.assertEqual(await self.inspect(self.audio), ("adopt", 12))
        self.assertEqual(await self.inspect(), ("review", None))

    async def test_floodwait_is_never_absence(self):
        with self.assertRaises(queue.FloodPause):
            await self.inspect(queue.FloodPause())
        self.assertEqual(self.item["phase"], "cover_ready")

    async def test_foreign_or_unknown_ownership_requires_review(self):
        self.card.out = False
        self.card.sender_id = 123
        self.assertEqual(await self.inspect(), ("review", None))
        self.card.sender_id = 99
        self.assertEqual(await self.inspect(), ("resume", None))
        self.audio.out = False
        self.audio.sender_id = 123
        self.assertEqual(await self.inspect(self.audio), ("review", None))
        self.audio.sender_id = 99
        self.assertEqual(await self.inspect(self.audio), ("adopt", 12))
        del self.audio.sender_id
        self.assertEqual(await self.inspect(self.audio), ("review", None))

    async def test_media_reply_topic_and_ambiguity(self):
        for attr, value in (("media","other"), ("topic",8), ("reply_to",None)):
            prev = getattr(self.audio, attr)
            setattr(self.audio, attr, value)
            self.assertEqual(await self.inspect(self.audio), ("review", None))
            setattr(self.audio, attr, prev)
        self.assertEqual(await self.inspect(self.audio, self.audio), ("review", None))

    def test_review_is_scoped_and_verified_restart_has_no_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            path = folder / "import_receipts.json"
            held = dict(phase="review", interruption={"key":"held"})
            items = {"held":held, "pair":self.item}
            path.write_text(json.dumps({"items":items}))
            self.assertEqual(queue.records(folder, "pair"), items)
            with self.assertRaises(queue.PilotBlocked):
                queue.records(folder)
            self.item.update(phase="verified", target_id=12)
            path.write_text(json.dumps({"items":items}))
            self.assertEqual(queue.records(folder), items)
            held["interruption"]["key"] = "other"
            path.write_text(json.dumps({"items":items}))
            with self.assertRaises(queue.PilotBlocked):
                queue.records(folder)

    def test_foreign_marker_cannot_be_adopted(self):
        marker = dict(key="src:2:7:m", topic=7, media="m", track="t")
        self.item.update(source="src", message_id=2)
        items = {marker["key"]:self.item}
        self.assertEqual(queue.interrupted(marker, items, {"src"}, {7}), self.item)
        for field, value in (("topic", 8), ("media", "changed"), ("track", "other")):
            with self.assertRaises(queue.PilotBlocked):
                queue.interrupted(dict(marker, **{field:value}), items, {"src"}, {7})


class CooldownWorkflow(unittest.TestCase):
    def test_bounded_resume(self):
        doc = yaml.load((ROOT/".github/workflows/music.yml").read_text(), Loader=yaml.BaseLoader)
        jobs = doc["jobs"]
        self.assertIn("resume_at", jobs["queue"]["outputs"])
        self.assertEqual(jobs["resume"]["needs"], "queue")
        script = jobs["resume"]["steps"][0]["run"]
        for guard in ("CHAIN_STEP >= 3", "delay > 3600", "sleep", "chain_step="):
            self.assertIn(guard, script)
