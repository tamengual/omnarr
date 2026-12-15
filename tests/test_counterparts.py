import json
import sqlite3
from contextlib import closing

import pytest

from app import counterparts, notify, wanted

DAY = 86400


@pytest.fixture
def library(tmp_path):
    index = tmp_path / "index.db"
    state = tmp_path / "state.db"
    with closing(sqlite3.connect(index)) as db:
        db.execute("""CREATE TABLE works (id PRIMARY KEY, title, kind, authors, formats, hidden, adult, added,
                                         series_index, duration, year, series, narrators, description)""")
        db.execute("CREATE TABLE meta (k PRIMARY KEY, v)")
        with db:
            db.execute("""INSERT INTO meta VALUES ('stats','{"errors":{}}')""")

    def book(title, added="2026-01-01", formats=("ebook",), authors=("A. Writer",),
             kind="book", hidden=0, adult=0, work_id=None, series_index=None, duration=None, year=None, series=None,
             narrators=(), description=None):
        with closing(sqlite3.connect(index)) as db, db:
            db.execute("INSERT OR REPLACE INTO works VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (work_id or title, title, kind, json.dumps(authors), json.dumps(formats),
                        hidden, adult, added, series_index, duration, year, series, json.dumps(narrators), description))

    def run(now=100000, **options):
        return counterparts.run(state, index, {"enabled": True, **options}, now)

    return book, run, state


@pytest.mark.parametrize("label", [
    "5-Book Boxed Set", "Books 1-5 Bundle", "Box Set", "Boxed Set", "Bundle", "Omnibus",
    "Collection of Stories", "Complete Series", "Trilogy Set", "5-Book Edition",
    "Books 1–5", "Books 1 to 5", "Volumes 1-5",
])
def test_no_pack_candidates(library, label):
    book, run, state = library
    title = "A Song of Ice and Fire: " + label
    book(title)
    book("Audio " + title, formats=["audiobook"], authors=["Other Author"])
    assert run() == 0
    with closing(sqlite3.connect(state)) as db:
        assert not db.execute("SELECT 1 FROM counterparts").fetchone()


def test_raw_pack_label_survives_display_cleanup(library):
    book, run, state = library
    book("A Song of Ice and Fire", work_id="set")
    with closing(sqlite3.connect(state.parent / "index.db")) as db, db:
        db.execute("CREATE TABLE editions (work_id, format, title)")
        db.execute("INSERT INTO editions VALUES ('set','ebook','A Song of Ice and Fire (Complete Series)')")
    assert run() == 0


@pytest.mark.parametrize("title,series", [
    ("The Lantern Quintet", "Lantern Saga"), ("The Lantern Quintet", None),
    ("The Earthsea Quartet", "Earthsea"), ("A River Sextet", "The River Series"),
    ("Shadow Omnibus", "Shadow"),
])
def test_series_set_names_only(library, title, series):
    book, run, state = library
    book(title, series=series)
    book("The Lantern Quintet: A New Beginning", series="Shadow")
    book("The First Salt War", series="The First Salt War")
    book("The Midnight Quartet", series="Shadow")
    assert run(per_day=10) == 3
    assert title not in {r["title"] for r in wanted.list_all(state)}


@pytest.mark.parametrize("credit", ["The Great Courses", "AUDIBLE ORIGINALS", "Audible Studios", "Audible Studios (Author)"])
def test_non_book_credit_anywhere(library, credit):
    book, run, state = library
    book("One", authors=["A. Writer", credit], formats=["audiobook"])
    book("Two", authors=["A. Writer; " + credit])
    assert run() == 0


@pytest.mark.parametrize("suffix", [" (Sample)", " - sample"])
def test_skip_calibre_samples(library, suffix):
    book, run, state = library
    book("Saltmarch" + suffix)
    book("Sample Size")
    assert run() == 1
    assert wanted.list_all(state)[0]["title"] == "Sample Size"


def test_folder_names_are_exact(library):
    book, run, state = library
    for title in ("EXTRAS", "Bonus", "Bonus Material", "Audio", "Disc 12", "cd 3", "Part 1", "Unknown", "Untitled"):
        book(title)
    book("The Unknown")
    book("Part 1: A Beginning")
    assert run(per_day=20, max_open=20) == 2
    assert {r["title"] for r in wanted.list_all(state)} == {"The Unknown", "Part 1: A Beginning"}


