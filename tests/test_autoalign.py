import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from app import autoalign


@pytest.fixture
def library(tmp_path, monkeypatch):
    db = tmp_path / "storyteller.db"
    state = tmp_path / "state.db"
    source = dict(db=db, url="http://test", admin_user="test", admin_password="fake")
    cfg = SimpleNamespace(source=lambda name: source if name == "storyteller" else None)
    with closing(sqlite3.connect(db)) as con:
        con.executescript("""
            CREATE TABLE book (uuid PRIMARY KEY, title, created_at);
            CREATE TABLE audiobook (book_uuid, missing INTEGER DEFAULT 0);
            CREATE TABLE ebook (book_uuid, missing INTEGER DEFAULT 0);
            CREATE TABLE readaloud (book_uuid PRIMARY KEY, status, updated_at);
        """)

    def book(uid, created="2026-12-02", audio=True, text=True):
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("INSERT INTO book VALUES (?,?,?)", (uid, uid, created))
            if audio:
                con.execute("INSERT INTO audiobook (book_uuid) VALUES (?)", (uid,))
            if text:
                con.execute("INSERT INTO ebook (book_uuid) VALUES (?)", (uid,))

    def status(uid, value, updated_at=None):
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("INSERT OR REPLACE INTO readaloud VALUES (?,?,?)", (uid, value, updated_at))

    posts, notices = [], []
    response = SimpleNamespace(code=202)

    def post(path):
        posts.append(path)
        return httpx.Response(response.code, request=httpx.Request("POST", source["url"] + path))

    @contextmanager
    def client(config):
        assert config is cfg
        yield SimpleNamespace(post=post)

    original_login = autoalign.provision._storyteller
    monkeypatch.setattr(autoalign.provision, "_storyteller", client)
    monkeypatch.setattr(autoalign.notify, "send", lambda *a, **kw: notices.append(a[3]))

    def run(at="2026-12-05 01:00", **options):
        opts = {"enabled": True, "since": "2026-12-01", **options}
        return autoalign.run(cfg, state, opts, datetime.fromisoformat(at))

    return SimpleNamespace(book=book, status=status, run=run, state=state, cfg=cfg, source=source,
                           posts=posts, notices=notices, response=response, original_login=original_login)


def test_window_and_optional_connection(library):
    lib = library
    lib.book("A")
    lib.run(enabled=False)
    lib.run("2026-12-05 00:59")
    lib.run("2026-12-05 07:00")
    assert not lib.posts and not lib.state.exists()
    lib.source.pop("admin_password")
    lib.run()
    lib.cfg.source = lambda name: None
    lib.run()
    assert not lib.posts


def test_oldest_pair_excludes_incomplete_and_existing_readalouds(library):
    lib = library
    lib.book("early", "2026-11-30 00:00:00")
    lib.book("audio", text=False)
    lib.book("ebook", audio=False)
    lib.book("null")
    lib.status("null", None)
    lib.book("later", "2026-12-03")
    lib.book("pair", "2026-12-01 18:00:00")
    lib.book("busy", "2025-01-01")
    lib.status("busy", "QUEUED")
    lib.run()
    assert not lib.posts
    lib.status("busy", "ALIGNED")
    assert lib.run() == "pair"
    lib.run()  # accepted, but Storyteller hasn't written its row yet
    lib.status("pair", "PROCESSING")
    lib.run()
    assert lib.posts == ["/api/v2/books/pair/process"]
    lib.status("pair", "ALIGNED")
    assert lib.run() == "later"
    assert len(lib.posts) == 2
    with closing(sqlite3.connect(lib.state)) as con:
        assert con.execute("SELECT action,result FROM actions").fetchall() == [("storyteller.process", "ok")] * 2


def test_midnight_does_not_reset_night_and_errors_notify_once(library):
    lib = library
    opts = dict(start="22:00", end="06:00", per_night=1)
    lib.book("A")
    lib.book("B")
    assert lib.run("2026-12-04 22:00", **opts) == "A"
    lib.status("A", "ERROR")
    lib.run("2026-12-05 00:01", **opts)
    lib.run("2026-12-05 05:59", **opts)
    assert lib.posts == ["/api/v2/books/A/process"]
    assert lib.run("2026-12-05 22:00", **opts) == "B"
    assert lib.notices == ["Storyteller couldn't align A"]


