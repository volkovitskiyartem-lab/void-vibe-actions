"""Approved pairs via the existing router, checkpointed one at a time."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path

SCOPE_STATE_REF = "ddae4746bf5b5ba7aeac85083f4fcda1aec1732a"
STATE_REF = "ffb60c2561614dab55f4cb88e987731ce6597b70"
REPORT_REF = "30992cf18c3d585b0075358fd817e54ede8a63ca"
REPORT_HASH = "9794e294042061e417865c205519d94d8dbcc579a3df267a37cbf7e710859177"
SCOPE_HASH = "62e05c70229bed5accdc21afd3266fbd7cf98f4204a4d9dda4107e4b071c0ab9"
TOPIC_KEY = "melodic_techno"
SOURCE, TOPIC_ID = None, None
phase = "guards"
sent_requests = 0
verified_pairs = 0
rejections = {}
flood_wait_seconds = None

class PilotBlocked(RuntimeError):
    pass

def reject(reason):
    rejections[reason] = rejections.get(reason, 0) + 1

def require(ok, reason):
    if not ok:
        raise PilotBlocked(reason)

def digest(data):
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True,
                                      separators=(",", ":")).encode()).hexdigest()

# Selection is deterministic against REPORT_HASH. No live authorization for 50.
TEN_STATE = "716a64f1e45ecacbecdc26e6cf1bb030784528bf"
TEN_LIST = "54b8ed54912938457e2bad4fb22aa3c4836ed5d95e68280abcdd64d8c7587dc3"
FIFTY_LIST = "387832727bd831129b34ccd9217c53cb268c90a88d188b826f5f2c0882517d98"


def reviewed_windows(candidates, stage):
    require(stage in ("ten", "fifty"), "unknown batch")
    start, size, expected = (1, 10, TEN_LIST) if stage == "ten" else (11, 50, FIFTY_LIST)
    items = candidates[start:start + size]
    require(len(items) == size and digest(items) == expected, "batch list drift")
    require(len({x["source_message_id"] for x in items}) == size, "repeated candidate")
    return [items[i:i + 17] for i in range(0, size, 17)]


def admission(env):
    approval = env.get("PILOT_APPROVAL")
    if "BATCH_STAGE" not in env:
        require(approval == SCOPE_HASH, "approval")
        return STATE_REF
    require(env["BATCH_STAGE"] == "ten" and approval == TEN_LIST
            and env.get("BATCH_RIGHTS") == "true" and env.get("GITHUB_RUN_ATTEMPT") == "1"
            and env.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and env.get("GITHUB_REF") == "refs/heads/main"
            and env.get("GITHUB_REPOSITORY") == "volkovitskiyartem-lab/void-vibe-actions"
            and env.get("ARCHIVE_RETENTION_CHECKS") == env.get("IMPORT_RECEIPTS") == "true",
            "batch approval")
    return TEN_STATE


def window_limit(count, published_today, window, daily):
    require(1 <= count <= window and 0 <= published_today <= daily - count,
            "window or daily limit")


def reconcile_verified_key(db, expected, observed):
    """Keep a receipt's filename key only for independently observed, identical media."""
    audio, media, track = expected
    require(observed == expected and media and track, "verified media changed or missing")
    row = db.execute("SELECT media_key,track_key FROM target_audio WHERE message_id=?",
                     (audio,)).fetchone()
    require(row and row[0] == media and row[1] in ("", track), "target key conflict")
    if row[1] == "":
        cur = db.execute("UPDATE target_audio SET track_key=? "
                         "WHERE message_id=? AND media_key=? AND track_key=''",
                         (track, audio, media))
        require(cur.rowcount == 1, "target key not retained")
        db.commit()