def test_explicit_edition_number_takes_priority_over_bare_number(library):
    book, run, state = library
    book("Tales", work_id="a")
    with closing(sqlite3.connect(state.parent / "index.db")) as db, db:
        db.execute("CREATE TABLE editions (work_id, format, title)")
        db.execute("INSERT INTO editions VALUES ('a','ebook','Tales 3'),('a','ebook','Tales, Vol. 4')")
    assert run() == 1
    assert wanted.list_all(state)[0]["title"] == "Tales, Vol. 4"


def test_garbage_titles(library):
    book, run, state = library
    for title in ("Some HTTP mirror", "WWW.example", "Books.com/download", "x" * 151, "y" * 150):
        book(title)
    assert run(per_day=10) == 1
    assert wanted.list_all(state)[0]["title"] == "y" * 150


@pytest.mark.parametrize("authors", [
    ["Ann Smith - translator; Bo Smith"], ["Ann Smith (Translator)", "Bo Smith", "Another Author"],
    ["Narrator", "Jane Smith - essay", "Bo Smith"],
])
def test_queue_first_author_without_a_role(library, authors):
    book, run, state = library
    book("The Four-Wave Problem", authors=authors)
    assert run() == 1
    assert wanted.list_all(state)[0]["author"] == "Bo Smith"
    with closing(sqlite3.connect(state)) as db:
        assert db.execute("SELECT author FROM counterparts").fetchone()[0] == "Bo Smith"


def test_translator_before_author(library):
    book, run, state = library
    book("The Ledger of Seasons", authors=["Ann Smith - Translator Korvan"])
    assert run() == 1
    assert wanted.list_all(state)[0]["author"] == "Korvan"


def test_role_only_credits_are_not_authors(library):
    book, run, state = library
    book("No name", authors=["translator", "(Editor)", "essay"])
    assert run() == 0


@pytest.mark.parametrize("status", ["searching", "done", "removed"])
def test_normalized_history_is_format_specific(library, status):
    book, run, state = library
    wid = wanted.add(state, "The Hollowmere", "Tolbury", "audiobook")
    if status == "removed":
        wanted.remove(state, wid)
    elif status == "done":
        with closing(sqlite3.connect(state)) as db, db:
            db.execute("UPDATE wanted_books SET status='done'")
    book("The Hollowmere (Illustrated)")
    book("The Burrower")
    wanted.add(state, "Burrower", "Tolbury", "ebook")
    assert run() == 1
    assert [r["title"] for r in wanted.list_all(state) if r["work_id"]] == ["The Burrower"]


def test_normalized_history_within_batch_keeps_separate_volumes(library):
    book, run, state = library
    book("The Hollowmere")
    book("Hollowmere (Illustrated)")
    book("Sword Art Online 1: Aincrad")
    book("Sword Art Online 2: Aincrad")
    assert run(per_day=10) == 3
    assert sum("Aincrad" in r["title"] for r in wanted.list_all(state)) == 2


def test_identical_request_titles_cannot_share_a_wanted_id(library):
    book, run, state = library
    for i in (1, 2):
        book("Aincrad", work_id=str(i), series_index=i)
    assert run() == 1
    assert len(wanted.list_all(state)) == 1


def test_reference_and_recipe_titles_ebook_only(library):
    book, run, state = library
    for title in ("Anatomy (1st Edition)", "Biology (2nd edition)", "Chemistry (3rd Edition)", "Physics (10th Edition)",
                  "USMLE Step 1", "The Winter Cookbook", "Toast Recipes", "Principles of Medical Care",
                  "Principles of Modern Clinical Practice", "Clinical Anatomy"):
        book(title)
    book("Principles of Magic")
    book("The Lost Cookbook", formats=["audiobook"])
    assert run(per_day=20, max_open=20) == 2
    assert {r["title"] for r in wanted.list_all(state)} == {"Principles of Magic", "The Lost Cookbook"}


@pytest.mark.parametrize("metadata", [
    {"narrators": ["A. Reader", "Full Cast"]},
    {"description": "Available exclusively on Audible."},
    {"description": "An Audible Original production."},
    {"description": "New Audible Original drama."},
])
def test_audio_production_metadata_only_excludes_audiobooks(library, metadata):
    book, run, state = library
    book("Drama", formats=["audiobook"], **metadata)
    book("Print", **metadata)
    book("Recording", formats=["audiobook"], description="Also available on Audible.")
    assert run() == 2
    assert {r["title"] for r in wanted.list_all(state)} == {"Print", "Recording"}


