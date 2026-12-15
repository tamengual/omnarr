"""Wanted books: keep looking until an acceptable copy arrives (Shelfmark has no such list).

A wanted row is one book in one format (ebook | audiobook). A background tick:
  - marks it done once that format is in the library index,
  - follows its current Shelfmark download (complete / error / cancelled),
  - when due, searches Shelfmark again and queues the best ACCEPTABLE release it has not
    tried before. A failure retries soon with another release, up to QUICK_TRIES in a row;
    after that, and when nothing is acceptable yet, it waits RETRY_DAYS. A listing must name
    the author (or be just the title) and have seeders, so a short title like "1984" does not
    pull in every textbook and album with that year in its name. Two unmatched completed
    downloads pause automatic searches until the user intervenes.
"""
import html
import json
import logging
import re
import sqlite3
import threading
import time
from contextlib import closing, nullcontext

from . import normalize, requests_, search

log = logging.getLogger("omnarr.wanted")
RETRY_DAYS = 3
QUICK_RETRY = 15 * 60          # after a failed download, try the next release soon ...
QUICK_TRIES = 3                #   ... but only this many in a row, then wait RETRY_DAYS
STUCK_DAYS = 2                 # "complete" in Shelfmark but not in the library after this -> search again

FORMATS = {"ebook": ["epub", "kepub", "azw3", "mobi"], "audiobook": ["m4b", "m4a", "mp3"],
           # comic archives only: the server routes these to Komga (CWA ignores them and a mover
           # puts them in Komga's folder); an epub/pdf would land in Calibre as a book
           "comic": ["cbz", "cbr", "cb7"]}
SIZE = {"ebook": (40_000, 150_000_000), "audiobook": (30_000_000, 4_000_000_000),
        "comic": (500_000, 2_000_000_000)}


def shelfmark_type(fmt):
    """Shelfmark only knows ebook/audiobook; comics are searched as ebooks."""
    return "audiobook" if fmt == "audiobook" else "ebook"


# Library titles can name a series or be called "Saga" without being a set, so counterparts uses
# MULTI_BOOK (explicit sets only). Release choice keeps the 1.1.0 PACK pattern unchanged.
MULTI_BOOK = re.compile(
    r"\b(?:box(?:ed)?\s*set|bundle|omnibus|collection\s+of|complete\s+series|trilogy\s+set|"
    r"\d+\s*[-‐‑–—]\s*books?|\d+\s*books|(?:books?|volumes?)\s*\d+\s*(?:[-‐‑–—]|to|thru)\s*\d+)\b", re.I)
PACK = re.compile(r"\b(collection|complete|series|saga|trilogy|omnibus|box\s*set|books?\s*\d+\s*(-|–|to|thru)\s*\d+|\d+\s*books)\b", re.I)
JUNK = re.compile(r"\b(summary|study guide|sparknotes|cliffs?notes|analysis of|workbook)\b", re.I)
# a translation or foreign edition (indexers rarely fill in the language)
FOREIGN = re.compile(r"\b(german|deutsch|french|fran[cç]ais|traduction|italian[oa]?|ita|spanish|espa[nñ]ol|castellano|"
                     r"polski|polish|czech|russian|japanese|portugu[eê]se?|dutch|nederlands|svenska|swedish|"
                     r"h[oö]rbuch|vostfr)\b", re.I)
# Foreign editions that name no language: an elided Romance article before a lowercase word ("L'esodo",
# "d'oro", "dell'arte") or an edition word. The letter after the apostrophe must be lowercase so English
# surnames (L'Engle, L'Amour, D'Artagnan, O'Brien) and possessives (Ender's) never match.
FOREIGN_EDITION = re.compile(
    r"(?-i:(?<![\w'’])(?:[LlDd]|dell|dall|nell|sull|coll)['’](?!oh\b)[a-zà-öø-ÿ])|"
    r"\b(?:edizione|edici[oó]n|ausgabe|uitgave|traduzione|[üu]bersetzung)\b|"
    r"\b(?:italian|spanish|german|french)\s+edition\b", re.I)