async def catch_up(client, target, db, router, archive, receipts, delivered=None):
    """Read through the captured forum head, including any posts before our last audio."""
    from paused_target_dedupe_refresh import (
        HistoryOnly, cooldown, meta, snapshot, prefix_signature, protected_signature,
    )
    head = await client.get_messages(target, limit=1)
    require(head and type(head[0].id) is int, "target head")
    last = head[0].id
    cursor = meta(db, "target_refresh_cursor")
    require(type(cursor) is int and 0 < cursor <= last and not cooldown(db), "target cursor")
    ahead = db.execute("SELECT message_id, media_key, track_key FROM target_audio "
                       "WHERE message_id>? LIMIT 2", (cursor,)).fetchall()
    expected = delivered
    if delivered is not None:
        require(not ahead and cursor < delivered[0] <= last, "unexpected delivery position")
    if ahead:
        # The accepted single-track pilot wrote its own verified audio ahead of the scan.
        require(len(ahead) == 1 and ahead[0][0] <= last, "unexplained target entries")
        audio, media, track = ahead[0]
        matches = [v for v in receipts.values() if v.get("target_id") == audio]
        require(len(matches) == 1, "target receipt")
        rec = matches[0]
        require(rec.get("phase") == "verified" and rec.get("source") == SOURCE
                and rec.get("topic_id") == TOPIC_ID and rec.get("media_key") == media
                and rec.get("track_key") == track and rec.get("card_id")
                and db.execute("SELECT 1 FROM processed WHERE source=? AND source_message_id=? "
                               "AND target_message_id=? AND media_key=? AND track_key=? AND status='sent'",
                               (SOURCE, rec["message_id"], audio, media, track)).fetchone(),
                "unproven target entry")
        await router.check_imported_audio(client, target, TOPIC_ID, audio, media, "", rec["card_id"])
        expected = ahead[0]
    prefix = prefix_signature(db, cursor)
    protected = protected_signature(db)
    class CheckedHistory(HistoryOnly):
        observed = None

        async def iter_messages(self, *args, **kwargs):
            async for msg in super().iter_messages(*args, **kwargs):
                if expected and msg.id == expected[0]:
                    require(router.is_audio_message(msg), "missing verified audio")
                    artist, title, duration = router.audio_metadata(msg)
                    key = router.track_identity_key(artist, title, router.document_filename(msg), duration)
                    self.observed = (msg.id, router.make_media_key(msg), key)
                yield msg

    if last > cursor:
        history = CheckedHistory(client, target, last)
        require(await archive.refresh_target(history, db, target, router, limit=300, budget=60),
                "target delta incomplete")
        if expected:
            reconcile_verified_key(db, expected, history.observed)
    require(meta(db, "target_refresh_cursor") == last, "target gap")
    result = snapshot(db)
    require(result["protected"] == protected
            and prefix_signature(db, cursor) == prefix, "target gap or ledger drift")
    if expected:
        require(db.execute("SELECT * FROM target_audio WHERE message_id=?", (expected[0],)).fetchone()
                == expected, "prior pair changed")
    return last


async def validate_current_pair(client, router, source, row, cover):
    """Recheck both source objects after pacing without rereading overlapping history."""
    ids = [row["id"], cover["id"]]
    messages = await client.get_messages(source, ids=ids)
    require(messages and len(messages) == 2, "source pair missing")
    for mid, original, msg in zip(ids, [row["message"], cover["message"]], messages):
        require(msg and msg.id == mid and not getattr(msg, "noforwards", False)
                and getattr(getattr(msg, "peer_id", None), "channel_id", None) == source.id
                and getattr(msg, "edit_date", None) == getattr(original, "edit_date", None),
                "source pair changed")
        for kind in ("document", "photo"):
            require(getattr(getattr(msg, kind, None), "id", None) ==
                    getattr(getattr(original, kind, None), "id", None), "media changed")
    require(router.is_audio_message(messages[0]) and router.is_cover_message(messages[1])
            and router.make_media_key(messages[0]) == router.make_media_key(row["message"]),
            "pair identity changed")
    row["message"], cover["message"] = messages


