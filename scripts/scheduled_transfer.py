"""Safety and durable checkpoints around the private router's existing drip queue."""
import asyncio
import json
import logging
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from approved_one_track_pilot import (
    PilotBlocked, StateMirror, catch_up, read_candidate_context, require,
)


# Release the single writer regularly so source ingestion cannot starve.
# This is a time slice, never a per-window/day track quota.
PUBLISH_SLICE_SECONDS = 12 * 60


class FloodPause(PilotBlocked):
    """Telegram cooldown has been durably saved; never retry inline."""


def admission(env):
    mode = env["RUN_MODE"]
    require(mode in ("verify", "collect", "import", "publish"), "invalid mode")
    require(env.get("GITHUB_REPOSITORY") == "volkovitskiyartem-lab/void-vibe-actions"
            and env.get("GITHUB_REF") == "refs/heads/main"
            and env.get("GITHUB_EVENT_NAME") in ("workflow_dispatch", "schedule")
            and env.get("GITHUB_RUN_ATTEMPT") == "1", "untrusted trigger")
    require(env.get("PUBLIC_RUNNER_ENABLED") == "true"
            and env.get("ROUTER_PAUSED", "").lower() != "true"
            and env.get("FORUM_MASS_ENABLED") == "false"
            and env.get("FORUM_COMPACT_ROUTING") == "true"
            and env.get("ARCHIVE_RETENTION_CHECKS") == env.get("IMPORT_RECEIPTS") == "true",
            "guards")
    if mode != "verify":
        require(env.get("MUSIC_TRANSFER_PAUSED") == "false", "paused")
    return mode


def music_roots(policy):
    roots = set(policy["root_topic_ids"].values())
    require(len(roots) == 18, "invalid forum map")
    # DJ sets, general chat, editorial review and audiobooks remain separate.
    protected = {1, 33, 11045, 3091}
    require(protected <= roots, "missing protected routes")
    return roots - protected


def next_mode(mode, stats):
    if mode in ("collect", "import") and stats.get("limit_reached") and stats.get("progress"):
        return "collect"
    pending = stats.get("queue_counts", {}).get("pending", 0)
    if pending and not stats.get("publication_priority_paused"):
        if mode in ("collect", "import"):
            return "publish"
        if mode == "publish" and stats.get("attempted", 0):
            return "collect"
    return ""


def records(folder):
    items = json.loads((folder / "import_receipts.json").read_bytes())["items"]
    require(items and all(v.get("phase") == "verified" for v in items.values()), "pending receipt")
    return items


def sync_db(db):
    db.commit()
    require(db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0, "database busy")


def cursors(db):
    return dict(db.execute("SELECT source,last_scanned_id FROM import_cursors"))


def defer_clean_floodwait(mode, state, db, initial, active, sent, summary, mirror):
    # A cooldown is not evidence of successful delivery. Never clear an intent,
    # accept an incomplete receipt, or continue an ambiguous operation.
    require(not active and sent == 0 and not list(state.glob("*IN_PROGRESS*")),
            "floodwait during unresolved pair")
    records(state)
    updated = cursors(db)
    require(set(updated) == set(initial)
            and all(updated[s] >= initial[s] for s in initial), "cursor rollback")
    if mode == "publish":
        require(updated == initial, "source drift")
    row = db.execute("SELECT value FROM drip_meta WHERE key='telegram_resume_at'").fetchone()
    require(row and int(row[0]) == summary.get("resume_at"), "missing durable cooldown")
    mirror.check()
    pending = db.execute("SELECT COUNT(*) FROM drip_queue WHERE status='pending'").fetchone()[0]
    summary.update(phase="cooldown", deferred="floodwait", pending=pending, continuation="")


