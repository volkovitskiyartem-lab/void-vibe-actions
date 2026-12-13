import asyncio
import importlib.util
import pathlib
import sqlite3
import unittest
from types import SimpleNamespace

P = pathlib.Path(__file__).resolve().parents[1] / "scripts/paused_target_dedupe_refresh.py"
spec = importlib.util.spec_from_file_location("paused_index", P)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class IndexGuards(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript("""
        CREATE TABLE archive_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE target_audio(message_id INTEGER PRIMARY KEY,media_key TEXT,track_key TEXT);
        CREATE TABLE import_cursors(source TEXT PRIMARY KEY, cursor INTEGER);
        CREATE TABLE processed(source TEXT, message_id INTEGER);
        INSERT INTO archive_meta VALUES ('active','false'),('target_complete','true'),
          ('target_refresh_cursor','10'),('target_refresh_blocked_until','null');
        INSERT INTO target_audio VALUES (10,'a','b');
        INSERT INTO import_cursors VALUES ('source',3);
        INSERT INTO processed VALUES ('source',2);
        """)
        self.before = m.snapshot(self.db)

    def tearDown(self):
        self.db.close()

    def test_valid_addition(self):
        self.db.execute("INSERT INTO target_audio VALUES (11,'c','d')")
        self.db.execute("UPDATE archive_meta SET value='11' WHERE key='target_refresh_cursor'")
        self.assertEqual(m.validate_page(self.db, self.before, 11)["count"], 2)

    def test_old_row_cannot_change(self):
        self.db.execute("UPDATE target_audio SET media_key='x' WHERE message_id=10")
        with self.assertRaisesRegex(m.Stop, "OLD_INDEX_CHANGED"):
            m.validate_page(self.db, self.before, 11)

    def test_source_cursor_cannot_change(self):
        self.db.execute("UPDATE import_cursors SET cursor=4")
        with self.assertRaisesRegex(m.Stop, "NON_INDEX_STATE_CHANGED"):
            m.validate_page(self.db, self.before, 11)

    def test_cannot_advance_beyond_head(self):
        self.db.execute("UPDATE archive_meta SET value='12' WHERE key='target_refresh_cursor'")
        with self.assertRaisesRegex(m.Stop, "CURSOR_RANGE"):
            m.validate_page(self.db, self.before, 11)

    def test_other_metadata_cannot_change(self):
        self.db.execute("INSERT INTO archive_meta VALUES ('new','true')")
        with self.assertRaisesRegex(m.Stop, "NON_INDEX_STATE_CHANGED"):
            m.validate_page(self.db, self.before, 11)

    def test_missing_baseline(self):
        self.db.execute("UPDATE archive_meta SET value='false' WHERE key='target_complete'")
        with self.assertRaisesRegex(m.Stop, "BASELINE"):
            m.snapshot(self.db)


class HistoryGuards(unittest.IsolatedAsyncioTestCase):
    async def test_bounds(self):
        target = object()
        class Fake:
            async def iter_messages(self, obj, **kwargs):
                if kwargs != dict(min_id=10, reverse=True, limit=2, max_id=13):
                    raise AssertionError(kwargs)
                for i in (11, 12):
                    yield SimpleNamespace(id=i)
        history = m.HistoryOnly(Fake(), target, 12)
        self.assertEqual([x.id async for x in history.iter_messages(target, min_id=10, reverse=True, limit=2)], [11,12])

    async def test_nonascending_stops(self):
        target = object()
        class Fake:
            async def iter_messages(self, obj, **kwargs):
                for i in (11, 11):
                    yield SimpleNamespace(id=i)
        history = m.HistoryOnly(Fake(), target, 12)
        with self.assertRaisesRegex(m.Stop, "NON_ASCENDING"):
            _ = [x.id async for x in history.iter_messages(target, min_id=10, reverse=True, limit=2)]

    async def test_rejects_other_target(self):
        history = m.HistoryOnly(None, object(), 12)
        with self.assertRaisesRegex(m.Stop, "READ_SCOPE"):
            _ = [x async for x in history.iter_messages(object(), min_id=10, reverse=True, limit=2)]