def test_audio_duration_cutoff(library):
    book, run, state = library
    for title, duration in [("Short", 7199.9), ("Long", 7200), ("Unknown Duration", None)]:
        book(title, formats=["audiobook", "readalong"], duration=duration)
    book("Print", duration=30)
    assert run(per_day=10) == 3
    assert {r["title"] for r in wanted.list_all(state)} == {"Long", "Unknown Duration", "Print"}


@pytest.mark.parametrize("fmt,phrases", [
    ("audiobook", ["Audible Sessions", "Audible Original", "Audible Originals", "Lecture", "Interview",
                   "Podcast", "Great Courses", "The Daily Show"]),
    ("ebook", ["Manual", "Handbook", "Textbook", "Travel Guide", "Lonely Planet", "Rick Steves",
               "Dictionary", "Workbook"]),
])
def test_non_book_titles_by_format(library, fmt, phrases):
    book, run, state = library
    for phrase in phrases:
        book("Some " + phrase + " Material", formats=[fmt], duration=36000)
    book("Interview with the Vampire", formats=["ebook"])
    book("A Manual of Style", formats=["audiobook"])
    assert run(per_day=20, max_open=20) == 2
    assert {r["title"] for r in wanted.list_all(state)} == {"Interview with the Vampire", "A Manual of Style"}


@pytest.mark.parametrize("edition", [
    "Starfall, The Ninth Beacon: The Shadow of Veyra (The Veyra Novels Book 2)",
    "Starfall: The Ninth Beacon - The Veyra Novels: The Shadow of Veyra",
    "Book 2: The Shadow of Veyra",
    "Starfall: The Veyra Novels Book 2 - The Shadow of Veyra",
    "The Shadow of Veyra: Special Edition",
])
def test_wrapped_title_matches_in_both_paths(library, edition):
    book, run, state = library
    title = "The Shadow of Veyra"
    book(title, authors=["R. J. Pell"])
    book(edition, formats=["audiobook"], authors=["R. J. Pell"])
    row = dict(work_id=None, title=title, author="R. J. Pell", format="audiobook")
    assert wanted._in_library(state.parent / "index.db", row)
    assert not wanted._in_library(state.parent / "index.db", dict(row, author="Other Writer"))
    assert run() == 0


@pytest.mark.parametrize("edition", [
    "A Parade of Horribles - Dungeon Crawler Carl, Book 8",
    "A Parade of Horribles: Dungeon Crawler Carl, Book 8",
    "A Parade of Horribles – A Dungeon Crawler Carl Novel",
])
def test_series_suffixed_library_title_counts_as_arrived(library, edition):
    book, run, state = library
    book(edition, authors=["Matt Dinniman"])
    row = dict(work_id=None, title="A Parade of Horribles", author="Matt Dinniman", format="ebook")
    assert wanted._in_library(state.parent / "index.db", row)
    assert not wanted._in_library(state.parent / "index.db", dict(row, author="Other Writer"))


@pytest.mark.parametrize("wanted_title,library_title", [
    ("A Parade of Horribles, Book 7", "A Parade of Horribles - Dungeon Crawler Carl, Book 8"),
    ("Dune", "Dune: Messiah"),
])
def test_head_match_still_refuses_other_volumes_and_subtitled_books(library, wanted_title, library_title):
    book, run, state = library
    book(library_title, authors=["Matt Dinniman"])
    row = dict(work_id=None, title=wanted_title, author="Matt Dinniman", format="ebook")
    assert not wanted._in_library(state.parent / "index.db", row)


def test_different_numbers_before_the_same_subtitle(library):
    book, run, state = library
    title = "Sword Art Online 1: Aincrad"
    book(title)
    book("Sword Art Online 2: Aincrad", formats=["audiobook"])
    row = dict(work_id=None, title=title, author="A. Writer", format="audiobook")
    assert not wanted._in_library(state.parent / "index.db", row)
    assert run() == 2