async def run(mode, state, summary):
    import archive_queue
    import drip_queue
    import music_router as router
    from forum_topic_policy import load_policy
    from import_receipts import Receipts, atomic_json
    from telegram_guard import main as guard
    from telegram_safe_migration import connection_settings
    from telethon import TelegramClient, types, functions
    from telethon.errors import FloodWaitError
    from telethon.sessions import StringSession

    logging.disable(logging.CRITICAL)
    guard()
    require(router.compact_enabled() and router.STATE_DIR.resolve() == state, "router settings")
    require(json.loads((router.BASE_DIR / "ARCHIVE_CONTROL.json").read_bytes())["paused"] is False,
            "archive paused")
    roots = music_roots(load_policy())
    sources = tuple(router.get_drip_sources())
    require(len(set(sources)) == 3, "source scope")
    marker = state / "IN_PROGRESS"
    require(not list(state.glob("*IN_PROGRESS*")) and not list(state.glob("router.sqlite3-*")),
            "unresolved operation")
    require((state / "router.sqlite3").is_file(), "missing database")
    receipts = records(state)
    target_id = json.loads((state / "forum-legacy-audit-checkpoint.json").read_bytes())["chat_id"]
    mirror = StateMirror(state.parent, os.environ["START_STATE"])
    mirror.check()
    deadline = time.monotonic() + PUBLISH_SLICE_SECONDS
    with closing(sqlite3.connect(state / "router.sqlite3")) as db:
        db.execute("PRAGMA synchronous=FULL")
        require(db.execute("PRAGMA integrity_check").fetchone() == ("ok",), "database integrity")
        require(archive_queue.get_meta(db, "active") is False
                and archive_queue.get_meta(db, "target_complete") is True, "index unavailable")
        initial = cursors(db)
        require(set(initial) == set(sources), "source cursor mismatch")
        if mode == "verify":
            summary.update(phase="offline_verified", sources=len(sources), roots=18)
            return
        drip_queue.initialize(db)
        cooldown = db.execute("SELECT value FROM drip_meta WHERE key='telegram_resume_at'").fetchone()
        if cooldown and float(cooldown[0]) > time.time():
            summary.update(phase="cooldown", deferred="floodwait", resume_at=int(cooldown[0]),
                           pending=db.execute("SELECT COUNT(*) FROM drip_queue WHERE status='pending'").fetchone()[0],
                           continuation="")
            return
        entities = {}
        active = {}
        sent = 0

        class GuardedClient(TelegramClient):
            async def _call(self, sender, request, *args, **kwargs):
                nonlocal sent
                for req in request if isinstance(request, (list, tuple)) else [request]:
                    if isinstance(req, functions.messages.SendMediaRequest):
                        require(mode == "publish" and active and marker.exists()
                                and getattr(req.peer, "channel_id", None) == target_id
                                and sent < 2 and active["topic"] in roots, "media guard")
                        parent = req.reply_to.reply_to_msg_id
                        if not sent:
                            require(parent == active["topic"], "cover route")
                        else:
                            require(parent == active.get("card")
                                    and req.reply_to.top_msg_id == active["topic"], "audio route")
                        sent += 1
                try:
                    return await super()._call(sender, request, *args, **kwargs)
                except FloodWaitError as exc:
                    resume = int(time.time()) + int(exc.seconds) + 60
                    summary.update(phase="floodwait", resume_at=resume)
                    db.execute("INSERT OR REPLACE INTO drip_meta VALUES ('telegram_resume_at',?)", (str(resume),))
                    sync_db(db)
                    mirror.save("data/router.sqlite3")
                    raise FloodPause("floodwait") from None

        class MirroredReceipts(Receipts):
            def save(self, key, **values):
                require(active and key == active["key"], "unexpected receipt")
                if values.get("phase") == "intent":
                    require(not marker.exists() and key not in self.data["items"], "existing intent")
                    atomic_json(marker, dict(active, started=int(time.time())))
                    mirror.save("data/IN_PROGRESS")
                item = super().save(key, **values)
                mirror.save("data/import_receipts.json")
                if item.get("card_id"):
                    active["card"] = item["card_id"]
                return item

        router.Receipts = MirroredReceipts
        session, api_id, api_hash = connection_settings()
        client = GuardedClient(StringSession(session), api_id, api_hash, request_retries=0,
                               connection_retries=0, auto_reconnect=False, receive_updates=False,
                               raise_last_call_error=True, flood_sleep_threshold=0, timeout=15)

        async def context(client, source, mid, to_row):
            require(source in entities, "source scope")
            rows = await read_candidate_context(client, entities[source], [{"source_message_id": mid}],
                                                to_row, drip_queue.CONTEXT_BEFORE, drip_queue.CONTEXT_AFTER)
            return rows[mid]

        class CheckedRouter:
            get_drip_sources = staticmethod(router.get_drip_sources)
            msg_to_row = staticmethod(router.msg_to_row)
            is_audio_message = staticmethod(router.is_audio_message)

            @staticmethod
            async def process_rows(client, db, source, rows, target, topics, dry_run, allowed_ids):
                mid, = allowed_ids
                require(not dry_run and not active and source in entities, "pending pair")
                idx = next(j for j, r in enumerate(rows) if r["id"] == mid)
                row = rows[idx]
                msg = row["message"]
                media = router.make_media_key(msg)
                artist, title, duration = router.audio_metadata(msg)
                filename = router.document_filename(msg)
                track = router.track_identity_key(artist, title, filename, duration)
                decision, ctx = router.classify_row(idx, rows)
                key = decision.topic_key
                def hold(reason):
                    router.record(db, source, mid, media, track, key, "unclassified", reason)

                if (not media or not track or getattr(msg, "noforwards", False)
                        or key in (None, "unclassified", "dj_set")):
                    return hold("review_identity_or_route")
                if source == "fresh_electronic_music" and db.execute(
                        "SELECT 1 FROM fresh_bulk_queue WHERE message_id=?", (mid,)).fetchone():
                    return hold("review_prior_bulk")
                if router.duplicate_seen(db, media, track):
                    return await router.process_rows(client, db, source, rows, target, topics, False,
                                                     allowed_ids={mid})
                if any((r.get("source") == source and r.get("message_id") == mid)
                       or r.get("media_key") == media or r.get("track_key") == track for r in receipts.values()):
                    return hold("review_prior_receipt")
                if db.execute("SELECT 1 FROM release_cards WHERE source=? AND source_message_id=?",
                              (source, mid)).fetchone():
                    return hold("review_prior_card")
                cover = router.artwork_for_track(idx, rows, artist, title, filename, ctx)
                if (not cover or cover[0].get("artwork_thumbnail")
                        or not router.is_cover_message(cover[0]["message"])
                        or getattr(cover[0]["message"], "noforwards", False)):
                    return hold("review_cover")
                summary["phase"] = "route"
                live = await router.get_topic_map(client, target)
                if key not in live:
                    return hold("review_unmapped_genre")
                topic = router.publish_topic_id(live, key)
                if topic not in roots:
                    return hold("review_destination")
                await catch_up(client, target, db, router, archive_queue, receipts)
                if router.duplicate_seen(db, media, track):
                    return hold("review_new_duplicate")
                active.update(key=f"{source}:{mid}:{topic}:{media}", topic=topic, media=media, track=track)
                summary["phase"] = "pair"
                await router.process_rows(client, db, source, rows, target, live, False, allowed_ids={mid})
                require(sent == 2 and marker.exists(), "incomplete pair")

        async def checkpoint(db, source, mid, audio):
            nonlocal receipts, sent
            summary["phase"] = "readback"
            receipts = records(state)
            item = receipts[active["key"]]
            topic, card, media = active["topic"], active["card"], active["media"]
            require(item.get("target_id") == audio and item.get("card_id") == card
                    and item.get("topic_id") == topic and item.get("track_key") == active["track"]
                    and item.get("media_key") == media and item["source"] == source
                    and item["message_id"] == mid, "receipt mismatch")
            await router.check_imported_audio(client, target, topic, audio, media, "", card)
            await catch_up(client, target, db, router, archive_queue, receipts,
                           delivered=(audio, media, active["track"]))
            require(db.execute("SELECT message_id FROM target_audio WHERE media_key=? OR track_key=?",
                               (media, active["track"])).fetchall() == [(audio,)], "duplicate")
            require(cursors(db) == initial, "source drift")
            sync_db(db)
            marker.unlink()
            mirror.save("data/router.sqlite3", "data/import_receipts.json", "data/IN_PROGRESS")
            summary["verified"] += 1
            active.clear()
            sent = 0

        try:
            summary["phase"] = "connect"
            await client.connect()
            require(await client.is_user_authorized(), "authorization")
            for source in sources:
                peer = await client.get_entity(source)
                require(isinstance(peer, types.Channel) and peer.id != target_id
                        and (peer.username or "").casefold() == source.casefold()
                        and not getattr(peer, "noforwards", False), "restricted source")
                entities[source] = peer
            if mode == "publish":
                summary["phase"] = "target"
                target = await client.get_entity(router.TARGET)
                require(isinstance(target, types.Channel) and target.forum and target.id == target_id,
                        "destination")
                topics = await router.get_topic_map(client, target)
                await catch_up(client, target, db, router, archive_queue, receipts)
                stats = await drip_queue.publish(client, db, CheckedRouter, target, topics,
                                                 deadline=deadline, read_context=context,
                                                 checkpoint=checkpoint, spacing_seconds=0)
                require(not marker.exists() and not active and stats["sent"] == summary["verified"]
                        and cursors(db) == initial, "incomplete publication")
            else:
                summary["phase"] = "collect"
                stats = await drip_queue.collect(client, db, router)
                updated = cursors(db)
                require(set(updated) == set(initial) and all(updated[s] >= initial[s] for s in initial),
                        "cursor rollback")
                stats["progress"] = updated != initial
                summary.update(queued=stats["queued"], sources=len(updated))
            sync_db(db)
            mirror.save("data/router.sqlite3")
            summary.update(phase="saved", pending=stats["queue_counts"].get("pending", 0),
                           review=stats.get("reviewed", 0), unavailable=stats.get("unavailable", 0),
                           duplicates=stats.get("duplicates", 0), continuation=next_mode(mode, stats))
        except FloodPause:
            defer_clean_floodwait(mode, state, db, initial, active, sent, summary, mirror)
        finally:
            await client.disconnect()


if __name__ == "__main__":
    report = {"phase": "admission", "verified": 0}
    try:
        mode = admission(os.environ)
        asyncio.run(asyncio.wait_for(run(mode, Path(os.environ["ROUTER_STATE_DIR"]).resolve(), report),
                                     timeout=75*60))
    except BaseException as exc:
        report.update(status="STOP", error_type=type(exc).__name__)
        raise SystemExit(1) from None
    else:
        report["status"] = "DEFERRED" if report.get("phase") == "cooldown" else "OK"
    finally:
        Path(os.environ["SAFE_SUMMARY"]).write_text(json.dumps(report))
