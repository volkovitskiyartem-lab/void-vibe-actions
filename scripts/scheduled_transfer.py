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
PUBLISH_SLICE_SECONDS = 60 * 60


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


def collection_window(timestamp):
    # Fixed UTC slots matching the primary cron. A delayed event checks the
    # current slot, never an accumulated backlog of expired timer events.
    return (int(timestamp) - 23 * 60) // (4 * 3600)


def already_collected(db, mode, env, window):
    if mode != "collect" or (env.get("GITHUB_EVENT_NAME") != "schedule"
                             and env.get("COLLECTION_FALLBACK") != "true"):
        return False
    row = db.execute("SELECT value FROM drip_meta WHERE key='completed_collection_window'").fetchone()
    return bool(row and int(row[0]) >= window)


def mark_collection(db, stats, window):
    if not stats["limit_reached"]:
        db.execute("INSERT OR REPLACE INTO drip_meta(key,value) VALUES('completed_collection_window',?)",
                   (str(window),))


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


def owned_message(message, user_id):
    """Accept only messages positively identified as sent by this account."""
    return (type(user_id) is int and user_id > 0 and
            (getattr(message, "out", False) is True or
             getattr(message, "sender_id", None) == user_id))


async def inspect_pair(client, router, target, item, marker):
    """Read a bounded complete suffix. Absence alone never authorizes a retry."""
    review = ("review", None)
    card_id = item.get("card_id")
    if not card_id or not item.get("caption"):
        return review
    me = await client.get_me()
    user_id = getattr(me, "id", None)
    if type(user_id) is not int or user_id <= 0:
        return review
    card = await client.get_messages(target, ids=card_id)
    if (not card or not owned_message(card, user_id) or card.id != card_id or not getattr(card, "photo", None)
            or card.raw_text != item["caption"] or router.message_topic(card) != item["topic_id"]):
        return review
    found = None
    count = 0
    async for msg in client.iter_messages(target, min_id=card_id, limit=301):
        count += 1
        reply = getattr(getattr(msg, "reply_to", None), "reply_to_msg_id", None)
        same = router.is_audio_message(msg) and router.make_media_key(msg) == item["media_key"]
        if count > 300:
            return review
        if same or reply == card_id:
            if (found or not same or not owned_message(msg, user_id) or reply != card_id or msg.raw_text
                    or router.message_topic(msg) != item["topic_id"] or msg.id <= card_id):
                return review
            found = msg.id
    if found and item.get("target_id") in (None, found):
        return "adopt", found
    if (not found and not item.get("target_id") and item["phase"] in ("cover_sent", "cover_ready")
            and marker.get("audio_attempted") is False):
        return "resume", None
    return review


def interrupted(marker, receipts, sources, roots):
    source, mid, topic, media = marker["key"].split(":")
    mid, topic = int(mid), int(topic)
    require(source in sources and mid > 0 and topic in roots and topic == marker["topic"]
            and media and media == marker["media"] and marker["track"], "invalid marker")
    expected = dict(source=source, message_id=mid, topic_id=topic, media_key=media,
                    track_key=marker["track"])
    item = receipts.get(marker["key"], dict(expected, phase="intent"))
    require(all(item.get(k) == v for k, v in expected.items())
            and item["phase"] in ("intent", "cover_sent", "cover_ready", "audio_sent", "verified"),
            "marker mismatch")
    return item


