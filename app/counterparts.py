"""Queue the missing ebook or audiobook from the current public library snapshot."""
import json
import logging
import re
import time
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from typing import NamedTuple

from . import normalize, notify, search, wanted

log = logging.getLogger("omnarr.counterparts")
DEFAULTS = {"enabled": False, "per_day": 3, "backfill": True, "max_open": 10}
OTHER = {"ebook": "audiobook", "audiobook": "ebook"}
GARBAGE = re.compile(r"http|www\.|\.com/", re.I)
FOLDER = re.compile(r"extras|bonus(?: material)?|audio|(?:disc|cd|part)\s+\d+|unknown|untitled", re.I)
SAMPLE = re.compile(r"(?:\(sample\)|-\s*sample)$", re.I)
NON_BOOK_AUTHORS = {"the great courses", "audible originals", "audible studios"}
SET_NAME = re.compile(r"(?:(?:the|an?)\s+)?(?:(.+?)\s+)?(?:quintet|quartet|sextet|omnibus)", re.I)
NON_BOOK = {
    "audiobook": re.compile(r"\b(?:audible (?:sessions|originals?)|lecture|interview|podcast|great courses|the daily show)\b", re.I),
    "ebook": re.compile(r"\b(?:manual|handbook|textbook|travel guide|lonely planet|rick steves|dictionary|workbook|"
                        r"usmle|cookbook|recipes|principles of\b.*\b(?:medical|clinical)|clinical anatomy)\b|"
                        r"\(\d+(?:st|nd|rd|th) edition\)", re.I),
}
BOOK_SOURCES = {"calibre", "abs", "storyteller", "bookbridge", "manual_pairs", "komga"}
DAY = 86400
SCHEMA = """CREATE TABLE IF NOT EXISTS counterparts (
    work_id TEXT PRIMARY KEY, title TEXT, author TEXT, have TEXT, want TEXT,
    first_seen REAL, queued REAL, wanted_id INTEGER, skipped TEXT, backlog INTEGER NOT NULL)"""


def _added(value, now):
    if value:
        try:
            return float(value)
        except ValueError:
            try:
                return datetime.fromisoformat(value).timestamp()
            except ValueError:
                pass
    return now


class _Book(NamedTuple):
    title: str
    authors: normalize.Credits
    volume: normalize.VolumeNumber | None
    year: int | None


def _series_set(title, series):
    match = SET_NAME.fullmatch(title)
    if not match:
        return False
    name = match[1] or ""
    if not series:
        # With no series metadata, only infer simple names like "The Shadow Quintet".
        return len(name.split()) <= 1
    return not name or normalize.series_key(series) in (normalize.series_key(name), normalize.series_key(title))


def _snapshot(index_path, now):
    """Derive the health check, ownership lookup and candidates from one index."""
    pairs = 0
    owned = defaultdict(set)
    eligible = []
    with closing(search.connect(index_path)) as index:
        stats = index.execute("SELECT v FROM meta WHERE k='stats'").fetchone()
        stats = json.loads(stats["v"]) if stats else {}
        errors = sorted(BOOK_SOURCES.intersection(stats.get("errors") or {}))
        if stats.get("errors") is None or errors:
            reason = ", ".join(errors) if errors else "missing index stats"
            log.warning("Skipping automatic book requests due to index errors: %s", reason)
            return None, None, None, None, errors
        available = {c[1] for c in index.execute("PRAGMA table_info(works)")}
        optional = [c if c in available else f"NULL AS {c}"
                    for c in ("duration", "year", "series", "narrators", "description")]
        columns = ", ".join([*optional, wanted._match_columns(index)])
        for r in index.execute(f"""SELECT id, title, authors, formats, added, hidden, adult, {columns}
                                   FROM works WHERE kind='book'"""):
            formats = OTHER.keys() & set(json.loads(r["formats"] or "[]"))
            if len(formats) == 2:
                pairs += 1
            if not formats or r["hidden"] or r["adult"]:
                continue
            title = (r["title"] or "").strip()
            if (not title or len(title) > 150 or GARBAGE.search(title)
                    or FOLDER.fullmatch(title) or SAMPLE.search(title) or _series_set(title, r["series"])
                    or wanted.JUNK.search(title) or wanted.MULTI_BOOK.search(title)):
                continue
            # Display cleanup can remove a parenthetical such as "(Complete Series)".
            if any(fmt in formats and (wanted.MULTI_BOOK.search(raw or "") or SAMPLE.search(raw or ""))
                   for fmt, raw in json.loads(r["raw_titles"])):
                continue
            credits = "; ".join(a for a in json.loads(r["authors"] or "[]") if a)
            if any(name.casefold() in NON_BOOK_AUTHORS for name, _ in normalize._credits(credits)):
                continue
            keys = normalize.author_keys(credits)
            books = {fmt: _Book(title, keys, wanted._volume(r, (fmt,)), r["year"]) for fmt in formats}
            for fmt, book in books.items():
                for token in keys.tokens:
                    owned[fmt, token].add(book)
            if len(formats) != 1 or wanted.FOREIGN.search(title):
                continue
            have = formats.pop()
            author = normalize.primary_author(credits)
            if not author or NON_BOOK[have].search(title):
                continue
            if have == "audiobook":
                description = (r["description"] or "").casefold()
                if ((r["duration"] is not None and r["duration"] < 7200)
                        or "full cast" in (r["narrators"] or "").casefold()
                        or "exclusively on audible" in description or "audible original" in description):
                    continue
            book = books[have]
            if book.volume and book.volume.explicit and normalize.volume_number(title) != book.volume:
                title += f", Vol. {book.volume.value}"
            eligible.append((r["id"], title, author, have, _added(r["added"], now), book))
    return pairs, stats.get("built_at"), owned, eligible, errors