def read_scope(path, stage=None):
    raw = path.read_bytes()
    require(hashlib.sha256(raw).hexdigest() == REPORT_HASH, "report hash")
    report = json.loads(raw)
    require(len(report["sources"]) == 3 and not report.get("blocked")
            and all(s["complete_to_captured_latest"] for s in report["sources"]), "report incomplete")
    global SOURCE, TOPIC_ID
    source = report["sources"][1]
    SOURCE = source["source"]
    TOPIC_ID = json.loads(Path("FORUM_COMPACT_ROUTING.json").read_text())["root_topic_ids"]["MELODIC / PROGRESSIVE"]
    items = sorted((i for i in source["items"] if i["status"] == "candidate"
                    and i["topic_key"] == TOPIC_KEY and i["topic_id"] == TOPIC_ID
                    and i.get("artist") and i.get("title")
                    and 0 < (i.get("duration_seconds") or 0) < 1200),
                   key=lambda i: i["source_message_id"])
    if stage is not None:
        windows = reviewed_windows(items, stage)
        require(stage == "ten" and len(windows) == 1, "stage not released")
        return windows[0]
    items = items[:10]
    scope = {"schema": 1, "source": SOURCE, "topic_key": TOPIC_KEY, "topic_id": TOPIC_ID,
             "max_tracks": 1, "candidates": items, "state": SCOPE_STATE_REF,
             "report_ref": REPORT_REF, "report_sha256": REPORT_HASH}
    require(len(items) == 10 and digest(scope) == SCOPE_HASH, "scope changed")
    return items

async def read_candidate_context(client, source, items, to_row, before, after):
    """Read the union of the already approved candidate neighborhoods once."""
    mids = sorted({i["source_message_id"] for i in items})
    require(1 <= len(mids) == len(items) <= 17, "candidate scope")
    lo, hi = max(1, mids[0] - before), mids[-1] + after
    require(hi - lo + 1 <= (165 if len(items) == 10 else 240), "candidate context cap")
    require(all(b - a <= before + after + 1 for a, b in zip(mids, mids[1:])),
            "disconnected candidate context")
    rows = []
    last = lo - 1
    async for msg in client.iter_messages(source, min_id=lo - 1, max_id=hi + 1,
                                          reverse=True, limit=hi - lo + 1, wait_time=1.0):
        mid = getattr(msg, "id", None)
        require(type(mid) is int and last < mid <= hi, "candidate history order or bound")
        require(getattr(getattr(msg, "peer_id", None), "channel_id", None) == source.id,
                "candidate history peer")
        require(bool(getattr(msg, "date", None)), "candidate history date")
        rows.append(to_row(msg))
        last = mid
    return {mid: [row for row in rows if max(1, mid-before) <= row["id"] <= mid+after]
            for mid in mids}

class StateMirror:
    def __init__(self, root, expected):
        self.root = root
        self.expected = expected

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args],
                              check=True, text=True, capture_output=True,
                              timeout=30).stdout.strip()

    def check(self):
        require(self.git("branch", "--show-current") == "router-state", "branch")
        require(self.git("rev-parse", "HEAD") == self.expected, "local state drift")
        require(self.git("ls-remote", "origin", "refs/heads/router-state").split()[0]
                == self.expected, "remote state drift")

    def save(self, *files):
        self.check()
        self.git("add", "-f", "--", *files)
        changes = self.git("diff", "--cached", "--name-only").splitlines()
        require(set(changes).issubset(set(files)), "unexpected staged change")
        if not changes:
            return
        self.git("commit", "-qm", "Checkpoint approved transfer pair")
        new = self.git("rev-parse", "HEAD")
        self.git("push", "--quiet", "origin", "HEAD:refs/heads/router-state")
        self.expected = new
        self.check()

