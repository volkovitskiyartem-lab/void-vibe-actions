"""Incrementally update only the existing router dedupe index while imports are paused."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path

PAGE_LIMIT = 300
MAX_PAGES = 5
ALLOWED_META = ("target_refresh_cursor", "target_refresh_blocked_until")
STATE_PATH = "data/router.sqlite3"


class Stop(RuntimeError):
    pass


def require(ok, code):
    if not ok:
        raise Stop(code)


def meta(db, key):
    row = db.execute("SELECT value FROM archive_meta WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def row_digest(rows):
    # Sorting hashes preserves multiplicities, including tables with no primary key.
    hashes = sorted(hashlib.sha256(repr(tuple(r)).encode()).digest() for r in rows)
    return hashlib.sha256(b"".join(hashes)).hexdigest()


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def protected_signature(db):
    schema = list(db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"))
    tables = [r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    out = {"schema": row_digest(schema)}
    for name in tables:
        if name == "target_audio":
            continue
        if name == "archive_meta":
            rows = db.execute("SELECT * FROM archive_meta WHERE key NOT IN (?,?)", ALLOWED_META)
        else:
            rows = db.execute("SELECT * FROM " + quote(name))
        out[name] = row_digest(rows)
    return out


def prefix_signature(db, cursor):
    return row_digest(db.execute("SELECT * FROM target_audio WHERE message_id<=?", (cursor,)))


def snapshot(db):
    require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "DB_INTEGRITY")
    require(meta(db, "target_complete") is True and meta(db, "active") is False,
            "BASELINE_OR_ARCHIVE_ACTIVE")
    cursor = meta(db, "target_refresh_cursor")
    require(type(cursor) is int and cursor > 0, "INVALID_BASELINE_CURSOR")
    count, high = db.execute("SELECT COUNT(*), MAX(message_id) FROM target_audio").fetchone()
    require(type(high) is int and high <= cursor, "BASELINE_INDEX_AHEAD")
    return {"cursor": cursor, "count": count, "protected": protected_signature(db),
            "prefix": prefix_signature(db, cursor), "blocked_until": meta(db, "target_refresh_blocked_until")}


def validate_page(db, before, head):
    after = snapshot(db)
    require(after["protected"] == before["protected"], "NON_INDEX_STATE_CHANGED")
    require(before["cursor"] <= after["cursor"] <= max(before["cursor"], head), "CURSOR_RANGE")
    require(prefix_signature(db, before["cursor"]) == before["prefix"], "OLD_INDEX_CHANGED")
    require(after["count"] >= before["count"], "INDEX_SHRANK")
    return after


def cooldown(db):
    value = meta(db, "target_refresh_blocked_until")
    return bool(value and datetime.fromisoformat(value) > datetime.now(timezone.utc))


class HistoryOnly:
    """Expose only bounded target history to the existing indexer."""
    def __init__(self, client, target, head):
        self.client, self.target, self.head = client, target, head

    async def iter_messages(self, target, *, min_id, reverse, limit):
        require(target is self.target and reverse is True and type(limit) is int
                and 1 <= limit <= PAGE_LIMIT, "READ_SCOPE")
        if min_id >= self.head:
            return
        last = min_id
        seen = 0
        async for msg in self.client.iter_messages(target, min_id=min_id, reverse=True,
                                                   limit=limit, max_id=self.head + 1):
            mid = getattr(msg, "id", None)
            require(type(mid) is int and last < mid <= self.head, "NON_ASCENDING_OR_OUT_OF_BOUND")
            seen += 1
            require(seen <= limit, "PAGE_CAP_EXCEEDED")
            last = mid
            yield msg


class Mirror:
    def __init__(self, root, expected):
        self.root, self.expected = root, expected

    def git(self, *args):
        try:
            return subprocess.run(["git", "-C", str(self.root), *args], check=True,
                                  capture_output=True, text=True, timeout=30).stdout.strip()
        except (subprocess.SubprocessError, OSError):
            raise Stop("GIT_OPERATION_UNCONFIRMED") from None

    def check(self):
        require(self.git("branch", "--show-current") == "router-state", "WRONG_STATE_BRANCH")
        require(self.git("rev-parse", "HEAD") == self.expected, "LOCAL_STATE_DRIFT")
        remote = self.git("ls-remote", "origin", "refs/heads/router-state").split()
        require(bool(remote) and remote[0] == self.expected, "REMOTE_STATE_DRIFT")

    def save(self):
        self.check()
        changes = self.git("status", "--porcelain")
        if not changes:
            return False
        require(changes == "M data/router.sqlite3" or changes == " M data/router.sqlite3",
                "UNEXPECTED_WORKTREE_CHANGES")
        self.git("add", "--", STATE_PATH)
        require(self.git("diff", "--cached", "--name-only") == STATE_PATH, "UNEXPECTED_STAGED_FILES")
        self.git("commit", "-qm", "Checkpoint paused target dedupe index")
        new = self.git("rev-parse", "HEAD")
        # No force: a competing update must fail rather than be overwritten.
        self.git("push", "--quiet", "origin", "HEAD:refs/heads/router-state")
        self.expected = new
        self.check()
        return True


def sidecars(path):
    return [Path(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")]


async def run(summary):
    require(os.environ.get("INDEX_REFRESH_CONFIRMED") == "true"
            and os.environ.get("MUSIC_TRANSFER_PAUSED") == "true"
            and os.environ.get("FORUM_MASS_ENABLED") == "false"
            and os.environ.get("PUBLIC_RUNNER_ENABLED") == "true"
            and os.environ.get("ROUTER_PAUSED", "").lower() != "true", "PAUSE_GUARD")
    expected = os.environ["INDEX_EXPECTED_STATE"]
    require(re.fullmatch(r"[0-9a-f]{40}", expected) is not None, "INVALID_STATE_REF")
    root = Path(os.environ["INDEX_STATE_ROOT"]).resolve()
    path = root / STATE_PATH
    mirror = Mirror(root, expected)
    mirror.check()
    require(not mirror.git("status", "--porcelain"), "DIRTY_BASELINE")
    require(path.is_file() and not any(p.exists() for p in sidecars(path)), "DATABASE_SIDECAR")
    markers = list((root / "data").glob("*IN_PROGRESS*"))
    require(not markers, "UNRESOLVED_OPERATION")
    with sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True) as db:
        initial = snapshot(db)
        summary["initial_count"] = initial["count"]
        if cooldown(db):
            raise Stop("COOLDOWN_ACTIVE")

    # No Telegram import or session creation until local admission is complete.
    from telethon import TelegramClient, types
    from telethon.errors import FloodWaitError
    from telethon.sessions import StringSession
    from telegram_guard import main as guard
    from telegram_safe_migration import connection_settings
    import music_router as router
    import archive_queue

    logging.disable(logging.CRITICAL)
    guard()
    target_id = json.loads((root / "data/forum-legacy-audit-checkpoint.json").read_text())["chat_id"]
    session, api_id, api_hash = connection_settings()
    client = TelegramClient(StringSession(session), api_id, api_hash, request_retries=0,
                            connection_retries=0, auto_reconnect=False,
                            flood_sleep_threshold=0, timeout=15, receive_updates=False)
    try:
        summary["phase"] = "target_identity"
        async with asyncio.timeout(60):
            await client.connect()
            require(await client.is_user_authorized(), "UNAUTHORIZED")
            target = await client.get_entity(router.TARGET)
            require(isinstance(target, types.Channel) and target.forum and target.megagroup
                    and target.id == target_id, "TARGET_IDENTITY")
            newest = await client.get_messages(target, limit=1)
            require(bool(newest) and type(newest[0].id) is int, "TARGET_HEAD")
            head = newest[0].id
        history = HistoryOnly(client, target, head)
        summary["phase"] = "index_refresh"
        for _ in range(MAX_PAGES):
            mirror.check()
            require(not any(p.exists() for p in sidecars(path)), "DATABASE_SIDECAR")
            db = sqlite3.connect(path)
            try:
                before = snapshot(db)
                if cooldown(db):
                    raise Stop("COOLDOWN_ACTIVE")
                db.execute("PRAGMA synchronous=FULL")
                async with asyncio.timeout(100):
                    done = await archive_queue.refresh_target(history, db, target, router,
                                                              limit=PAGE_LIMIT, budget=60)
                db.commit()
                after = validate_page(db, before, head)
                blocked = cooldown(db)
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                db.close()
            require(not any(p.exists() for p in sidecars(path)), "DATABASE_SIDECAR_AFTER_CLOSE")
            summary["phase"] = "persist_page"
            logical_change = any(after[k] != before[k] for k in ("cursor", "count", "blocked_until"))
            if logical_change and mirror.save():
                summary["checkpoints"] += 1
            summary["pages"] += 1
            summary["indexed_new"] = after["count"] - initial["count"]
            summary["index_count"] = after["count"]
            summary["remaining_id_span"] = max(0, head - after["cursor"])
            if blocked:
                summary["blocked_until_utc"] = after["blocked_until"]
                summary["status"] = "COOLDOWN"
                raise Stop("FLOODWAIT_CHECKPOINT_SAVED")
            if done:
                require(after["cursor"] >= head, "HISTORY_ENDED_BELOW_CAPTURED_HEAD")
                summary["phase"] = "verify_head"
                async with asyncio.timeout(30):
                    latest = await client.get_messages(target, limit=1)
                require(bool(latest), "TARGET_HEAD_UNAVAILABLE")
                if latest[0].id > after["cursor"]:
                    summary["status"] = "PARTIAL"
                    raise Stop("NEW_TARGET_MESSAGES_AFTER_CAPTURE")
                summary["status"] = "COMPLETE"
                return
            require(after["cursor"] > before["cursor"], "NO_FORWARD_PROGRESS")
            summary["phase"] = "index_refresh"
        summary["status"] = "PARTIAL"
        raise Stop("PAGE_BUDGET_CHECKPOINT_SAVED")
    except FloodWaitError as exc:
        summary["flood_wait_seconds"] = int(exc.seconds)
        raise Stop("FLOODWAIT_OUTSIDE_PAGE") from None
    finally:
        await client.disconnect()


def main():
    summary = {"status": "STOP", "phase": "admission", "checkpoints": 0, "pages": 0,
               "indexed_new": 0, "sent": 0}
    try:
        asyncio.run(run(summary))
    except Stop as exc:
        summary["reason"] = str(exc)
    except BaseException as exc:
        summary["reason"] = type(exc).__name__
    Path(os.environ["INDEX_SUMMARY"]).write_text(json.dumps(summary, sort_keys=True))
    return 0 if summary["status"] == "COMPLETE" else 1


if __name__ == "__main__":
    raise SystemExit(main())