def _same_main_title(a, b):
    if not a.year or a.year != b.year:
        return False
    short, long = sorted((a.title, b.title), key=len)
    head, colon, subtitle = long.partition(":")
    return bool(colon and head.strip().casefold() == short.casefold() and not normalize.GRAPHIC_NOVEL.search(subtitle))


def _have_elsewhere(owned, want, book):
    # A candidate has only the other format, so matches necessarily belong to another work.
    matches = set()
    for token in book.authors.tokens:
        matches.update(owned.get((want, token), ()))
    variants = normalize.variants(book.title)
    return any(book.authors.agrees(other.authors) and normalize.volumes_agree(book.volume, other.volume)
               and (_same_main_title(book, other)
                    or normalize.similarity(variants, normalize.variants(other.title)) >= normalize.THRESHOLD)
               for other in matches)


def _request_keys(title, fmt):
    # Only the requested title survives removal. Use the same information within a
    # batch so identical display titles cannot claim the same wanted row twice.
    variants = normalize.variants(title) or [title.strip().casefold()]
    return [(fmt, key) for key in variants], normalize.volume_number(title)


def _requested(history, keys, volume):
    # Two numbered volumes can share a stripped title, e.g. "Aincrad".
    return any(normalize.volumes_agree(volume, previous) for key in keys for previous in history.get(key, ()))


def _index_alert(con, errors, now, cfg, state_path):
    """Track one continuous interruption, even if the failing book source changes."""
    if not errors:
        con.execute("DELETE FROM settings WHERE k='counterpart_index_pause'")
        return
    row = con.execute("SELECT v FROM settings WHERE k='counterpart_index_pause'").fetchone()
    if not row:
        con.execute("INSERT INTO settings VALUES ('counterpart_index_pause', ?)", (str(now),))
    elif row[0] != "notified" and now - float(row[0]) >= DAY:
        message = f"Automatic book requests paused for 24 hours due to index errors in {', '.join(errors)}."
        notify.send(cfg, state_path, "request_attention", message, message, to_admins=True)
        con.execute("UPDATE settings SET v='notified' WHERE k='counterpart_index_pause'")


def _paused(con, pairs, build, now, cfg, state_path):
    """Keep the last good baseline until recovery or three stable days of fresh builds."""
    settings = dict(con.execute("SELECT k,v FROM settings WHERE k IN ('counterpart_pairs','counterpart_pause')"))
    previous = int(settings.get("counterpart_pairs", 0))
    pause = json.loads(settings.get("counterpart_pause", "{}"))
    if pairs is None and not pause:
        return True
    if pairs is None or pairs * 10 < previous * 9:
        if not pause:
            pause = {"start": now}
        if now - pause["start"] >= DAY and not pause.get("notified"):
            message = f"Automatic book requests paused for 24 hours after paired books fell by more than 10% from {previous}."
            notify.send(cfg, state_path, "request_attention", message, message, to_admins=True)
            pause["notified"] = True
        if pairs is None:
            pause.pop("anchor", None)  # an unhealthy build interrupts the stability period
        elif "anchor" not in pause or abs(pairs - pause["anchor"]) * 100 > pause["anchor"] * 2:
            pause.update(anchor=pairs, stable_since=now, build=build)
        elif (build is None or build != pause["build"]) and now - pause["stable_since"] >= 3 * DAY:
            log.info("Resuming automatic book requests with %d stable pairs (previously %d)", pairs, previous)
            pause = {}
        elif build is not None:
            pause["build"] = build
        if pause:
            con.execute("INSERT OR REPLACE INTO settings VALUES ('counterpart_pause', ?)", (json.dumps(pause),))
            if pairs is not None:
                log.warning("Skipping automatic book requests: paired books fell from %d to %d", previous, pairs)
            return True
    con.execute("DELETE FROM settings WHERE k='counterpart_pause'")
    con.execute("INSERT OR REPLACE INTO settings VALUES ('counterpart_pairs', ?)", (str(pairs),))
    return False