def records(folder, allowed=None):
    items = json.loads((folder / "import_receipts.json").read_bytes())["items"]
    require(items and all(k == allowed or v.get("phase") == "verified"
                          or (v.get("phase") == "review" and v.get("interruption", {}).get("key") == k)
                          for k, v in items.items()), "pending receipt")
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
    require(set(state.glob("*IN_PROGRESS*")) <= {marker} and not list(state.glob("router.sqlite3-*")),
            "unresolved operation")
    require((state / "router.sqlite3").is_file(), "missing database")
    pending = json.loads(marker.read_bytes()) if marker.exists() else None
    receipts = records(state, pending["key"] if pending is not None else None)
    if pending is not None:
        interrupted(pending, receipts, sources, roots)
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
            summary.update(phase="offline_verified", interrupted=bool(pending), sources=len(sources), roots=18)
            return
        drip_queue.initialize(db)
        cooldown = db.execute("SELECT value FROM drip_meta WHERE key='telegram_resume_at'").fetchone()
        if cooldown and float(cooldown[0]) > time.time():
            summary.update(phase="cooldown", deferred="floodwait", resume_at=int(cooldown[0]),
                           pending=db.execute("SELECT COUNT(*) FROM drip_queue WHERE status='pending'").fetchone()[0],
                           continuation="")
            return
        if pending and mode != "publish":
            summary.update(phase="recovery_required", continuation="publish")
            return
        # Under music-router, after cooldown and interrupted pair checks.
        window = collection_window(time.time())
        if already_collected(db, mode, os.environ, window):
            remaining = drip_queue.counts(db).get("pending", 0)
            summary.update(phase="already_collected", pending=remaining,
                           continuation="publish" if remaining else "")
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
                            # Commit before the RPC. A lost response must never allow a second send.
                            intent = json.loads(marker.read_bytes())
                            require(intent["key"] == active["key"] and intent["audio_attempted"] is False,
                                    "audio already attempted")
                            atomic_json(marker, dict(intent, audio_attempted=True))
                            mirror.save("data/IN_PROGRESS")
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
                    atomic_json(marker, dict(active, started=int(time.time()), audio_attempted=False))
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

        async def recover(target, topics):
            nonlocal sent
            item = interrupted(pending, receipts, sources, roots)
            source, mid = item["source"], item["message_id"]
            topic, media, track = item["topic_id"], item["media_key"], item["track_key"]
            key = pending["key"]
            card = item.get("card_id")
            row = db.execute("SELECT status,target_message_id FROM drip_queue WHERE source=? AND message_id=?",
                             (source, mid)).fetchone()
            require(row in (("pending", None), ("sent", item.get("target_id"))), "queue conflict")
            src = await client.get_messages(entities[source], ids=mid)
            action, audio = "review", None
            if (src and src.id == mid and router.is_audio_message(src)
                    and router.make_media_key(src) == media and item.get("topic_key") in topics
                    and router.publish_topic_id(topics, item["topic_key"]) == topic):
                artist, title, duration = router.audio_metadata(src)
                if router.track_identity_key(artist, title, router.document_filename(src), duration) == track:
                    action, audio = await inspect_pair(client, router, target, item, pending)
            prior = db.execute("SELECT target_message_id FROM release_cards WHERE source=? AND source_message_id=? "
                               "AND topic_id=?", (source, mid, topic)).fetchone()
            if prior and prior != (card,):
                action = "review"
            if action == "adopt" and any(
                    k != key and (v.get("target_id") == audio or v.get("card_id") == card)
                    for k, v in receipts.items()):
                action = "review"
            if action == "resume":
                await catch_up(client, target, db, router, archive_queue, receipts)
                if (router.duplicate_seen(db, media, track) or getattr(src, "noforwards", False)
                        or row != ("pending", None) or any(
                            k != key and (v.get("media_key") == media or v.get("track_key") == track)
                            for k, v in receipts.items())):
                    action = "review"
            if action == "review":
                require(row == ("pending", None), "existing delivery conflict")
                held = dict(item, phase="review", interruption=pending, prior_phase=item["phase"])
                Receipts(state).save(key, **held)
                drip_queue.mark(db, source, mid, "unclassified")
                summary["held"] = 1
            else:
                if action == "resume":
                    require(not drip_queue.priority_active(), "priority pause")
                    active.update(pending, card=card)
                    sent = 1  # Existing cover occupies the first guarded slot.
                    journal = MirroredReceipts(state)
                    audio = await router.send_copy(
                        client, target, topic, src, False, reply_to=card, request_key=key + ":audio",
                        receipt=lambda n: journal.save(key, target_id=n, phase="audio_sent"))
                    require(sent == 2, "audio guard")
                await router.check_imported_audio(client, target, topic, audio, media, "", card)
                cursor = archive_queue.get_meta(db, "target_refresh_cursor")
                await catch_up(client, target, db, router, archive_queue, receipts,
                               delivered=(audio, media, track) if cursor < audio else None)
                require(db.execute("SELECT message_id FROM target_audio WHERE media_key=? OR track_key=?",
                                   (media, track)).fetchall() == [(audio,)], "duplicate")
                require(db.execute("SELECT target_message_id FROM processed WHERE source=? AND source_message_id=?",
                                   (source, mid)).fetchone() in (None, (audio,)), "ledger conflict")
                if not prior:
                    db.execute("INSERT INTO release_cards VALUES (?,?,?,?)", (source, mid, topic, card))
                router.record(db, source, mid, media, track, item["topic_key"], "sent", "reconciled", audio)
                drip_queue.mark(db, source, mid, "sent", audio)
                Receipts(state).save(key, target_id=audio, phase="verified")
            require(cursors(db) == initial, "source drift")
            sync_db(db)
            marker.unlink()
            mirror.save("data/router.sqlite3", "data/import_receipts.json", "data/IN_PROGRESS")
            summary.update(phase="reconciled", verified=int(action != "review"),
                           pending=drip_queue.counts(db).get("pending", 0),
                           continuation="collect")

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
                if pending:
                    summary["phase"] = "reconcile"
                    await recover(target, topics)
                    return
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
                # Persist with the same DB snapshot as the three source cursors.
                mark_collection(db, stats, window)
            sync_db(db)
            mirror.save("data/router.sqlite3")
            summary.update(phase="saved", pending=stats["queue_counts"].get("pending", 0),
                           review=stats.get("reviewed", 0), unavailable=stats.get("unavailable", 0),
                           duplicates=stats.get("duplicates", 0), continuation=next_mode(mode, stats))
        except FloodPause:
            if marker.exists():
                mirror.check()
                summary.update(phase="cooldown", deferred="floodwait", continuation="")
                return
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