@pytest.mark.parametrize("status", ["STOPPED", "SAVED"])
def test_only_queued_and_processing_block(library, status):
    library.book("A")
    library.book("B")
    library.status("A", status)
    assert library.run() == "B"


@pytest.mark.parametrize("table", ["ebook", "audiobook"])
def test_missing_files_excluded(library, table):
    library.book("A")
    library.book("B")
    with closing(sqlite3.connect(library.source["db"])) as db, db:
        db.execute(f"UPDATE {table} SET missing=1 WHERE book_uuid='A'")
    assert library.run() == "B"


@pytest.mark.parametrize("status", ["QUEUED", "PROCESSING"])
def test_stale_readaloud_alerts_once_and_stops_blocking(library, status, monkeypatch):
    lib = library
    alerts = []
    monkeypatch.setattr(autoalign.notify, "send", lambda *a, **kw: alerts.append((a[4], kw["to_admins"])))
    for uid in ("old", "recent", "next"):
        lib.book(uid)
    now = datetime(2026, 12, 5, 1).astimezone(timezone.utc)
    boundary = now - timedelta(days=1)
    lib.status("old", status, (boundary - timedelta(seconds=1)).isoformat())
    lib.status("recent", status, boundary.isoformat())
    assert lib.run() is None  # exactly 24 hours still blocks
    assert alerts == [("Storyteller has been working on old for over a day", True)]
    assert lib.run("2026-12-05 01:01") == "next"
    lib.status("next", "ALIGNED")
    lib.run("2026-12-06 01:00")
    assert alerts == [(f"Storyteller has been working on {uid} for over a day", True) for uid in ("old", "recent")]


def test_api_failure_audited_and_consumes_budget(library):
    lib = library
    lib.book("A")
    lib.book("B")
    lib.response.code = 503
    assert lib.run(per_night=1) is None
    lib.response.code = 200
    assert lib.run(per_night=1) is None
    assert lib.run(per_night=2) == "B"
    with closing(sqlite3.connect(lib.state)) as con:
        assert con.execute("SELECT result FROM actions").fetchall() == [("failed: HTTPStatusError",), ("ok",)]
    lib.status("B", "ALIGNED")
    assert lib.run("2026-12-06 01:00", per_night=1) == "A"
    assert len(lib.notices) == 1 and "A" in lib.notices[0]


def test_post_retries_only_once_on_a_later_night(library):
    lib = library
    lib.book("A")
    lib.response.code = 400
    for at in ("04 22:00", "05 01:00", "05 22:00", "06 22:00"):
        lib.run("2026-12-" + at, start="22:00", end="06:00")
    assert lib.posts == ["/api/v2/books/A/process"] * 2
    assert len(lib.notices) == 1


def test_process_breaker_pauses_and_refunds_only_that_night(library):
    lib = library
    for day, uid in enumerate("ABC", 1):
        lib.book(uid, f"2026-12-0{day} 18:00")
    lib.response.code = 503
    opts = dict(start="22:00", end="06:00")
    lib.run("2026-12-04 22:00", **opts)
    assert not lib.notices
    lib.run("2026-12-05 01:00", **opts)
    lib.run("2026-12-05 02:00", **opts)
    assert lib.notices == ["Storyteller is refusing to start books: 503"]
    assert len(lib.posts) == 2
    # The newest book also fails. A still has both attempts on later nights.
    for day in (5, 6, 7):
        lib.run(f"2026-12-0{day} 22:00", per_night=1, **opts)
    lib.response.code = 202
    assert lib.run("2026-12-08 22:00", **opts) == "B"
    assert lib.posts == [f"/api/v2/books/{uid}/process" for uid in "ABCAAB"]