@pytest.mark.parametrize("source", ["calibre", "abs", "bookbridge", "manual_pairs", "storyteller", "komga"])
def test_index_errors_skip_even_first_scan(library, source, caplog):
    book, run, state = library
    book("Incomplete")
    with closing(sqlite3.connect(state.parent / "index.db")) as db:
        with db:
            db.execute("UPDATE meta SET v=?", (json.dumps({"errors": {source: "private details"}}),))
        assert run() == 0
        assert source in caplog.text and "private details" not in caplog.text
        with db:
            db.execute("""UPDATE meta SET v='{"errors":{}}'""")
    assert run(backfill=False) == 0  # first healthy scan is still backlog
    assert run() == 1


def _build(state, stamp, **errors):
    with closing(sqlite3.connect(state.parent / "index.db")) as db, db:
        db.execute("UPDATE meta SET v=?", (json.dumps(dict(errors=errors, built_at=str(stamp))),))


@pytest.mark.parametrize("source", ["progress", "stash", "jellyfin", "plex", "sonarr", "radarr", "romm",
                                    "music", "custom_library"])
def test_non_book_error_does_not_block_requests(library, source):
    book, run, state = library
    book("Read")
    _build(state, 1, **{source: "offline"})
    assert run() == 1
    book("Second")
    _build(state, 2, abs="offline", **{source: "offline"})
    assert run() == 0


def test_book_index_alert_once_per_continuous_pause(library, monkeypatch):
    book, run, state = library
    sent = []
    monkeypatch.setattr(notify, "send", lambda *a, **kw: sent.append((a[2], a[4], kw["to_admins"])))
    book("Waiting")
    for start in (0, 3 * DAY):
        _build(state, start, calibre="private details")
        assert run(now=start) == 0
        _build(state, start + DAY - 1, abs="private details", plex="private details")
        assert run(now=start + DAY - 1) == 0
        assert len(sent) == int(start > 0)
        assert run(now=start + DAY) == run(now=start + DAY + 1) == 0
        assert len(sent) == 1 + int(start > 0)
        _build(state, start + DAY + 2, plex="offline")
        assert run(now=start + DAY + 2) == int(start == 0)
    for event, message, admin in sent:
        assert event == "request_attention" and admin and "24" in message and "abs" in message
        assert "private" not in message and "plex" not in message


def test_pair_drop_alert_and_stable_recovery(library, monkeypatch):
    book, run, state = library
    sent = []
    monkeypatch.setattr(notify, "send", lambda *a, **kw: sent.append((a[2], kw["to_admins"])))
    both = ["ebook", "audiobook"]
    for i in range(60):
        book(str(i), formats=both)
    assert run(now=0) == 0
    for i in range(10):
        book(str(i))
    for age in (0, DAY - 1, DAY, 2 * DAY):
        _build(state, age)
        assert run(now=100 + age) == 0
        assert len(sent) == int(age >= DAY)
    assert run(now=100 + 3 * DAY) == 0  # stale snapshot
    book("0", formats=both)  # 51 vs 50, exactly 2%
    _build(state, 3 * DAY)
    assert run(now=100 + 3 * DAY) == 3
    assert sent == [("request_attention", True)]
    with closing(sqlite3.connect(state)) as db:
        assert db.execute("SELECT v FROM settings WHERE k='counterpart_pairs'").fetchone()[0] == "51"


@pytest.mark.parametrize("interrupt", ["error", "drift"])
def test_unhealthy_or_unstable_build_restarts_three_days(library, interrupt):
    book, run, state = library
    both = ["ebook", "audiobook"]
    for i in range(10):
        book(str(i), formats=both)
    assert run(now=0) == 0
    book("0")
    book("1")
    assert run(now=DAY) == 0
    if interrupt == "error":
        _build(state, 2, calibre="offline")
    else:
        book("2")
        _build(state, 2)
    assert run(now=2 * DAY) == 0
    _build(state, 3)
    assert run(now=3 * DAY) == 0
    _build(state, 4)
    assert run(now=4 * DAY) == 0
    _build(state, 6)
    assert run(now=6 * DAY) == (3 if interrupt == "drift" else 2)


def test_pair_loss_uses_last_good_count(library, caplog):
    book, run, state = library
    both = ["ebook", "audiobook", "readalong"]
    for i in range(10):
        book(str(i), formats=both)
    assert run() == 0
    book("0")
    book("1")
    assert run() == run() == 0
    assert "10" in caplog.text and "8" in caplog.text
    assert not wanted.list_all(state)
    book("1", formats=both)
    assert run() == 1  # exactly 10% is allowed


