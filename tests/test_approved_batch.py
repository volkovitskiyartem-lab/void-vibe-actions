"""No private content, credentials, Telegram or network access."""
import sqlite3
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import approved_one_track_pilot as pilot


class Admission(unittest.TestCase):
    def test_manual_first_attempt_with_exact_scope(self):
        env = dict(BATCH_STAGE="ten", BATCH_RIGHTS="true", GITHUB_RUN_ATTEMPT="1",
                   GITHUB_REF="refs/heads/main", GITHUB_EVENT_NAME="workflow_dispatch",
                   GITHUB_REPOSITORY="volkovitskiyartem-lab/void-vibe-actions",
                   PILOT_APPROVAL=pilot.TEN_LIST, IMPORT_RECEIPTS="true", ARCHIVE_RETENTION_CHECKS="true")
        self.assertEqual(pilot.admission(env), pilot.TEN_STATE)
        for name in env:
            with self.subTest(name=name), self.assertRaises(pilot.PilotBlocked):
                pilot.admission({**env, name: "invalid"})
        with self.assertRaises(pilot.PilotBlocked):
            pilot.admission(dict(env, BATCH_STAGE="fifty", PILOT_APPROVAL=pilot.FIFTY_LIST))
        self.assertEqual(pilot.admission({"PILOT_APPROVAL": pilot.SCOPE_HASH}), pilot.STATE_REF)

    def test_disjoint_windows_reject_drift(self):
        rows = [dict(source_message_id=i) for i in range(61)]
        with patch.object(pilot, "TEN_LIST", pilot.digest(rows[1:11])), \
                patch.object(pilot, "FIFTY_LIST", pilot.digest(rows[11:])):
            self.assertEqual(pilot.reviewed_windows(rows, "ten"), [rows[1:11]])
            windows = pilot.reviewed_windows(rows, "fifty")
            self.assertEqual([len(w) for w in windows], [17, 17, 16])
            self.assertEqual(sum(windows, []), rows[11:])
            with self.assertRaises(pilot.PilotBlocked):
                pilot.reviewed_windows(rows[1:], "ten")

    def test_limits(self):
        pilot.window_limit(10, 40, 17, 50)
        for n, done in [(10, 41), (18, 0), (1, 50), (0, 0)]:
            with self.assertRaises(pilot.PilotBlocked):
                pilot.window_limit(n, done, 17, 50)

    def test_manual_paused_workflow(self):
        import yaml
        workflow = ROOT / ".github/workflows/approved-track-batch.yml"
        doc = yaml.load(workflow.read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(set(doc["on"]), {"workflow_dispatch"})
        self.assertEqual(doc["permissions"], {"contents": "read"})
        self.assertEqual(doc["on"]["workflow_dispatch"]["inputs"]["confirm_transfer"]["default"], "false")
        self.assertEqual(doc["concurrency"], {"group": "void-vibe-music-transfer", "cancel-in-progress": "false"})
        job = doc["jobs"]["batch"]
        self.assertEqual(job["concurrency"], {"group": "music-router", "cancel-in-progress": "false"})
        for fragment in ("vars.MUSIC_TRANSFER_PAUSED == 'true'", "vars.FORUM_MASS_ENABLED == 'false'",
                         "inputs.confirm_transfer == true", "github.run_attempt == '1'",
                         "github.ref == 'refs/heads/main'", "vars.ROUTER_PAUSED != 'true'", pilot.TEN_LIST):
            self.assertIn(fragment, job["if"])
        self.assertIn(pilot.TEN_STATE, workflow.read_text())
        self.assertNotIn("upload-artifact", workflow.read_text())


class Delta(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
          CREATE TABLE archive_meta(key TEXT PRIMARY KEY, value TEXT);
          INSERT INTO archive_meta VALUES ('active','false'),('target_complete','true'),
            ('target_refresh_cursor','10'),('target_refresh_blocked_until','null');
          CREATE TABLE target_audio(message_id INTEGER PRIMARY KEY,media_key TEXT,track_key TEXT);
          INSERT INTO target_audio VALUES (10,'a','b'),(13,'m','t');
          CREATE TABLE processed(source,source_message_id,target_message_id,media_key,track_key,status);
          INSERT INTO processed VALUES ('test',3,13,'m','t','sent');
        """)
        self.receipt = dict(target_id=13, card_id=12, phase="verified", source="test", topic_id=7,
                            media_key="m", track_key="t", message_id=3)
        self.router = Obj(check_imported_audio=AsyncMock())
        self.client = Obj(get_messages=AsyncMock(return_value=[Obj(id=13)]))

    async def refresh(self, history, db, target, router, **kwargs):
        self.assertEqual(history.head, 13)
        history.observed = (13, "m", "t")
        db.execute("INSERT INTO target_audio VALUES (11,'new','other')")
        db.execute("UPDATE archive_meta SET value='13' WHERE key='target_refresh_cursor'")
        return True

    async def run_delta(self, refresh):
        with patch.object(pilot, "SOURCE", "test"), patch.object(pilot, "TOPIC_ID", 7):
            return await pilot.catch_up(self.client, object(), self.db, self.router,
                                        Obj(refresh_target=refresh), {"r": self.receipt})

    async def test_account_for_prior_pair_and_intervening_post(self):
        self.assertEqual(await self.run_delta(self.refresh), 13)
        self.router.check_imported_audio.assert_awaited_once()
        self.assertEqual(self.db.execute("SELECT count(*) FROM target_audio").fetchone(), (3,))

    async def test_verified_filename_key_survives_refresh(self):
        async def no_tags(history, db, target, router, **kw):
            db.execute("UPDATE target_audio SET track_key='' WHERE message_id=13")
            return await self.refresh(history, db, target, router, **kw)
        self.assertEqual(await self.run_delta(no_tags), 13)
        self.assertEqual(self.db.execute("SELECT track_key FROM target_audio WHERE message_id=13").fetchone(),
                         ("t",))

    async def test_no_repair_without_matching_live_identity(self):
        self.db.execute("UPDATE target_audio SET track_key='' WHERE message_id=13")
        for observed in (None, (13, "changed", "t"), (13, "m", "wrong"), (14, "m", "t")):
            with self.assertRaises(pilot.PilotBlocked):
                pilot.reconcile_verified_key(self.db, (13, "m", "t"), observed)
        self.assertEqual(self.db.execute("SELECT track_key FROM target_audio WHERE message_id=13").fetchone(),
                         ("",))

    async def test_never_overwrite_different_key(self):
        for field in ("track_key", "media_key"):
            self.db.execute("UPDATE target_audio SET track_key='t',media_key='m' WHERE message_id=13")
            self.db.execute(f"UPDATE target_audio SET {field}='different' WHERE message_id=13")
            with self.assertRaises(pilot.PilotBlocked):
                pilot.reconcile_verified_key(self.db, (13, "m", "t"), (13, "m", "t"))

    async def test_no_unverified_index_exception(self):
        self.receipt["phase"] = "audio_sent"
        with self.assertRaises(pilot.PilotBlocked):
            await self.run_delta(self.refresh)
        self.router.check_imported_audio.assert_not_awaited()

    async def test_no_partial_refresh(self):
        with self.assertRaises(pilot.PilotBlocked):
            await self.run_delta(AsyncMock(return_value=False))

    async def test_no_cursor_jump_over_unread_audio(self):
        with self.assertRaises(pilot.PilotBlocked):
            await self.run_delta(AsyncMock(return_value=True))

    async def test_reject_edited_source(self):
        msg = Obj(id=1, peer_id=Obj(channel_id=1), edit_date=None)
        changed = Obj(id=1, peer_id=msg.peer_id, edit_date=1)
        self.client.get_messages.return_value = [changed, msg]
        with self.assertRaises(pilot.PilotBlocked):
            await pilot.validate_current_pair(self.client, self.router, Obj(id=1),
                                              dict(id=1, message=msg), dict(id=2, message=msg))