def test_newer_starts_after_breaker_restore_attempts_only_once(library):
    lib = library
    for day, uid in enumerate("ZYBA", 1):
        lib.book(uid, f"2026-12-0{day} 18:00")
    lib.response.code = 400
    lib.run("2026-12-04 01:00", per_night=1)  # Z already has one counted refusal
    lib.run()
    lib.run()
    assert lib.posts == [f"/api/v2/books/{uid}/process" for uid in "ZZY"]
    lib.response.code = 202
    for uid in "AB":
        assert lib.run("2026-12-06 01:00") == uid
        lib.status(uid, "ALIGNED")
    lib.response.code = 400
    lib.run("2026-12-06 02:00")
    assert lib.posts[-1] == "/api/v2/books/Y/process"
    lib.response.code = 202
    assert lib.run("2026-12-07 01:00") is None
    assert len(lib.posts) == 6


def test_older_start_does_not_charge_previous_night_if_failed_book_disappears(library):
    lib = library
    lib.book("first", "2026-12-02")
    lib.book("last", "2026-12-04")
    lib.response.code = 400
    lib.run()
    lib.run()
    lib.status("last", "STOPPED")
    lib.book("middle", "2026-12-03")
    lib.response.code = 202
    assert lib.run("2026-12-06 01:00") == "middle"
    lib.status("middle", "ALIGNED")
    lib.response.code = 400
    lib.run("2026-12-06 02:00")
    lib.response.code = 202
    assert lib.run("2026-12-07 01:00") == "first"


def test_upgrade_includes_old_failures_in_quota_and_retry_limit(library):
    lib = library
    with closing(sqlite3.connect(lib.state)) as con, con:
        con.execute("CREATE TABLE autoalign_failures (uuid TEXT PRIMARY KEY, night TEXT, attempts INTEGER)")
        con.execute("INSERT INTO autoalign_failures VALUES ('A', '2026-12-05', 1)")
    lib.book("A")
    lib.book("B")
    assert lib.run(per_night=1) is None and not lib.posts
    lib.response.code = 400
    lib.run("2026-12-06 01:00", per_night=1)
    lib.response.code = 202
    assert lib.run("2026-12-07 01:00") == "B"
    assert not lib.notices


def test_success_breaks_failure_streak_and_all_failures_on_bad_night_are_refunded(library):
    lib = library
    for uid in "ABCDE":
        lib.book(uid)
    for code in (400, 202, 400, 500, 202):
        lib.response.code = code
        if lib.run(per_night=5) == "B":
            lib.status("B", "ALIGNED")
    assert len(lib.posts) == 4
    assert lib.notices == ["Storyteller is refusing to start books: 500"]
    lib.response.code = 400
    lib.run("2026-12-06 01:00", per_night=1)
    lib.response.code = 202
    assert lib.run("2026-12-07 01:00") == "A"


@pytest.mark.parametrize("problem", ["connect", "timeout", "server", "invalid"])
def test_transient_token_error_retries_and_alerts_once_after_three(library, monkeypatch, problem):
    lib = library
    lib.book("A")
    logins = []
    monkeypatch.setattr(autoalign.provision, "_storyteller", lib.original_login)
    original_client = httpx.Client

    def respond(request):
        if request.url.path.endswith("/token"):
            logins.append(1)
            if len(logins) > 4:
                return httpx.Response(200, json={"access_token": "fake"})
            if problem == "connect":
                raise httpx.ConnectError("offline")
            if problem == "timeout":
                raise httpx.ReadTimeout("offline")
            return httpx.Response(503 if problem == "server" else 200, text="not JSON")
        return httpx.Response(202)

    monkeypatch.setattr(httpx, "Client", lambda **kw: original_client(transport=httpx.MockTransport(respond), **kw))
    for attempt in range(1, 5):
        lib.run(per_night=1)
        assert len(lib.notices) == int(attempt >= 3)
    assert "Connections" not in lib.notices[0]
    assert lib.run(per_night=1) == "A"
    assert len(logins) == 5


