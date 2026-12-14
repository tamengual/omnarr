"""Start one eligible Storyteller alignment at a time through its admin API."""
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

import httpx

from . import live, notify, provision
from .connectors.base import ro_connect


def defaults():
    return {"enabled": False, "start": "01:00", "end": "07:00", "since": date.today().isoformat(), "per_night": 4}


def _night(now, start, end):
    """The local date the window opened, including the post-midnight part of a night."""
    clock = now.strftime("%H:%M")
    if start <= clock < end or (start > end and clock >= start):
        return now.date().isoformat()
    if start > end and clock < end:
        return (now.date() - timedelta(days=1)).isoformat()
    return None


def _inspect(db, since, pending, now):
    # A naive midnight uses the server's local UTC offset on that date, including DST.
    cutoff = datetime.fromisoformat(since).astimezone(timezone.utc).isoformat()
    with closing(ro_connect(db)) as source:
        missing = [title for uid, title in pending if not source.execute(
            "SELECT 1 FROM readaloud WHERE book_uuid=?", (uid,)).fetchone()]
        errors = source.execute("""SELECT b.uuid, b.title FROM book b JOIN readaloud r ON r.book_uuid=b.uuid
                                   WHERE r.status='ERROR' AND julianday(b.created_at)>=julianday(?)""", (cutoff,)).fetchall()
        stale_before = (now.astimezone(timezone.utc) - timedelta(days=1)).isoformat()
        active = source.execute("""SELECT r.book_uuid, b.title, julianday(r.updated_at)<julianday(?)
                                   FROM readaloud r LEFT JOIN book b ON b.uuid=r.book_uuid
                                   WHERE r.status IN ('QUEUED','PROCESSING')""", (stale_before,)).fetchall()
        stale = [(uid, title or uid) for uid, title, overdue in active if overdue]
        if len(stale) < len(active):  # Unknown update times still block.
            return errors, missing, stale, {}
        books = source.execute("""SELECT b.uuid, b.title, julianday(b.created_at) FROM book b
                                  WHERE julianday(b.created_at)>=julianday(?)
                                  AND EXISTS (SELECT 1 FROM audiobook a WHERE a.book_uuid=b.uuid AND a.missing=0)
                                  AND EXISTS (SELECT 1 FROM ebook e WHERE e.book_uuid=b.uuid AND e.missing=0)
                                  AND NOT EXISTS (SELECT 1 FROM readaloud r WHERE r.book_uuid=b.uuid)
                                  ORDER BY julianday(b.created_at), b.uuid""", (cutoff,)).fetchall()
        return errors, missing, stale, {uid: (title or uid, created) for uid, title, created in books}


def _init(con):
    con.execute("CREATE TABLE IF NOT EXISTS autoalign_errors (uuid TEXT PRIMARY KEY)")
    con.execute("CREATE TABLE IF NOT EXISTS autoalign_stale (uuid TEXT PRIMARY KEY)")
    con.execute("CREATE TABLE IF NOT EXISTS autoalign_starts (uuid TEXT PRIMARY KEY, night TEXT, pending_title TEXT)")
    if "pending_title" not in {r[1] for r in con.execute("PRAGMA table_info(autoalign_starts)")}:
        con.execute("ALTER TABLE autoalign_starts ADD COLUMN pending_title TEXT")
    con.execute("""CREATE TABLE IF NOT EXISTS autoalign_failures (
                   uuid TEXT PRIMARY KEY, night TEXT, attempts INTEGER, pending_title TEXT)""")
    if "pending_title" not in {r[1] for r in con.execute("PRAGMA table_info(autoalign_failures)")}:
        con.execute("ALTER TABLE autoalign_failures ADD COLUMN pending_title TEXT")
    con.execute("CREATE TABLE IF NOT EXISTS autoalign_login_failures (night TEXT PRIMARY KEY)")
    con.execute("""CREATE TABLE IF NOT EXISTS autoalign_refusals (
                   night TEXT, uuid TEXT, created REAL, PRIMARY KEY(night,uuid))""")
    con.execute("""CREATE TABLE IF NOT EXISTS autoalign_nights (
                   night TEXT PRIMARY KEY, posts INTEGER, refusals INTEGER DEFAULT 0,
                   transients INTEGER DEFAULT 0, warned INTEGER DEFAULT 0)""")