# the wrong kind of thing for the format asked for (an album, a film, sheet music, a comic)
WRONG_KIND = {
    "ebook": re.compile(r"\b(mp3|m4b|flac|audio ?book|unabridged|narrated|2160p|1080p|720p|blu-?ray|dvd|"
                        r"sheet music|guitar tab|graphic novel|cbz|cbr)\b", re.I),
    "audiobook": re.compile(r"\b(epub|mobi|azw3?|graphic novel|cbz|cbr|2160p|1080p|720p|blu-?ray|dvd|sheet music)\b", re.I),
    "comic": re.compile(r"\b(mp3|m4b|flac|audio ?book|2160p|1080p|720p|blu-?ray|dvd)\b", re.I),
}
# words that say nothing about WHICH book a listing is
NOISE = set("""epub kepub mobi azw azw3 pdf ebook book books retail unabridged abridged audiobook m4b mp3 aac kbps
narrated read by the a an of and en eng english edition ed novel vol volume part cbz cbr digital hq original
complete classic classics version""".split())
BY = re.compile(r"\bby\s+(.{2,60}?)(?=\s+(?:epub|kepub|mobi|azw3?|pdf|m4b|mp3)\b|\s*[\[\(]|$)", re.I)

SCHEMA = """CREATE TABLE IF NOT EXISTS wanted_books (
  id INTEGER PRIMARY KEY, work_id TEXT, title TEXT, author TEXT, format TEXT,
  provider TEXT, book_id TEXT, status TEXT, attempts INTEGER DEFAULT 0, tried TEXT DEFAULT '[]',
  current TEXT, current_title TEXT, created REAL, last_search REAL, next_search REAL, done_at REAL, note TEXT,
  account_id INTEGER, unmatched INTEGER NOT NULL DEFAULT 0, auto_misses INTEGER, auto_restarted REAL)"""


def _con(state_path):
    con = sqlite3.connect(state_path)
    con.row_factory = sqlite3.Row
    con.execute(SCHEMA)
    con.execute("""CREATE TABLE IF NOT EXISTS removed_wanted (
                   title TEXT COLLATE NOCASE, format TEXT, PRIMARY KEY(title,format))""")
    columns = {r[1] for r in con.execute("PRAGMA table_info(wanted_books)")}
    if "account_id" not in columns:
        con.execute("ALTER TABLE wanted_books ADD COLUMN account_id INTEGER")      # who asked (0.3+)
    if "auto_restarted" not in columns:
        con.execute("ALTER TABLE wanted_books ADD COLUMN auto_restarted REAL")
    if "unmatched" not in columns:
        con.execute("ALTER TABLE wanted_books ADD COLUMN unmatched INTEGER NOT NULL DEFAULT 0")
        con.execute("UPDATE wanted_books SET unmatched=1 WHERE note LIKE 'downloaded but never reached the library%'")
    if "auto_misses" not in columns:
        # NULL means manual. The original auto: note is overwritten on the first search.
        con.execute("ALTER TABLE wanted_books ADD COLUMN auto_misses INTEGER")
        con.execute("UPDATE wanted_books SET auto_misses=0 WHERE note LIKE 'auto:%'")
        if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='counterparts'").fetchone():
            con.execute("UPDATE wanted_books SET auto_misses=0 WHERE id IN (SELECT wanted_id FROM counterparts)")
        # Old loops may already have overwritten the note, including on pass 18 databases.
        con.execute("""UPDATE wanted_books SET unmatched=1 WHERE unmatched=0 AND status<>'done'
                       AND json_valid(tried) AND json_array_length(tried)>=2""")
        con.commit()
    return con


def list_all(state_path):
    con = _con(state_path)
    try:
        has_accounts = con.execute("SELECT 1 FROM sqlite_master WHERE name='accounts'").fetchone()
        q = ("SELECT w.*, a.username AS requested_by FROM wanted_books w LEFT JOIN accounts a ON a.id=w.account_id"
             if has_accounts else "SELECT *, NULL AS requested_by FROM wanted_books w")
        rows = [dict(r) for r in con.execute(q + " ORDER BY w.status='done', w.created DESC")]
    finally:
        con.close()
    for r in rows:
        r["tried"] = len(json.loads(r["tried"] or "[]"))
    return rows