def test_process_timeout_counts_but_does_not_pause_or_spend_book_retries(library, monkeypatch):
    lib = library
    lib.book("A")
    client = autoalign.provision._storyteller
    posts = []

    def timeout(path):
        posts.append(path)
        raise httpx.ReadTimeout("offline")

    @contextmanager
    def offline(cfg):
        yield SimpleNamespace(post=timeout)

    monkeypatch.setattr(autoalign.provision, "_storyteller", offline)
    for _ in range(4):
        lib.run(per_night=3)
    assert len(posts) == 3 and len(lib.notices) == 1
    monkeypatch.setattr(autoalign.provision, "_storyteller", client)
    assert lib.run("2026-12-06 01:00") == "A"


def test_transient_streak_resets_on_success_and_next_window(library, monkeypatch):
    lib = library
    lib.book("A")
    lib.book("B")
    client = autoalign.provision._storyteller

    def timeout(cfg):
        raise httpx.ConnectTimeout("offline")

    monkeypatch.setattr(autoalign.provision, "_storyteller", timeout)
    lib.run()
    lib.run()
    monkeypatch.setattr(autoalign.provision, "_storyteller", client)
    assert lib.run() == "A"
    lib.status("A", "ALIGNED")
    monkeypatch.setattr(autoalign.provision, "_storyteller", timeout)
    lib.run()
    lib.run()
    lib.run("2026-12-06 01:00")
    lib.run("2026-12-06 01:10")
    assert not lib.notices
    lib.run("2026-12-06 01:20")
    assert len(lib.notices) == 1


@pytest.mark.parametrize("offset", [-6, 9])
def test_local_midnight_for_eligibility_and_errors(library, monkeypatch, offset):
    class LocalDateTime(datetime):
        @classmethod
        def fromisoformat(cls, value):
            return super().fromisoformat(value).replace(tzinfo=timezone(timedelta(hours=offset)))

    monkeypatch.setattr(autoalign, "datetime", LocalDateTime)
    midnight = datetime(2026, 12, 1) - timedelta(hours=offset)
    for uid, stamp in [("early", midnight - timedelta(seconds=1)), ("eligible", midnight)]:
        library.book(uid, stamp.isoformat() + "Z")
        library.book(uid + "-error", str(stamp))
        library.status(uid + "-error", "ERROR")
    assert library.run() == "eligible"
    assert library.notices == ["Storyteller couldn't align eligible-error"]


def test_error_notification_respects_since_even_while_busy(library):
    library.book("old", "2026-11-30")
    library.book("new")
    library.status("old", "ERROR")
    library.status("new", "ERROR")
    library.status("other", "PROCESSING")
    library.run()
    library.run()
    assert library.notices == ["Storyteller couldn't align new"]


def test_login_failure_pauses_until_next_window(library, monkeypatch):
    logins, admins = [], []

    def fail(cfg):
        logins.append(1)
        raise autoalign.provision.Failed("private reason")

    monkeypatch.setattr(autoalign.provision, "_storyteller", fail)
    monkeypatch.setattr(autoalign.notify, "send", lambda *a, **kw: admins.append((a[3], kw["to_admins"])))
    library.book("A")
    for at in ("04 22:00", "05 01:00", "05 22:00", "06 00:01"):
        library.run("2026-12-" + at, start="22:00", end="06:00")
    assert len(logins) == len(admins) == 2
    assert all(admin and "login" in msg.lower() and "private" not in msg for msg, admin in admins)
    assert not library.posts


@pytest.mark.parametrize("code", [401, 403])
def test_rejected_token_pauses_night_without_using_book_retry(library, code):
    library.book("A")
    library.response.code = code
    library.run()
    library.run("2026-12-05 01:10")
    assert len(library.posts) == len(library.notices) == 1
    assert "login" in library.notices[0].lower()
    library.response.code = 202
    assert library.run("2026-12-06 01:00") == "A"


def test_missing_result_does_not_block_following_nights(library):
    lib = library
    lib.book("A")
    lib.book("B")
    assert lib.run() == "A"
    assert not lib.notices
    lib.run("2026-12-05 08:00")
    assert not lib.notices
    assert lib.run("2026-12-05 02:00") is None
    assert lib.notices == ["Storyteller accepted A but never started it"]
    assert lib.run("2026-12-06 01:00") == "B"
    assert len(lib.notices) == 1