def _alert(cfg, state_path, message):
    notify.send(cfg, state_path, "request_attention", message, message, to_admins=True)


def _night_state(cfg, state_path, con, night):
    with con:
        con.execute("DELETE FROM autoalign_refusals WHERE night<date(?, '-1 day')", (night,))
        # Preserve usage when upgrading partway through a window.
        con.execute("""INSERT OR IGNORE INTO autoalign_nights (night,posts)
                       SELECT ?, (SELECT count(*) FROM autoalign_starts WHERE night=?)
                               + (SELECT count(*) FROM autoalign_failures WHERE night=?)""", (night, night, night))
        # Defer isolated alerts until we know the failure wasn't part of a wider outage.
        pending = con.execute("""SELECT pending_title FROM autoalign_failures
                                 WHERE night<? AND pending_title IS NOT NULL""", (night,)).fetchall()
        if pending:
            con.execute("UPDATE autoalign_failures SET pending_title=NULL WHERE night<?", (night,))
    for title, in pending:
        _alert(cfg, state_path, f"Storyteller couldn't start {title}. Omnarr will retry once on a later night.")
    return con.execute("SELECT posts,refusals FROM autoalign_nights WHERE night=?", (night,)).fetchone()


def _refused(cfg, state_path, con, uid, title, created, night, status):
    with con:
        con.execute("UPDATE autoalign_nights SET refusals=refusals+1, transients=0 WHERE night=?", (night,))
        # Keep the original order even if a refused book leaves the eligible list overnight.
        con.execute("INSERT INTO autoalign_refusals VALUES (?,?,?)", (night, uid, created))
        con.execute("""INSERT INTO autoalign_failures (uuid,night,attempts,pending_title) VALUES (?,?,1,?)
                       ON CONFLICT(uuid) DO UPDATE SET night=excluded.night, attempts=attempts+1""", (uid, night, title))
        streak = con.execute("SELECT refusals FROM autoalign_nights WHERE night=?", (night,)).fetchone()[0]
        if streak == 2:
            # At most one refusal per UUID per night. Keep prior nights' retry history.
            con.execute("DELETE FROM autoalign_failures WHERE night=? AND attempts=1", (night,))
            con.execute("UPDATE autoalign_failures SET attempts=attempts-1 WHERE night=?", (night,))
    if streak == 2:
        _alert(cfg, state_path, f"Storyteller is refusing to start books: {status}")


def _transient(cfg, state_path, con, night, posted):
    with con:
        con.execute("""UPDATE autoalign_nights SET transients=transients+1,
                       refusals=CASE WHEN ? THEN 0 ELSE refusals END WHERE night=?""", (posted, night))
        fresh = con.execute("""UPDATE autoalign_nights SET warned=1
                               WHERE night=? AND transients>=3 AND warned=0""", (night,)).rowcount
    if fresh:
        _alert(cfg, state_path, "Storyteller failed to respond three times. Omnarr will keep trying tonight.")


def _next_book(con, night, books, starts, failed):
    """After a breaker, probe newest first. Only a start ahead of the failed books
    in that order can establish that the refusals were book-specific."""
    tripped = con.execute("""SELECT night FROM autoalign_nights
                             WHERE night=date(?, '-1 day') AND refusals>=2""", (night,)).fetchone()
    order = reversed(books) if tripped else books
    uid = next((book for book in order if book not in failed and book not in starts), None)
    if uid and tripped:
        latest = con.execute("""SELECT created,uuid FROM autoalign_refusals WHERE night=?
                                ORDER BY created DESC,uuid DESC LIMIT 1""", tripped).fetchone()
        if latest and (books[uid][1], uid) > latest:
            return uid, tripped[0]
    return uid, None