def add(state_path, title, author, fmt, work_id=None, provider=None, book_id=None, current=None, current_title=None,
        account_id=None, *, note="", connection=None):
    if fmt not in FORMATS:
        raise ValueError("format must be ebook, audiobook or comic")
    # Counterpart tracking and the wanted row must commit together.
    with (nullcontext(connection) if connection is not None else closing(_con(state_path))) as con:
        if connection is None:
            con.execute("BEGIN IMMEDIATE")
        dup = con.execute("""SELECT id, status, auto_misses FROM wanted_books
                             WHERE format=? AND status<>'done' AND lower(title)=lower(?)""",
                          (fmt, title)).fetchone()
        now = time.time()
        if dup:
            wid = dup["id"]
            reset_misses = 0 if dup["auto_misses"] is not None else None
            restarted = now if dup["auto_misses"] is not None else None
            if current:
                con.execute("""UPDATE wanted_books SET status='downloading', current=?, current_title=?, last_search=?,
                               account_id=coalesce(account_id,?), auto_misses=?, auto_restarted=?, note='' WHERE id=?""",
                            (current, current_title, now, account_id, reset_misses, restarted, wid))
            elif dup["status"] in ("attention", "parked"):
                con.execute("""UPDATE wanted_books SET status='searching', next_search=?, note='',
                               account_id=coalesce(account_id,?), auto_misses=?, auto_restarted=? WHERE id=?""",
                            (now, account_id, reset_misses, restarted, wid))
        else:
            cur = con.execute("""INSERT INTO wanted_books (work_id, title, author, format, provider, book_id, status,
                                 current, current_title, created, last_search, next_search, note, account_id, auto_misses)
                                 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                              (work_id, title, author, fmt, provider, book_id,
                               "downloading" if current else "searching", current, current_title,
                               now, now if current else None, now, note, account_id, 0 if note.startswith("auto:") else None))
            wid = cur.lastrowid
        if connection is None:
            con.commit()
        return wid


def remove(state_path, wid):
    with closing(_con(state_path)) as con, con:
        # Keep title/format history even for manual requests removed before automation was enabled.
        con.execute("INSERT OR IGNORE INTO removed_wanted SELECT title, format FROM wanted_books WHERE id=?", (wid,))
        if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='counterparts'").fetchone():
            con.execute("UPDATE counterparts SET skipped='removed', wanted_id=NULL WHERE wanted_id=?", (wid,))
        con.execute("DELETE FROM wanted_books WHERE id=?", (wid,))


def search_now(state_path, wid):
    con = _con(state_path)
    now = time.time()
    with con:
        con.execute("""UPDATE wanted_books SET next_search=?, status='searching',
                       auto_misses=CASE WHEN status='parked' THEN 0 ELSE auto_misses END,
                       auto_restarted=CASE WHEN auto_misses IS NOT NULL THEN ? END,
                       note=CASE WHEN status IN ('attention','parked') THEN '' ELSE note END WHERE id=? AND status!='done'""",
                    (now, now, wid))
    con.close()


# ── release choice ───────────────────────────────────────────────────────────
def _words(s):
    # fold accents so "Durán" in a listing matches the folded surname "duran" from normalize.surname
    return re.findall(r"[a-z0-9]+", normalize.fold(html.unescape(s or "")))


def _first_surname(author):
    """Surname of the first credited author ("J. R. R. Tolkien; Christopher Tolkien" -> tolkien)."""
    return normalize.surname(re.split(r"\s*;\s*", author or "")[0])


def _title_matches(t, want_title, fmt, author):
    """Is this listing the wanted book? A short or common title ("1984", "Cosmos", "Brave New
    World") also turns up in textbooks, albums and comics, so a title somewhere in the name is
    not enough: the author's surname must be there, or the name must BE the title with at most
    a couple of extra words. Without a known author only the title is checked."""
    first = re.split(r"\s+/\s+", want_title)[0]
    want = normalize.normalize_word(normalize.display_title(first))
    if not want or want not in normalize.normalize_word(html.unescape(t)):
        return "title mismatch"
    sn = _first_surname(author)
    if not sn:
        return ""
    rtoks = _words(t)
    if sn in rtoks:
        m = BY.search(html.unescape(t))
        if m and sn not in _words(m.group(1)):
            return "different author"                  # "Ministry of Truth: ... Orwell's 1984 by Dorian Lynskey"
        return ""
    wtoks = set(_words(first))
    extra = [w for w in rtoks if w not in wtoks and w not in NOISE and not w.isdigit() and len(w) > 1]
    if fmt == "comic":                                 # "Avatar - The Last Airbender - <title> [CBZ]"
        return "" if len(extra) <= 4 else "title mismatch"
    bare = re.sub(r"^\s*(\[[^\]]*\]|\([^)]*\))\s*", "", html.unescape(t))
    if normalize.normalize_word(bare).startswith(want) and len(extra) <= 2:
        return ""                                      # "Animal Farm [EPUB]", "Misery"
    return "title mismatch"


def acceptable(rel, want_title, fmt, tried, author=None):
    if rel.get("source_id") in tried:
        return False, "already tried"
    t = rel.get("title") or ""
    f = (rel.get("format") or "").lower()
    if f and f not in FORMATS[fmt]:
        return False, f"format {f}"
    if not f and re.search(r"\bpdf\b", t, re.I) and not any(x in t.lower() for x in FORMATS[fmt]):
        return False, "pdf"
    # Unstated format is allowed (many torrents don't say); _rank tries stated formats first, and
    # a copy that turns out wrong fails in Shelfmark and is marked tried, so the next one is used.
    lang = (rel.get("language") or "").lower()
    if lang and lang not in ("en", "eng", "english"):
        return False, f"language {lang}"
    if FOREIGN.search(t) or FOREIGN_EDITION.search(t):
        return False, "language"
    if WRONG_KIND[fmt].search(t):
        return False, "wrong kind"
    if rel.get("seeders") == 0 and (rel.get("protocol") or "torrent") == "torrent":
        return False, "no seeders"                     # it would only sit in qBittorrent
    size = rel.get("size_bytes") or 0
    lo, hi = SIZE[fmt]
    if size and not (lo <= size <= hi):
        return False, "size"
    if JUNK.search(t):
        return False, "summary/guide"
    if PACK.search(t) and not PACK.search(want_title):
        return False, "pack/collection"
    number = normalize.volume_number(want_title)
    if number and number.explicit and not normalize.volumes_agree(number, normalize.volume_number(t)):
        return False, "different volume"
    why = _title_matches(t, want_title, fmt, author)
    return (False, why) if why else (True, "")


def _rank(rel, fmt):
    f = (rel.get("format") or "").lower()
    stated = f in FORMATS[fmt] or any(x in (rel.get("title") or "").lower() for x in FORMATS[fmt])
    pref = FORMATS[fmt].index(f) if f in FORMATS[fmt] else len(FORMATS[fmt])
    return (0 if stated else 1, -(rel.get("seeders") or 0), pref)


def _resolve_candidate(cfg, row):
    if row["provider"] and row["book_id"]:
        return row["provider"], row["book_id"]
    best, score = None, 0.0
    first = re.split(r"\s+/\s+", row["title"])[0]
    # title + author first; then title alone (metadata search sometimes chokes on initials like "F. C.")
    for query in (" ".join(x for x in (first, row["author"]) if x), first):
        for c in requests_.book_candidates(cfg, query, shelfmark_type(row["format"])):
            s = normalize.same_book(first, row["author"] or "", c["title"] or "", (c["authors"] or [""])[0])
            if s > score:
                best, score = c, s
        if score >= normalize.THRESHOLD:
            return best["provider"], str(best["book_id"])
    return None, None


# ── the tick ─────────────────────────────────────────────────────────────────
def _match_columns(con):
    """Some indexes only have work titles. Full indexes retain raw titles in editions."""
    editions = con.execute("SELECT 1 FROM sqlite_master WHERE name='editions'").fetchone()
    raw = ("(SELECT json_group_array(json_array(format,title)) FROM editions WHERE work_id=works.id)"
           if editions else "'[]'")
    return f"{raw} AS raw_titles"


def _volume(work, formats):
    """The work's display title may already have lost a 'Book N' suffix."""
    fallback = None
    for fmt, title in json.loads(work["raw_titles"]):
        if fmt in formats and (number := normalize.volume_number(title)) is not None:
            if number.explicit:
                return number
            fallback = fallback or number
    return fallback or normalize.volume_number(work["title"])


# "A Parade of Horribles - Dungeon Crawler Carl, Book 8": the head before the separator is the book
# when the tail only names its series or number. A plain subtitle ("Dune: Messiah") is another book.
_HEAD_SEPARATOR = re.compile(r"\s+[-–—]\s+|:\s+")
_SERIES_TAIL = re.compile(r"\b(?:series|saga|trilogy|novels?|chronicles|cycle|sequence)\b", re.I)


def _title_head(title):
    """The part before the first " - " / ": " when what follows names a series or volume, else None."""
    parts = _HEAD_SEPARATOR.split(title or "", maxsplit=1)
    if len(parts) != 2 or not parts[0].strip():
        return None
    number = normalize.volume_number(parts[1])
    if (number and number.explicit) or _SERIES_TAIL.search(parts[1]):
        return parts[0].strip()
    return None


def _in_library(index_path, row):
    con = search.connect(index_path)
    try:
        # a comic counts as arrived in Komga (comic) or Calibre (ebook)
        fmts = ("comic", "ebook") if row["format"] == "comic" else (row["format"],)
        columns = _match_columns(con)
        source_num = None
        if row["work_id"]:
            r = con.execute(f"SELECT title, formats, {columns} FROM works WHERE id=?", (row["work_id"],)).fetchone()
            if r:
                formats = set(json.loads(r["formats"] or "[]"))
                if formats.intersection(fmts):
                    return True
                source_num = _volume(r, formats)
        volume = normalize.volume_number(row["title"])
        if volume is None or (not volume.explicit and source_num and source_num.explicit):
            volume = source_num
        reject_junk = not JUNK.search(row["title"] or "")
        author = (row["author"] or "").strip()
        keys = normalize.author_keys(author)
        titles = normalize.variants(row["title"])
        like = " OR ".join("formats LIKE ?" for _ in fmts)
        for r in con.execute(f"SELECT title, authors, {columns} FROM works WHERE kind IN ('book','comic') AND ({like})",
                             [f'%"{f}"%' for f in fmts]):
            if reject_junk and JUNK.search(r["title"] or ""):
                continue
            if author and not any(keys.agrees(normalize.author_keys(a)) for a in json.loads(r["authors"] or "[]")):
                continue
            if not normalize.volumes_agree(volume, _volume(r, fmts)):
                continue
            theirs = normalize.variants(r["title"])
            head = _title_head(r["title"])
            if head:
                theirs = theirs + normalize.variants(head)
            if normalize.similarity(titles, theirs) >= normalize.THRESHOLD:
                return True
    finally:
        con.close()
    return False


def _shelfmark_state(snapshot, current):
    for bucket, items in (snapshot.get("status") or {}).items():
        for key, it in (items or {}).items():
            if current in (key, it.get("id")):
                return bucket, it.get("status_message") or ""
    return None, ""


def _route(cfg, fmt):
    from . import extend
    route = extend.requester(cfg, fmt)
    if route[0] == "builtin" and not requests_.shelfmark_enabled(cfg):
        return None
    return route


def tick(cfg, state_path, index_path):
    from . import extend
    if not requests_.shelfmark_enabled(cfg) and not extend.any_requester(cfg, FORMATS):
        return
    con = _con(state_path)
    rows = [dict(r) for r in con.execute("SELECT * FROM wanted_books WHERE status<>'done'")]
    con.close()
    if not rows:
        return
    snapshot = None
    now = time.time()
    for row in rows:
        upd = {}
        try:
            if _in_library(index_path, row):
                upd = {"status": "done", "done_at": now, "note": "in your library"}
            elif row["status"] == "downloading" and (row["current"] or "").startswith("rmab:"):
                upd = _follow_readmeabook(cfg, row, now)
            elif row["status"] == "downloading" and (row["current"] or "").startswith("sent:"):
                pass                                   # handed to your own app/plug-in: wait for it to arrive
            elif row["status"] == "downloading" and row["current"]:
                if snapshot is None:
                    snapshot = requests_.shelfmark_activity(cfg)
                bucket, msg = _shelfmark_state(snapshot, row["current"])
                if bucket in ("error", "cancelled"):
                    tried = json.loads(row["tried"] or "[]") + [row["current"]]
                    # a few failures in a row: stop and wait, rather than work through every listing
                    calm = len(tried) % QUICK_TRIES == 0
                    upd = {"status": "searching", "tried": json.dumps(tried), "current": None,
                           "next_search": now + (RETRY_DAYS * 86400 if calm else QUICK_RETRY),
                           "note": (f"download {bucket}: {msg}" + (f"; next try in {RETRY_DAYS} days" if calm else ""))[:200]}
                elif bucket == "complete" and row["format"] == "comic":
                    # comic archives go to Komga (file names rarely match the title well enough to
                    # spot them in the index), so a finished download is the success signal
                    from .connectors import komga
                    scanned = komga.scan_all(cfg, state_path)
                    if scanned:                        # the mover runs every few minutes: scan again later
                        timer = threading.Timer(600, komga.scan_all, args=(cfg, state_path))
                        timer.daemon = True            # never keeps Omnarr (or a test run) from exiting
                        timer.start()
                    upd = {"status": "done", "done_at": now,
                           "note": "downloaded; sent to Komga" + ("" if scanned else " (Komga not connected: scan it yourself)")}
                elif bucket == "complete" and now - (row["last_search"] or now) > STUCK_DAYS * 86400:
                    tried = json.loads(row["tried"] or "[]") + [row["current"]]
                    upd = {"tried": json.dumps(tried), "current": None, "unmatched": row["unmatched"] + 1}
                    if row["unmatched"]:
                        upd.update(status="attention", next_search=None,
                                   note="downloaded twice but it never matched your library — check it")
                    else:
                        upd.update(status="searching", next_search=now,
                                   note="downloaded but never reached the library; trying another copy")
            elif row["status"] == "searching" and (row["next_search"] or 0) <= now:
                upd = _search_once(cfg, row, now)
                if row["auto_misses"] is not None and upd.get("status") == "downloading":
                    upd["auto_misses"] = 0
        except Exception as e:
            log.warning("wanted %s (%s) failed: %s", row["id"], row["title"], e)
            if row["status"] in ("attention", "parked"):
                continue  # keep the reason for pausing if the library is temporarily unavailable
            upd = {"next_search": now + 3600, "note": f"error: {type(e).__name__}: {e}"[:200]}
        if upd:
            with closing(_con(state_path)) as con, con:
                changed = con.execute(f"UPDATE wanted_books SET {', '.join(k + '=?' for k in upd)} WHERE id=? AND status=?",
                                      list(upd.values()) + [row["id"], row["status"]]).rowcount
            if not changed:
                continue
            if upd.get("status") == "done":
                from . import notify
                notify.send(cfg, state_path, "request_ready", f"Ready: {row['title']}",
                            f"{row['title']} ({row['format']}) is now in the library.",
                            to=[row["account_id"]] if row.get("account_id") else ())
            elif upd.get("unmatched") == 2:
                from . import notify
                notify.send(cfg, state_path, "request_attention", f"Check download: {row['title']}",
                            f"{row['title']} ({row['format']}): {upd['note']}",
                            to=[row["account_id"]] if row["account_id"] else (), to_admins=not row["account_id"])
            log.info("wanted '%s' (%s): %s", row["title"], row["format"], upd.get("note") or upd.get("status"))


def _follow_readmeabook(cfg, row, now):
    from .connectors import readmeabook
    state, progress, err = readmeabook.status(cfg.source("readmeabook"), row["current"][5:])
    if state in readmeabook.FAILED | readmeabook.CANCELLED:
        tried = json.loads(row["tried"] or "[]") + [row["current"]]
        why = f"ReadMeABook: {state}" + (f": {err}" if err else "")
        return {"status": "searching", "tried": json.dumps(tried), "current": None,
                "next_search": now + RETRY_DAYS * 86400, "note": f"{why}; trying again in {RETRY_DAYS} days"[:200]}
    if state == "awaiting_approval":
        return {"note": "waiting for approval in ReadMeABook"}
    if state in readmeabook.DONE:
        return {"note": "ReadMeABook: downloaded; waiting for it to appear in Audiobookshelf"}
    return {"note": f"ReadMeABook: {state.replace('_', ' ')}" + (f" ({int(progress)}%)" if progress else "")}


def _no_copy(row, now, note):
    update = {"last_search": now, "next_search": now + RETRY_DAYS * 86400, "note": note}
    if row["auto_misses"] is not None:
        update["auto_misses"] = row["auto_misses"] + 1
        if update["auto_misses"] >= 3:
            update.update(status="parked", next_search=None, note="no copy found after 3 searches; Search again to retry")
    return update


def _hand_off(cfg, row, now, route):
    """Requests for this format go somewhere other than Shelfmark (ReadMeABook, your URL, a plug-in)."""
    from . import extend
    if route[0] == "readmeabook":
        from .connectors import readmeabook
        s = cfg.source("readmeabook")
        book = readmeabook.best_match(s, re.split(r"\s+/\s+", row["title"])[0], row["author"] or "")
        if not book:
            return _no_copy(row, now, f"not found on Audible via ReadMeABook yet; next try in {RETRY_DAYS} days")
        rid, state, msg = readmeabook.request(s, book)
        if state in readmeabook.DONE and not rid:
            return {"last_search": now, "next_search": now + 86400, "note": "ReadMeABook says it's already in your library"}
        return {"status": "downloading", "current": f"rmab:{rid}", "current_title": book.get("title"), "last_search": now,
                "attempts": (row["attempts"] or 0) + 1, "note": msg[:200]}
    item = {"format": row["format"], "title": row["title"], "authors": [row["author"]] if row["author"] else [],
            "work_id": row["work_id"], "requested_by": row.get("account_id")}
    out = extend.send(cfg, route, item)
    where = "your request URL" if route[0] == "webhook" else extend.PLUGINS[route[1]]["spec"]["label"]
    return {"status": "downloading", "current": "sent:" + str(out.get("external_id") or ""), "last_search": now,
            "attempts": (row["attempts"] or 0) + 1, "note": f"sent to {where}: {out.get('message') or 'ok'}"[:200]}


def _search_once(cfg, row, now):
    route = _route(cfg, row["format"])
    if route is None:
        return {"last_search": now, "next_search": now + RETRY_DAYS * 86400, "note": "nothing is set up to request this format"}
    if route[0] != "builtin":
        return _hand_off(cfg, row, now, route)
    provider, book_id = _resolve_candidate(cfg, row)
    if not provider:
        return _no_copy(row, now, "book not found in metadata search yet")
    tried = set(json.loads(row["tried"] or "[]"))
    releases = requests_.book_releases(cfg, provider, book_id, shelfmark_type(row["format"]))
    good, reasons = [], {}
    for r in releases:
        ok, why = acceptable(r, row["title"], row["format"], tried, row["author"])
        if ok:
            good.append(r)
        else:
            reasons[why] = reasons.get(why, 0) + 1
    base = {"provider": provider, "book_id": book_id, "last_search": now, "attempts": (row["attempts"] or 0) + 1}
    if not good:
        why = ", ".join(f"{n} {k}" for k, n in sorted(reasons.items(), key=lambda x: -x[1])[:3]) or "no releases"
        note = f"no acceptable copy yet ({len(releases)} found: {why}); next try in {RETRY_DAYS} days"
        return {**base, **_no_copy(row, now, note)}
    pick = sorted(good, key=lambda r: _rank(r, row["format"]))[0]
    payload = dict(pick)
    payload.setdefault("content_type", shelfmark_type(row["format"]))
    requests_.book_download(cfg, payload)
    return {**base, "status": "downloading", "current": pick.get("source_id"), "current_title": pick.get("title"),
            "note": f"downloading: {pick.get('title')} ({pick.get('format') or '?'}, {pick.get('size') or '?'})"[:200]}