def test_missing_start_checked_even_when_busy_and_at_limit(library):
    library.book("A")
    assert library.run(per_night=1) == "A"
    library.status("other", "QUEUED")
    library.run("2026-12-05 01:10", per_night=1)
    assert library.notices == ["Storyteller accepted A but never started it"]


# ── early start: from `early_from`, only while the computers are free ────────────────────────
import http.server  # noqa: E402
import json  # noqa: E402
import threading  # noqa: E402

EARLY = dict(early_from="18:00", per_night=1)


@pytest.fixture
def gate():
    """A stand-in for whisper-lb's /idle: answers whatever `reply` holds and counts the calls."""
    reply = SimpleNamespace(status=200, body=json.dumps({"free": True, "machines": {}}).encode(), hits=0)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            reply.hits += 1
            self.send_response(reply.status)
            self.send_header("Content-Length", str(len(reply.body)))
            self.end_headers()
            self.wfile.write(reply.body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    reply.url = f"http://127.0.0.1:{server.server_port}/idle"
    yield reply
    server.shutdown()
    server.server_close()


def nights(lib):
    with closing(sqlite3.connect(lib.state)) as con:
        return con.execute("SELECT uuid, night FROM autoalign_starts ORDER BY rowid").fetchall()


def test_evening_start_allowed_when_the_computers_are_free(library, gate):
    lib = library
    lib.book("A")
    assert lib.run("2026-12-05 20:00", idle_url=gate.url, **EARLY) == "A"
    assert gate.hits == 1 and lib.posts == ["/api/v2/books/A/process"]
    assert not lib.notices


@pytest.mark.parametrize("status,body", [
    (200, b'{"free": false}'), (200, b'{"free": "true"}'), (200, b'{"machines": {}}'), (200, b'[true]'),
    (200, b'not json'), (500, b'{"free": true}')])
def test_evening_start_refused_unless_free_is_true(library, gate, status, body):
    lib = library
    lib.book("A")
    gate.status, gate.body = status, body
    assert lib.run("2026-12-05 20:00", idle_url=gate.url, **EARLY) is None
    assert gate.hits == 1 and not lib.posts and not lib.notices


def test_unreachable_gate_skips_quietly_and_costs_nothing(library, gate):
    lib = library
    lib.book("A")
    dead = "http://127.0.0.1:9/idle"  # nothing listens on the discard port
    assert lib.run("2026-12-05 20:00", idle_url=dead, **EARLY) is None
    assert lib.run("2026-12-05 20:10", idle_url="", **EARLY) is None
    assert not lib.posts and not lib.notices
    assert lib.run("2026-12-05 20:20", idle_url=gate.url, **EARLY) == "A"  # the skipped checks used up nothing


def test_gate_that_never_answers_gives_up_within_the_timeout(library, monkeypatch):
    lib = library
    lib.book("A")
    import socket
    silent = socket.socket()
    silent.bind(("127.0.0.1", 0))
    silent.listen(1)
    monkeypatch.setattr(autoalign, "IDLE_TIMEOUT_S", 0.5)
    try:
        assert lib.run("2026-12-05 20:00", idle_url=f"http://127.0.0.1:{silent.getsockname()[1]}/idle", **EARLY) is None
    finally:
        silent.close()
    assert not lib.posts and not lib.notices


def test_no_early_start_by_default_or_outside_the_early_hours(library, gate):
    lib = library
    lib.book("A")
    assert lib.run("2026-12-05 20:00", idle_url=gate.url) is None  # no early_from: today's behaviour
    assert lib.run("2026-12-05 17:59", idle_url=gate.url, **EARLY) is None
    assert lib.run("2026-12-05 08:00", idle_url=gate.url, **EARLY) is None  # after the window closed
    assert gate.hits == 0 and not lib.posts


def test_the_gate_is_not_asked_during_the_regular_window(library, gate):
    lib = library
    lib.book("A")
    gate.body = b'{"free": false}'
    assert lib.run("2026-12-05 01:00", idle_url=gate.url, **EARLY) == "A"  # busy computers don't matter any more
    assert gate.hits == 0


def test_early_from_inside_the_window_is_ignored(library, gate):
    lib = library
    lib.book("A")
    opts = dict(early_from="03:00", idle_url=gate.url, per_night=1)
    assert lib.run("2026-12-05 08:00", **opts) is None and gate.hits == 0
    assert lib.run("2026-12-05 03:00", **opts) == "A" and gate.hits == 0


@pytest.mark.parametrize("at,start,end,expected", [
    ("2026-12-05 17:59", "01:00", "07:00", None),
    ("2026-12-05 18:00", "01:00", "07:00", "2026-12-06"),
    ("2026-12-05 23:59", "01:00", "07:00", "2026-12-06"),
    ("2026-12-06 00:30", "01:00", "07:00", "2026-12-06"),
    ("2026-12-06 00:59", "01:00", "07:00", "2026-12-06"),
    ("2026-12-06 01:00", "01:00", "07:00", None),  # the regular window's own date logic
    # a window that itself crosses midnight keeps the date it opened on
    ("2026-12-05 18:00", "22:00", "06:00", "2026-12-05"),
    ("2026-12-05 21:59", "22:00", "06:00", "2026-12-05"),
    ("2026-12-05 22:00", "22:00", "06:00", None)])
def test_early_night_date_is_the_date_the_regular_window_will_use(at, start, end, expected):
    now = datetime.fromisoformat(at)
    assert autoalign._early_night(now, start, end, "18:00") == expected
    if expected:
        opens = datetime.combine(now.date() + timedelta(days=now.strftime("%H:%M") >= start), datetime.strptime(start, "%H:%M").time())
        assert autoalign._night(opens, start, end) == expected  # the same night the window reports


def test_evening_and_morning_share_one_night_across_midnight(library, gate):
    lib = library
    for uid in "ABC":
        lib.book(uid)
    opts = dict(idle_url=gate.url, early_from="18:00", per_night=2)
    assert lib.run("2026-12-05 20:00", **opts) == "A"
    lib.status("A", "ALIGNED")
    assert lib.run("2026-12-06 00:30", **opts) == "B"  # after midnight, before the window
    lib.status("B", "ALIGNED")
    assert nights(lib) == [("A", "2026-12-06"), ("B", "2026-12-06")]
    assert lib.run("2026-12-06 01:00", **opts) is None  # the night's two are spent
    assert lib.run("2026-12-06 03:00", **opts) is None
    assert lib.posts == ["/api/v2/books/A/process", "/api/v2/books/B/process"]
    assert lib.run("2026-12-06 18:00", **opts) == "C"  # the next night starts fresh
    assert nights(lib)[-1] == ("C", "2026-12-07")


def test_morning_still_gets_its_share_when_the_evening_used_part(library, gate):
    lib = library
    for uid in "ABC":
        lib.book(uid)
    opts = dict(idle_url=gate.url, early_from="18:00", per_night=2)
    assert lib.run("2026-12-05 22:00", **opts) == "A"
    lib.status("A", "ALIGNED")
    assert lib.run("2026-12-06 01:00", **opts) == "B"
    lib.status("B", "ALIGNED")
    assert lib.run("2026-12-06 02:00", **opts) is None


def test_one_book_at_a_time_covers_the_evening_and_the_morning(library, gate):
    lib = library
    lib.book("A")
    lib.book("B")
    opts = dict(idle_url=gate.url, early_from="18:00", per_night=5)
    assert lib.run("2026-12-05 20:00", **opts) == "A"
    lib.status("A", "PROCESSING")
    assert lib.run("2026-12-05 21:00", **opts) is None  # still aligning
    assert lib.run("2026-12-06 01:00", **opts) is None
    assert lib.run("2026-12-06 05:00", **opts) is None
    lib.status("A", "ALIGNED")
    assert lib.run("2026-12-06 05:10", **opts) == "B"


def test_busy_evening_does_not_hold_back_the_morning(library, gate):
    lib = library
    lib.book("A")
    gate.body = b'{"free": false}'
    opts = dict(idle_url=gate.url, early_from="18:00", per_night=1)
    assert lib.run("2026-12-05 20:00", **opts) is None and gate.hits == 1
    assert lib.run("2026-12-06 01:00", **opts) == "A" and gate.hits == 1