def _process(cfg, state_path, con, uid, book, night, restore):
    title, created = book
    payload = {"book_uuid": uid, "night": night}
    posted = False
    try:
        with provision._storyteller(cfg) as client:
            with con:
                con.execute("UPDATE autoalign_nights SET posts=posts+1 WHERE night=?", (night,))
            posted = True
            response = client.post(f"/api/v2/books/{quote(uid, safe='')}/process")
            response.raise_for_status()
    except Exception as exc:
        live._audit(state_path, "storyteller.process", payload, f"failed: {type(exc).__name__}")
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        if isinstance(exc, provision.Failed) or status in (401, 403):
            with con:
                fresh = con.execute("INSERT OR IGNORE INTO autoalign_login_failures VALUES (?)", (night,)).rowcount
            if fresh:
                _alert(cfg, state_path, "Storyteller admin login failed. Check Connections. Omnarr will retry next night.")
        elif posted and status is not None:
            _refused(cfg, state_path, con, uid, title, created, night, status)
        elif isinstance(exc, (httpx.HTTPError, ValueError, OSError)):
            _transient(cfg, state_path, con, night, posted)
        else:
            raise
        return
    with con:
        con.execute("UPDATE autoalign_nights SET refusals=0, transients=0 WHERE night=?", (night,))
        con.execute("INSERT INTO autoalign_starts (uuid,night,pending_title) VALUES (?,?,?)", (uid, night, title))
        if restore:
            con.execute("""INSERT INTO autoalign_failures (uuid,night,attempts)
                           SELECT uuid,night,1 FROM autoalign_refusals WHERE night=?
                           ON CONFLICT(uuid) DO UPDATE SET attempts=attempts+1""", (restore,))
            con.execute("DELETE FROM autoalign_refusals WHERE night=?", (restore,))
    live._audit(state_path, "storyteller.process", payload, "ok")
    return uid


def run(cfg, state_path, options, now=None):
    if not options.get("enabled"):
        return
    opts = {**defaults(), **options}
    now = now or datetime.now()
    night = _night(now, opts["start"], opts["end"])
    if not night:
        return
    source = cfg.source("storyteller")
    if not source or not source.get("db"):
        return
    with closing(sqlite3.connect(state_path)) as con:
        _init(con)
        posts, refusals = _night_state(cfg, state_path, con, night)
        pending = con.execute("SELECT uuid,pending_title FROM autoalign_starts WHERE pending_title IS NOT NULL").fetchall()
        errors, missing, stale, books = _inspect(source["db"], opts["since"], pending, now)
        # Only the very next in-window check can report a missing start, even if
        # Storyteller is busy or the nightly quota has already been reached.
        if pending:
            with con:
                con.executemany("UPDATE autoalign_starts SET pending_title=NULL WHERE uuid=?", [(u,) for u, _ in pending])
            for title in missing:
                _alert(cfg, state_path, f"Storyteller accepted {title} but never started it")
        for uid, title in errors:
            with con:
                fresh = con.execute("INSERT OR IGNORE INTO autoalign_errors VALUES (?)", (uid,)).rowcount
            if fresh:
                _alert(cfg, state_path, f"Storyteller couldn't align {title}")
        for uid, title in stale:
            with con:
                fresh = con.execute("INSERT OR IGNORE INTO autoalign_stale VALUES (?)", (uid,)).rowcount
            if fresh:
                _alert(cfg, state_path, f"Storyteller has been working on {title} for over a day")
        if not books or not all(source.get(k) for k in ("url", "admin_user", "admin_password")):
            return
        if con.execute("SELECT 1 FROM autoalign_login_failures WHERE night=?", (night,)).fetchone():
            return
        if posts >= opts["per_night"] or refusals >= 2:
            return
        # Allow for a delay before Storyteller writes its row. A missing row from a
        # previous night must neither block the queue forever nor trigger a duplicate.
        starts = dict(con.execute("SELECT uuid, night FROM autoalign_starts"))
        if any(starts.get(book) == night for book in books):
            return
        failed = {r[0] for r in con.execute("""SELECT uuid FROM autoalign_errors UNION ALL
                                              SELECT uuid FROM autoalign_failures WHERE night>=? OR attempts>=2""", (night,))}
        uid, restore = _next_book(con, night, books, starts, failed)
        if uid:
            return _process(cfg, state_path, con, uid, books[uid], night, restore)