def test_other_work_with_same_book_skipped_without_spending_budget(library):
    book, run, state = library
    book("Jane Eyre", authors=["Another Name", "Charlotte Brontë"])
    book("Jane Eyre (Unabridged)", formats=["audiobook"], authors=["Bronte Charlotte Editor"])
    book("1984", authors=["George Orwell"])
    book("1984", work_id="guide", formats=["audiobook"], authors=["Gaby Schneidereit"])
    book("Another Title", authors=["Charlotte Brontë"])
    assert run(per_day=10) == 3
    with closing(sqlite3.connect(state)) as db:
        assert not db.execute("SELECT 1 FROM counterparts WHERE skipped IS NOT NULL").fetchone()
    assert {r["work_id"] for r in wanted.list_all(state)} == {"1984", "guide", "Another Title"}


@pytest.mark.parametrize("author", ["Celeste Ng", "Ng, Celeste", "Yiyun Li", "Amos Oz", "A. X"])
def test_short_surname_matches_other_work(library, author):
    book, run, state = library
    book("Short", authors=[author])
    book("Short", work_id="audio", formats=["audiobook"], authors=[author])
    assert run() == 0
    assert not wanted.list_all(state)


@pytest.mark.parametrize("title,edition", [
    ("Gideon the Ninth", "Gideon the Ninth (The Locked Tomb Series Book 1)"),
    ("I Am Number Four", "I Am Number Four (Lorien Legacies, Book 1)"),
    ("Catch-22", "Catch-22 (Catch-22, #1)"),
])
def test_trailing_title_number_is_not_a_series_marker(library, title, edition):
    book, run, state = library
    book(title)
    book(edition, formats=["audiobook"])
    for name, fmt in [(title, "audiobook"), (edition, "ebook")]:
        row = dict(work_id=None, title=name, author="A. Writer", format=fmt)
        assert wanted._in_library(state.parent / "index.db", row)
    assert run() == 0


@pytest.mark.parametrize("legacy", [False, True])
def test_twin_disappears(library, legacy):
    book, run, state = library
    book("Saltmarch")
    book("Saltmarch", work_id="twin", formats=["audiobook"])
    assert run() == 0
    if legacy:
        with closing(sqlite3.connect(state)) as db, db:
            db.execute("UPDATE counterparts SET skipped='have-elsewhere'")
    book("Saltmarch", work_id="twin", formats=[])
    assert run() == 1
    assert wanted.list_all(state)[0]["work_id"] == "Saltmarch"


@pytest.mark.parametrize("title,author,series,other", [
    ("Landfall", "Irwin Ashby", "Landfall", "Landfall"),
    ("The Last Lantern", "Otis Scott Carr", "Warden's Saga", "Lantern Saga"),
])
def test_same_book_different_cataloguing(library, title, author, series, other):
    book, run, state = library
    book(title, authors=[author], series=series, series_index=3)
    book(title, authors=[author], series=other, series_index=1, formats=["audiobook"], work_id="abs")
    assert run() == 0
    row = dict(work_id=title, title=title, author=author, format="audiobook")
    assert wanted._in_library(state.parent / "index.db", row)


@pytest.mark.parametrize("year,audio_year,author,count", [
    (2024, 2024, "Paul G. Hartley", 0), (2024, 2023, "Paul G. Hartley", 2),
    (None, None, "Paul G. Hartley", 2), (2024, None, "Paul G. Hartley", 2),
    (2024, 2024, "Paul Other", 2),
])
def test_main_title_twin_only_for_counterparts(library, year, audio_year, author, count):
    book, run, state = library
    book("Sundering", authors=["Paul G. Hartley"], year=year)
    book("Sundering: The Halcyon Engine", authors=[author], year=audio_year, formats=["audiobook"])
    row = dict(work_id="Sundering", title="Sundering", author="Paul G. Hartley", format="audiobook")
    assert not wanted._in_library(state.parent / "index.db", row)
    assert run() == count