def run(state_path, index_path, options, now=None, *, cfg=None):
    if not options.get("enabled"):
        return 0
    opts = {**DEFAULTS, **options}
    now = time.time() if now is None else now
    pairs, build, owned, works, errors = _snapshot(index_path, now)
    queued = []
    with closing(wanted._con(state_path)) as con, con:
        con.execute("BEGIN IMMEDIATE")
        con.execute("CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT)")
        _index_alert(con, errors, now, cfg, state_path)
        if _paused(con, pairs, build, now, cfg, state_path):
            return 0
        # Creating the table records the first successful scan, even for an empty library.
        first = not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='counterparts'").fetchone()
        con.execute(SCHEMA)
        # A twin may have disappeared since a previous version marked the work skipped.
        con.execute("UPDATE counterparts SET skipped=NULL WHERE skipped='have-elsewhere'")
        con.execute("""UPDATE wanted_books SET status='parked', next_search=NULL,
                       note='no luck in 14 days; Search again to retry'
                       FROM counterparts c WHERE wanted_books.id=c.wanted_id AND status NOT IN ('done','parked')
                       AND coalesce(auto_restarted,c.queued)<=?""", (now - 14 * DAY,))
        history = defaultdict(set)
        for title, fmt in con.execute("""SELECT title, format FROM wanted_books
                                         UNION ALL SELECT title, format FROM removed_wanted"""):
            if title:
                keys, number = _request_keys(title, fmt)
                for key in keys:
                    history[key].add(number)
        current = {}
        for work_id, title, author, have, added, book in works:
            want = OTHER[have]
            keys, number = _request_keys(title, want)
            if _requested(history, keys, number):
                continue
            current[work_id] = book, keys, number
            con.execute("""INSERT INTO counterparts (work_id,title,author,have,want,first_seen,backlog)
                           VALUES (?,?,?,?,?,?,?) ON CONFLICT(work_id) DO UPDATE SET
                           title=excluded.title, author=excluded.author, have=excluded.have, want=excluded.want
                           WHERE queued IS NULL AND skipped IS NULL""",
                        (work_id, title, author, have, want, added, first))

        recent = con.execute("SELECT count(*) FROM counterparts WHERE queued>?", (now - DAY,)).fetchone()[0]
        active = con.execute("""SELECT count(*) FROM counterparts c JOIN wanted_books w ON w.id=c.wanted_id
                                WHERE w.status IN ('searching','downloading')""").fetchone()[0]
        budget = min(opts["per_day"] - recent, opts["max_open"] - active)
        if budget <= 0:
            return 0
        candidates = con.execute("""SELECT * FROM counterparts WHERE queued IS NULL AND skipped IS NULL
                                    AND (backlog=0 OR ?) ORDER BY backlog,
                                    CASE WHEN backlog THEN -first_seen ELSE first_seen END, work_id""",
                                 (opts["backfill"],)).fetchall()
        for r in candidates:
            # Recheck against this index and requests made earlier in this batch.
            if r["work_id"] not in current:
                continue
            book, keys, number = current[r["work_id"]]
            if _requested(history, keys, number):
                continue
            if _have_elsewhere(owned, r["want"], book):
                log.info("skipped '%s' (%s): have-elsewhere", r["title"], r["want"])
                continue
            wid = wanted.add(state_path, r["title"], r["author"], r["want"], work_id=r["work_id"],
                             account_id=None, note="auto: other half of a book you have", connection=con)
            con.execute("UPDATE counterparts SET queued=?, wanted_id=? WHERE work_id=?", (now, wid, r["work_id"]))
            for key in keys:
                history[key].add(number)
            queued.append((r["title"], r["want"], "backlog" if r["backlog"] else "new", wid))
            if len(queued) == budget:
                break
    for decision in queued:
        log.info("queued '%s' (%s, %s) as wanted #%s", *decision)
    return len(queued)