async def run():
    global phase, sent_requests, verified_pairs
    state_ref = admission(os.environ)
    stage = os.environ.get("BATCH_STAGE")
    approval = os.environ["PILOT_APPROVAL"]
    require(os.environ.get("MUSIC_TRANSFER_PAUSED") == "true"
            and os.environ.get("FORUM_MASS_ENABLED") == "false"
            and os.environ.get("ROUTER_PAUSED", "").lower() != "true", "pause")
    state = Path(os.environ["ROUTER_STATE_DIR"]).resolve()
    mirror = StateMirror(state.parent, state_ref)
    mirror.check()
    items = read_scope(Path(os.environ["PILOT_REPORT"]), stage)
    limit = len(items) if stage else 1
    markers = ("IN_PROGRESS", "MAINTENANCE_IN_PROGRESS.json", "PAIRING_IN_PROGRESS.json",
               "AUDIO_RESTORE_IN_PROGRESS.json", "CAPTION_CLEANUP_IN_PROGRESS.json")
    require(not list(state.glob("*IN_PROGRESS*")) and not any((state / m).exists() for m in markers), "interrupted job")
    marker = state / "IN_PROGRESS"
    require(not any((state / ("router.sqlite3" + s)).exists()
                    for s in ("-wal", "-shm", "-journal")), "database sidecar")
    receipts = json.loads((state / "import_receipts.json").read_text())["items"]
    require(all(v.get("phase") == "verified" for v in receipts.values()), "pending receipt")

    from telethon import TelegramClient, types, functions
    from telethon.sessions import StringSession
    from telethon.errors import FloodWaitError
    from telegram_safe_migration import connection_settings
    from telegram_guard import main as telegram_guard
    from forum_topic_policy import load_policy
    from import_receipts import Receipts, atomic_json
    import music_router as router
    import archive_queue
    import drip_queue
    from source_incremental_audit import stamp

    logging.disable(logging.CRITICAL)
    telegram_guard()
    require(router.compact_enabled() and TOPIC_ID in load_policy()["root_topic_ids"].values(), "routing")
    require(json.loads((router.BASE_DIR / "ARCHIVE_CONTROL.json").read_text()).get("paused") is False,
            "archive pause")
    chat_id = json.loads((state / "forum-legacy-audit-checkpoint.json").read_text())["chat_id"]

    class BoundedClient(TelegramClient):
        async def _call(self, sender, request, *args, **kwargs):
            global sent_requests, flood_wait_seconds
            requests = request if isinstance(request, (tuple, list)) else [request]
            for req in requests:
                if isinstance(req, functions.messages.SendMediaRequest):
                    require(marker.exists() and verified_pairs < limit and sent_requests < 2 * (verified_pairs + 1), "send cap")
                    sent_requests += 1
            try:
                return await super()._call(sender, request, *args, **kwargs)
            except FloodWaitError as exc:
                flood_wait_seconds = int(exc.seconds)
                raise PilotBlocked("FLOODWAIT; stop without retry") from None

    class DurableReceipts(Receipts):
        def save(self, key, **values):
            result = super().save(key, **values)
            mirror.save("data/import_receipts.json")
            return result

    router.Receipts = DurableReceipts
    session, api_id, api_hash = connection_settings()
    client = BoundedClient(StringSession(session), api_id, api_hash,
                           request_retries=0, connection_retries=0, auto_reconnect=False,
                           raise_last_call_error=True,
                           flood_sleep_threshold=0, timeout=10, receive_updates=False)
    db = sqlite3.connect(state / "router.sqlite3")
    try:
        db.execute("PRAGMA synchronous=FULL")
        require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "database")
        cursors = db.execute("SELECT * FROM import_cursors ORDER BY source").fetchall()
        require(archive_queue.get_meta(db, "active", False) is False, "archive active")
        require(len(cursors) == 3, "source cursors")
        window_limit(limit, drip_queue.published_today(db), drip_queue.MAX_TRACKS_PER_WINDOW,
                     drip_queue.MAX_TRACKS_PER_DAY)
        phase = "preflight"
        async with asyncio.timeout(210):
            phase = "connect"
            await client.connect()
            phase = "authorization"
            require(await client.is_user_authorized(), "authorization")
            phase = "target_identity"
            target = await client.get_entity(router.TARGET)
            require(isinstance(target, types.Channel) and target.forum and target.id == chat_id,
                    "target identity")
            phase = "source_identity"
            source = await client.get_entity(SOURCE)
            require(isinstance(source, types.Channel) and
                    (getattr(source, "username", "") or "").casefold() == SOURCE.casefold()
                    and source.id != target.id and not getattr(source, "noforwards", False),
                    "source identity or forwarding restriction")
            phase = "target_route"
            topics = await router.get_topic_map(client, target)
            require(router.publish_topic_id(topics, TOPIC_KEY) == TOPIC_ID, "target route")
            phase = "target_dedup_refresh"
            await catch_up(client, target, db, router, archive_queue, receipts)
            phase = "candidate_history"
            neighborhoods = await read_candidate_context(client, source, items, router.msg_to_row,
                                                         drip_queue.CONTEXT_BEFORE, drip_queue.CONTEXT_AFTER)

        for position, candidates in enumerate([[item] for item in items] if stage else [items]):
            if position and verified_pairs:
                phase = "spacing"
                await asyncio.sleep(120)
            async with asyncio.timeout(210):
                if position:
                    phase = "refresh_before_pair"
                    await catch_up(client, target, db, router, archive_queue, receipts)
                    topics = await router.get_topic_map(client, target)
                    require(router.publish_topic_id(topics, TOPIC_KEY) == TOPIC_ID, "route drift")
                phase = "candidate_selection"
                selected = None
                for item in candidates:
                    mid = item["source_message_id"]
                    if any(db.execute(q, (SOURCE, mid)).fetchone() for q in (
                        "SELECT 1 FROM processed WHERE source=? AND source_message_id=?",
                        "SELECT 1 FROM drip_queue WHERE source=? AND message_id=?",
                        "SELECT 1 FROM archive_queue WHERE source=? AND message_id=?")):
                        reject('existing_ledger')
                        continue
                    if any(v.get("source") == SOURCE and v.get("message_id") == mid
                           for v in receipts.values()):
                        reject('existing_receipt')
                        continue
                    rows = neighborhoods[mid]
                    idx = next((j for j, row in enumerate(rows) if row["id"] == mid), None)
                    if idx is None:
                        reject('source_message_unavailable')
                        continue
                    row = rows[idx]
                    msg = row["message"]
                    if not router.is_audio_message(msg) or getattr(msg, "noforwards", False):
                        reject('source_audio_or_restriction')
                        continue
                    if getattr(getattr(msg, "peer_id", None), "channel_id", None) != source.id:
                        reject('peer_mismatch')
                        continue
                    if stamp(msg)["date_msk"] != item["source_date"] or any(
                        row.get(k) != item.get(v) for k, v in (
                            ("artist", "artist"), ("title", "title"), ("filename", "filename"),
                            ("duration", "duration_seconds"))):
                        reject('metadata_changed')
                        continue
                    performer, title, duration = router.audio_metadata(msg)
                    media = router.make_media_key(msg)
                    track = router.track_identity_key(performer, title, router.document_filename(msg), duration)
                    if (not media or not track or router.duplicate_seen(db, media, track)
                            or any(r.get("media_key") == media or r.get("track_key") == track
                                   for r in receipts.values())):
                        reject('duplicate_or_missing_identity')
                        continue
                    phase = "candidate_classification"
                    decision, context = router.classify_row(idx, rows)
                    phase = "candidate_selection"
                    if decision.topic_key != TOPIC_KEY or router.publish_topic_id(topics, decision.topic_key) != TOPIC_ID:
                        reject('route_changed')
                        continue
                    phase = "candidate_artwork"
                    cover = router.artwork_for_track(idx, rows, performer, title, router.document_filename(msg), context)
                    phase = "candidate_selection"
                    if not cover or cover[0].get("artwork_thumbnail") or not router.is_cover_message(cover[0]["message"]):
                        reject('cover_missing_or_invalid')
                        continue
                    if getattr(cover[0]["message"], "noforwards", False):
                        reject('cover_restricted')
                        continue
                    if db.execute("SELECT 1 FROM release_cards WHERE source=? AND source_message_id=?",
                                  (SOURCE, mid)).fetchone():
                        reject('existing_release_card')
                        continue
                    selected = (row, idx, rows, decision, context, cover[0], media, track)
                    break
                if selected is None and stage:
                    continue
                require(selected is not None, "no eligible complete pair in approved scope")
                if position:
                    phase = "source_pair_recheck"
                    await validate_current_pair(client, router, source, selected[0], selected[5])
                phase = "target_final_head"
                last = await client.get_messages(target, limit=1)
                require(last and last[0].id == archive_queue.get_meta(db, "target_refresh_cursor", 0),
                        "target drift")
            row, idx, rows, decision, context, cover, media, track = selected
            mid = row["id"]
            prepared = {"cover_source_id": cover["id"], "caption": router.presentation_caption(row, context)}
            require(prepared["caption"].strip(), "empty presentation")
            window_limit(1, drip_queue.published_today(db), drip_queue.MAX_TRACKS_PER_WINDOW,
                         drip_queue.MAX_TRACKS_PER_DAY)
            phase = "state_final_check"
            mirror.check()
            phase = "durable_intent"
            atomic_json(marker, {"schema":1, "scope":approval, "source":SOURCE,
                                "source_id":source.id, "message_id":mid, "target_id":target.id,
                                "topic_id":TOPIC_ID, "cover_id":cover["id"], "media_key":media,
                                "track_key":track, "started":datetime.now(timezone.utc).isoformat()})
            mirror.save("data/IN_PROGRESS")
            phase = "single_track"
            async with asyncio.timeout(120):
                audio_id, card_id = await router.publish_track(client, db, SOURCE, row, idx, rows,
                        target, TOPIC_ID, decision, context, False, prepared)
            require(type(audio_id) is int and type(card_id) is int and sent_requests == 2 * (verified_pairs + 1),
                    "pair or send count")
            phase = "readback"
            async with asyncio.timeout(30):
                await router.check_imported_audio(client, target, TOPIC_ID, audio_id, media, "", card_id)
            phase = "verify_receipt"
            receipts = json.loads((state / "import_receipts.json").read_text())["items"]
            pair = receipts.get(f"{SOURCE}:{mid}:{TOPIC_ID}:{media}", {})
            require(pair.get("phase") == "verified" and pair.get("card_id") == card_id
                    and pair.get("target_id") == audio_id and pair.get("track_key") == track,
                    "receipt mismatch")
            phase = "index_delivered_pair"
            async with asyncio.timeout(90):
                await catch_up(client, target, db, router, archive_queue, receipts,
                               delivered=(audio_id, media, track))
            require(db.execute("SELECT message_id,media_key,track_key FROM target_audio "
                               "WHERE media_key=? OR track_key=?", (media, track)).fetchall()
                    == [(audio_id, media, track)], "audio index mismatch")
            router.record(db, SOURCE, mid, media, track, TOPIC_KEY, "sent",
                          "approved_batch" if stage else "approved_single_track_pilot", audio_id)
            db.execute("INSERT INTO drip_queue(source,message_id,source_date,status,target_message_id,updated_at)"
                       " VALUES (?,?,?,'sent',?,?)", (SOURCE, mid, row["message"].date.astimezone(timezone.utc).isoformat(),
                                                    audio_id, datetime.now(timezone.utc).isoformat()))
            db.commit()
            require(db.execute("SELECT * FROM import_cursors ORDER BY source").fetchall() == cursors,
                    "source cursor changed")
            require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "final database")
            require(db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0,
                    "checkpoint busy")
            db.close()
            db = None
            phase = "commit_verified_state"
            marker.unlink()
            mirror.save("data/router.sqlite3", "data/import_receipts.json", "data/IN_PROGRESS")
            verified_pairs += 1
            if position + 1 < limit:
                db = sqlite3.connect(state / "router.sqlite3")
                db.execute("PRAGMA synchronous=FULL")
        require(verified_pairs == limit, "partial batch; review rejections")
        phase = "verified"
    finally:
        if db is not None:
            db.close()
        await client.disconnect()

if __name__ == "__main__":
    output = Path(os.environ["PILOT_SUMMARY"])
    try:
        asyncio.run(run())
    except BaseException as exc:
        output.write_text(json.dumps({"status":"STOP", "phase":phase,
                                      "error_type":type(exc).__name__,
                                      "reason":str(exc) if isinstance(exc, PilotBlocked) else None,
                                      "candidate_rejections":rejections,
                                      "flood_wait_seconds":flood_wait_seconds,
                                      "tracks":verified_pairs, "media_requests":sent_requests}))
        raise SystemExit(1) from None
    output.write_text(json.dumps({"status":"VERIFIED", "tracks":verified_pairs, "media_requests":sent_requests,
                                  "source_cursors_advanced":0}))