@pytest.mark.parametrize("left,right,author", [
    ("1984", "1984", "George Ehrenhaft"),
    ("1984", "1984", "A. Other editor"),
    ("1984", "Summary: 1984", "George Orwell"),
    ("Wings of Fire 1", "Wings of Fire 3", "George Orwell"),
    ("Cellar Walker Wes, Book 1", "Cellar Walker Wes, Book 2", "George Orwell"),
    ("Landfall", "Landfall and Empire", "George Orwell"),
    ("Saltmarch", "Saltmarch Rising", "George Orwell"),
    ("The Weaver's Tale", "The Weaver's Tale: The Graphic Novel", "George Orwell"),
])
def test_other_work_cannot_suppress_different_book(library, left, right, author):
    book, run, state = library
    book(left, authors=["George Orwell editor"], year=2024)
    book(right, authors=[author], formats=["audiobook"], work_id="other", year=2024)
    assert run() >= 1
    assert left in {r["work_id"] for r in wanted.list_all(state)}


@pytest.mark.parametrize("title,marker", [("Tales of the Moon Warden", ", Vol. 4"), ("Outlaws' Anecdotes", ": Volume 2")])
def test_queue_keeps_explicit_edition_number(library, title, marker):
    book, run, state = library
    book(title, work_id="a")
    with closing(sqlite3.connect(state.parent / "index.db")) as db, db:
        db.execute("CREATE TABLE editions (work_id, format, title)")
        db.execute("INSERT INTO editions VALUES ('a','ebook',?)", (title + marker,))
    assert run() == 1
    assert wanted.list_all(state)[0]["title"] in (title + marker, title + ", Vol. " + marker[-1])


def test_two_raw_volumes_get_separate_requests(library):
    book, run, state = library
    for work_id in ("a", "b"):
        book("Tales", work_id=work_id)
    with closing(sqlite3.connect(state.parent / "index.db")) as db, db:
        db.execute("CREATE TABLE editions (work_id, format, title)")
        db.execute("INSERT INTO editions VALUES ('a','ebook','Tales, Vol. 1'),('b','ebook','Tales, Vol. 4')")
    assert run() == 2
    assert {r["title"] for r in wanted.list_all(state)} == {"Tales, Vol. 1", "Tales, Vol. 4"}


@pytest.mark.parametrize("title", ["Cellar Walker Wes", "Gideon the Ninth"])
def test_volume_numbers_survive_display_title_cleanup(library, title):
    book, run, state = library
    book(title, work_id="a")
    book(title, work_id="b", formats=["audiobook"])
    index = state.parent / "index.db"
    with closing(sqlite3.connect(index)) as db, db:
        db.execute("CREATE TABLE editions (work_id, format, title)")
        db.execute("""INSERT INTO editions VALUES ('a','ebook',?), ('b','audiobook',?)""",
                   (title + ", Book 1", title + ", Book 2"))
    row = dict(work_id="a", title=title, author="A. Writer", format="audiobook")
    assert not wanted._in_library(index, row)
    assert run() == 2


@pytest.mark.parametrize("status", ["searching", "downloading", "attention"])
def test_park_after_fourteen_days_and_allow_manual_retry(library, status, monkeypatch):
    book, run, state = library
    book("A")
    assert run(now=100, max_open=1) == 1
    wanted.add(state, "Manual", "Someone", "ebook")
    with closing(sqlite3.connect(state)) as db, db:
        db.execute("UPDATE wanted_books SET status=?,note='stuck' WHERE work_id='A'", (status,))
    assert run(now=99 + 14 * DAY, max_open=1) == 0
    book("B")
    assert run(now=100 + 14 * DAY, max_open=1) == 1
    rows = {r["title"]: r for r in wanted.list_all(state)}
    assert rows["Manual"]["status"] == rows["B"]["status"] == "searching"
    row = rows["A"]
    assert row["status"] == "parked" and row["next_search"] is None
    assert row["note"] == "no luck in 14 days; Search again to retry"
    monkeypatch.setattr(wanted.time, "time", lambda: 101 + 14 * DAY)
    wanted.search_now(state, row["id"])
    run(now=102 + 14 * DAY)
    assert all(r["status"] == "searching" for r in wanted.list_all(state))


def test_parked_frees_slot_and_search_again_restarts(library, monkeypatch):
    book, run, state = library
    book("A")
    book("B")
    assert run(max_open=1) == 1
    wanted.add(state, "Manual", "Writer", "audiobook")
    monkeypatch.setattr(wanted.requests_, "shelfmark_enabled", lambda cfg: True)
    monkeypatch.setattr(wanted, "_in_library", lambda *a: False)
    monkeypatch.setattr(wanted, "_route", lambda *a: ("builtin", None))
    monkeypatch.setattr(wanted, "_resolve_candidate", lambda *a: ("p", "b"))
    monkeypatch.setattr(wanted.requests_, "book_releases", lambda *a: [])

    def tick():
        with closing(sqlite3.connect(state)) as db, db:
            db.execute("UPDATE wanted_books SET next_search=0 WHERE status='searching'")
        wanted.tick(None, state, None)
        return {r["title"]: r for r in wanted.list_all(state)}

    for _ in range(2):
        assert tick()["A"]["status"] == "searching"
    row = tick()["A"]
    assert row["status"] == "parked" and row["next_search"] is None
    assert row["note"] == "no copy found after 3 searches; Search again to retry"
    assert tick()["A"]["attempts"] == 3
    assert tick()["Manual"]["attempts"] == 5
    assert run(max_open=1) == 1
    wanted.search_now(state, row["id"])
    assert tick()["A"]["status"] == "searching"
    assert tick()["A"]["status"] == "searching"
    assert tick()["A"]["status"] == "parked"


def test_eligibility_and_request_history(library):
    book, run, state = library
    book("Hidden", hidden=1)
    book("Private", adult=1)
    book("Comic", kind="comic")
    book("No author", authors=[" "])
    book("Study Guide to the Galaxy")
    book("Saltmarch (French)")
    book("Neither", formats=["readalong", "tracked"])
    book("Both", formats=["ebook", "readalong", "audiobook"])
    book("Past")
    book("Removed")
    book("Open")
    wanted.add(state, "PAST", "Writer", "audiobook")
    with closing(sqlite3.connect(state)) as db, db:
        db.execute("UPDATE wanted_books SET status='done'")
    wanted.remove(state, wanted.add(state, "Removed", "Writer", "audiobook"))
    wanted.add(state, "Open", "Writer", "audiobook")
    book("Listen", formats=["audiobook", "readalong"])
    book("Read", formats=["ebook", "tracked"])
    book("Read", work_id="another-edition")
    assert run(per_day=20) == 2
    auto = [r for r in wanted.list_all(state) if r["work_id"]]
    assert {(r["title"], r["format"]) for r in auto} == {("Read", "audiobook"), ("Listen", "ebook")}
    assert all(r["account_id"] is None and r["note"] == "auto: other half of a book you have" for r in auto)


def test_new_first_backlog_order_and_rolling_limit(library):
    book, run, state = library
    book("Older", "2026-02-01")
    book("Recent", "2026-03-01")
    book("Now hidden", "2026-04-01")
    assert run(backfill=False) == 0
    with closing(sqlite3.connect(state)) as db:
        assert db.execute("SELECT count(*) FROM counterparts").fetchone()[0] == 3
    book("Now hidden", hidden=1)
    book("Second", "2026-05-01")
    book("First", "2026-04-01")
    assert run(now=100010) == 3
    rows = sorted(wanted.list_all(state), key=lambda r: r["id"])
    assert [r["title"] for r in rows] == ["First", "Second", "Recent"]
    wanted.remove(state, rows[0]["id"])
    assert run(now=100010 + 86399) == 0
    assert run(now=100010 + 86400) == 1
    assert {r["title"] for r in wanted.list_all(state)} == {"Older", "Recent", "Second"}
    assert run(now=300000) == 0
    with closing(sqlite3.connect(state)) as db:
        assert db.execute("SELECT skipped FROM counterparts WHERE work_id='First'").fetchone()[0] == "removed"


def test_empty_first_scan_and_open_limit(library):
    book, run, state = library
    assert counterparts.run(state, None, {}) == 0
    assert run() == 0
    wanted.add(state, "Manual", "Author", "ebook")
    for title in ("A", "B", "C"):
        book(title)
    assert run(backfill=False, max_open=1) == 1
    with closing(sqlite3.connect(state)) as db, db:
        db.execute("UPDATE wanted_books SET status='downloading' WHERE work_id='A'")
    assert run(now=200000, max_open=1) == 0
    with closing(sqlite3.connect(state)) as db, db:
        db.execute("UPDATE wanted_books SET status='attention' WHERE work_id='A'")
    assert run(now=200001, max_open=1) == 1
    assert run(now=200002, max_open=1) == 0
