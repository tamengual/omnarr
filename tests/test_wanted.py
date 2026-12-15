import json
import sqlite3
from contextlib import closing

import pytest

from app import normalize, notify, wanted
from app.wanted import _rank, acceptable


@pytest.mark.parametrize("title,author,credits,expected", [
    ("Brave New World", "Aldous Huxley", ["Huxley Aldous Huxley Aldous Leonard"], True),
    ("Brave New World", "Huxley Aldous Huxley Aldous Leonard", ["Aldous Huxley"], True),
    ("Jane Eyre", "Charlotte Brontë", ["Bronte"], True),
    ("Jane Eyre", "Bronte", ["Charlotte Brontë"], True),
    ("Snowman", "Jo Nesbø", ["Nesbo"], True),
    ("Solitude", "García Márquez", ["Garcia Marquez"], True),
    ("Ice Princess", "Other Writer; Camilla Lackberg", ["Othername", "Läckberg"], True),
    ("Short", "A. Li", ["B. Li"], True),
    ("Short", "A. Li", ["Li Jones"], False),
    ("Short", "Celeste Ng", ["Ng, Celeste"], True),
    *(("Short", name, [name], True) for name in ("Celeste Ng", "Ng, Celeste", "Yiyun Li", "Amos Oz", "A. X")),
    ("1984", "George Orwell", ["Orwell, George"], True),
    ("1984", "George Orwell", ["Patryk Lapinski, Ewa Norman George Orwell"], True),
    ("1984", "George Orwell", ["Patryk Lapinski", "George Orwell"], True),
    ("1984", "George Orwell", ["Gaby Schneidereit"], False),
    ("1984", "George Orwell", ["George Ehrenhaft"], False),
    ("1984", "Orwell, George", ["George Ehrenhaft"], False),
    ("Politics", "Roy Jenkins", ["Roy Hattersley"], False),
    ("Poems", "Czesław Miłosz", ["Czeslaw Milosz"], True),
    ("1984", "George Orwell", ["Orwellian"], False),
    *(("1984", f"George Orwell {word}", [f"Anne Jones {word}"], False)
      for word in """and von van der de la le editor editors translator translated foreword
                     introduction narrator unknown author various""".split()),
])
def test_library_author_words(tmp_path, title, author, credits, expected):
    index = tmp_path / "index.db"
    with closing(sqlite3.connect(index)) as db, db:
        db.execute("CREATE TABLE works (id, kind, title, authors, formats, series_index)")
        db.execute("INSERT INTO works VALUES ('id','book',?,?,?,NULL)", (title, json.dumps(credits), '["ebook"]'))
    row = dict(work_id=None, title=title, author=author, format="ebook")
    assert wanted._in_library(index, row) is expected
    assert not wanted._in_library(index, dict(row, title="A Different Book"))
    assert wanted._in_library(index, dict(row, work_id="id"))


def test_fold_additional_letters():
    assert normalize.fold("ŁĐıÞÐŒ") == "ldithdoe"


@pytest.mark.parametrize("title,other", [
    ("He Who Fights with Monsters 2", "He Who Fights with Monsters 3"),
    ("Cellar Walker Wes, Book 1", "Cellar Walker Wes, Book 2"),
    ("Sword Art Online, Vol. 1", "Sword Art Online, Vol. 2"),
    ("Wings of Fire 1", "Wings of Fire 3"),
    ("Wings of Fire 1", "Wings of Fire 3 (Unabridged)"),
    ("Wings of Fire (Part One)", "Wings of Fire (Volume Twenty)"),
    ("Wings of Fire (#2)", "Wings of Fire (#3)"),
    ("Wings of Fire (First)", "Wings of Fire (Twentieth)"),
    ("1984", "SparkNotes: 1984"),
    ("1984", "1984 (Study Guide)"),
])
@pytest.mark.parametrize("work_id", [None, "id"])
def test_wrong_volume_or_guide_veto_only_applies_to_fallback(tmp_path, title, other, work_id):
    index = tmp_path / "index.db"
    with closing(sqlite3.connect(index)) as db, db:
        db.execute("CREATE TABLE works (id, kind, title, authors, formats, series_index)")
        db.execute("""INSERT INTO works VALUES ('id','book',?,'["A. Writer"]','["ebook"]',NULL)""", (other,))
    row = dict(work_id=work_id, title=title, author="A. Writer", format="ebook")
    assert wanted._in_library(index, row) is (work_id == "id")
    assert not wanted._in_library(index, dict(row, format="audiobook"))


def test_requested_title_itself_contains_analysis_of(tmp_path):
    index = tmp_path / "index.db"
    with closing(sqlite3.connect(index)) as db, db:
        db.execute("CREATE TABLE works (id, kind, title, authors, formats)")
        db.execute("""INSERT INTO works VALUES ('id','book','The Analysis of Mind','["Bertrand Russell"]','["ebook"]')""")
    row = dict(work_id=None, title="The Analysis of Mind", author="Bertrand Russell", format="ebook")
    assert wanted._in_library(index, row)
    assert not wanted._in_library(index, dict(row, author="Another Writer"))


def test_library_ignores_conflicting_series_positions(tmp_path):
    index = tmp_path / "index.db"
    with closing(sqlite3.connect(index)) as db, db:
        db.execute("CREATE TABLE works (id, kind, title, authors, formats, series_index)")
        db.execute("""INSERT INTO works VALUES ('source','book','Saga','["A. Writer"]','["audiobook"]',1),
                                                 ('other','book','Saga','["A. Writer"]','["ebook"]',2)""")
    row = dict(work_id="source", title="Saga", author="A. Writer", format="ebook")
    assert wanted._in_library(index, row)
    with closing(sqlite3.connect(index)) as db, db:
        db.execute("UPDATE works SET series_index=1")
    assert wanted._in_library(index, row)


def test_unmatched_download_pauses_after_one_retry(tmp_path, monkeypatch):
    state = tmp_path / "state.db"
    sent = []
    monkeypatch.setattr(notify, "send", lambda *a, **kw: sent.append(a[2]))
    monkeypatch.setattr(wanted.requests_, "shelfmark_enabled", lambda cfg: True)
    monkeypatch.setattr(wanted, "_in_library", lambda *a: False)
    monkeypatch.setattr(wanted.requests_, "shelfmark_activity", lambda cfg: {
        "status": {"complete": {"first": {}, "second": {}, "third": {}}}})
    monkeypatch.setattr(wanted, "_search_once", lambda *a: pytest.fail("unexpected search"))

    def tick():
        wanted.tick(None, state, None)
        return wanted.list_all(state)[0]

    def complete(copy):
        wid = wanted.add(state, "1984", "George Orwell", "ebook", current=copy)
        with closing(sqlite3.connect(state)) as db, db:
            db.execute("UPDATE wanted_books SET last_search=1 WHERE id=?", (wid,))
        return tick()

    assert complete("first")["status"] == "searching"
    row = complete("second")
    assert row["status"] == "attention" and row["tried"] == 2 and row["next_search"] is None
    assert row["note"] == "downloaded twice but it never matched your library — check it"
    assert tick()["status"] == "attention"
    wanted.search_now(state, row["id"])
    assert wanted.list_all(state)[0]["status"] == "searching"
    assert complete("third")["status"] == "attention"
    assert sent == ["request_attention"]
    monkeypatch.setattr(wanted, "_in_library", lambda *a: True)
    assert tick()["status"] == "done"


@pytest.mark.parametrize("name,expected", [
    ("Brontë, Emily", "bronte"), ("Gabriel García Márquez", "marquez"), ("Jo Nesbø", "nesbo"),
    ("Camilla La\u0308ckberg", "lackberg"), ("Ægir", "aegir"), ("Weiß", "weiss"),
])
def test_folded_surname(name, expected):
    assert normalize.surname(name) == expected


def test_existing_download_history_migrates_misses_and_repeated_tries(tmp_path):
    state = tmp_path / "state.db"
    with closing(sqlite3.connect(state)) as db, db:
        db.execute("CREATE TABLE wanted_books (id INTEGER PRIMARY KEY, note TEXT, tried TEXT, status TEXT DEFAULT 'searching')")
        db.execute("""INSERT INTO wanted_books (note,tried) VALUES
                      ('downloaded but never reached the library; trying another copy', '["x"]'),
                      ('download error', '["y"]'), ('overwritten', '["a","b"]')""")
        db.execute("""INSERT INTO wanted_books (status,tried) VALUES ('done', '["a","b","c"]')""")
    with closing(wanted._con(state)) as db:
        assert [r[0] for r in db.execute("SELECT unmatched FROM wanted_books ORDER BY id")] == [1, 0, 1, 0]


def test_migrate_existing_counterpart_after_note_changed(tmp_path):
    state = tmp_path / "state.db"
    with closing(sqlite3.connect(state)) as db, db:
        db.execute("CREATE TABLE wanted_books (id INTEGER PRIMARY KEY, status, note, tried, unmatched DEFAULT 0)")
        db.execute("CREATE TABLE counterparts (wanted_id)")
        db.execute("INSERT INTO counterparts VALUES (1)")
        db.execute("""INSERT INTO wanted_books (status,note,tried) VALUES
                      ('searching','no acceptable copy yet','["x","y"]'),
                      ('searching','no acceptable copy yet','[]')""")
    with closing(wanted._con(state)) as db:
        assert [tuple(r) for r in db.execute("SELECT auto_misses, unmatched FROM wanted_books ORDER BY id")] == [
            (0, 1), (None, 0)]


@pytest.mark.parametrize("owner", [None, 7])
def test_repeat_request_revives_attention(tmp_path, monkeypatch, owner):
    state = tmp_path / "state.db"
    wid = wanted.add(state, "1984", "George Orwell", "ebook", account_id=owner)
    with closing(sqlite3.connect(state)) as db, db:
        db.execute("UPDATE wanted_books SET status='attention', next_search=NULL, unmatched=2, note='check it'")
    monkeypatch.setattr(wanted.time, "time", lambda: 12345)
    assert wanted.add(state, "1984", "George Orwell", "ebook", account_id=42) == wid
    row, = wanted.list_all(state)
    assert (row["status"], row["next_search"], row["unmatched"]) == ("searching", 12345, 2)
    assert row["account_id"] == (owner or 42) and not row["note"]


def test_auto_search_streak_resets_on_download(tmp_path, monkeypatch):
    state = tmp_path / "state.db"
    wid = wanted.add(state, "Saltmarch", "Fred Halloran", "audiobook", provider="p", book_id="b", note="auto: test")
    monkeypatch.setattr(wanted.requests_, "shelfmark_enabled", lambda cfg: True)
    monkeypatch.setattr(wanted, "_in_library", lambda *a: False)
    monkeypatch.setattr(wanted, "_route", lambda *a: ("builtin", None))
    results = iter([[], [], [R("Saltmarch", sid="pick")], [], [], []])
    monkeypatch.setattr(wanted.requests_, "book_releases", lambda *a: next(results))
    monkeypatch.setattr(wanted.requests_, "book_download", lambda *a: None)
    monkeypatch.setattr(wanted.requests_, "shelfmark_activity", lambda cfg: {"status": {"error": {"pick": {}}}})
    for status in ["searching", "searching", "downloading", "searching", "searching", "searching", "parked"]:
        with closing(sqlite3.connect(state)) as db, db:
            db.execute("UPDATE wanted_books SET next_search=0 WHERE id=?", (wid,))
        wanted.tick(None, state, None)
        assert wanted.list_all(state)[0]["status"] == status


def R(title, fmt="m4b", size=500_000_000, lang="en", sid=None, seeders=5):
    return {"title": title, "format": fmt, "size_bytes": size, "language": lang, "source_id": sid or title, "seeders": seeders}


def ok(r, want="Dune", fmt="audiobook", tried=()):
    return acceptable(r, want, fmt, set(tried))[0]


def test_rejects_series_packs_for_a_single_book():
    assert not ok(R("The Dune Saga - All Six Books, Fully Chaptered"))
    assert not ok(R("Dune (Books 1-6)"))
    assert not ok(R("Frank Herbert Collection", fmt="mp3"))
    assert not ok(R("Dune Chronicles 1-8", size=5_390_000_000))


@pytest.mark.parametrize("label", ["Box Set", "Omnibus", "Books 1-5", "5 Books"])
def test_rejects_bundle_releases(label):
    assert not ok(R("Saltmarch: " + label), want="Saltmarch")


@pytest.mark.parametrize("title,wrong,correct", [
    ("Tales of the Moon Warden, Vol. 4", "Vol. 1", "Volume Four"),
    ("Outlaws' Anecdotes: Volume 2", "Book 3", "Vol. 2"),
])
def test_release_must_not_conflict_with_explicit_volume(title, wrong, correct):
    def accepts(marker):
        listing = normalize.display_title(title) + " " + marker + " [m4b]"
        return acceptable({"title": listing}, title, "audiobook", set())[0]

    assert not accepts(wrong)
    assert accepts(correct)
    assert accepts("")


@pytest.mark.parametrize("title,listing", [
    ("Outlaws' Anecdotes Volume I", "Outlaws' Anecdotes Volume II"),
    ("Tales of the Moon Warden, Vol. 4", "Tales of the Moon Warden, Vol. I"),
])
def test_roman_volume_veto(title, listing):
    assert acceptable({"title": listing}, title, "audiobook", set()) == (False, "different volume")
    assert acceptable({"title": normalize.display_title(title)}, title, "audiobook", set())[0]


# Release matching is the 1.1.0 logic: a listing must carry the whole wanted title.
def test_series_only_listing_is_not_a_specific_book():
    want, author = "Starfall: The Ninth Beacon \u2013 The Covenant", "Mara Lynn Quill"
    search = "Starfall - The Ninth Beacon - The Ascent Part 1 (2013) (Mara Lynn Quill) [CBR]"
    promise = "Starfall - The Ninth Beacon - The Covenant Part 1 (2013) (Mara Lynn Quill) [CBR]"
    assert not acceptable({"title": search}, want, "comic", set(), author)[0]
    assert acceptable({"title": promise}, want, "comic", set(), author)[0]


@pytest.mark.parametrize("want,author,listing", [
    ("Nebulae", "Cal Sutton", "Nebulae Illustrated Edition - Cal Sutton"),
    ("Nebulae", "Cal Sutton", "Cal Sutton - Nebulae (epub)"),
    ("Misery", "Stefan Kingsley", "Misery [EPUB]"),
])
def test_edition_labelled_listing_still_matches(want, author, listing):
    assert acceptable({"title": listing}, want, "ebook", set(), author)[0]


@pytest.mark.parametrize("want,author,listing", [
    ("Glass Haus: A Thriller", "T. K. Doyle", "Other Book: A Thriller - T. K. Doyle"),
    ("Brave New World", "Aldous Huxley", "A Different Story - Aldous Huxley"),
])
def test_unrelated_listing_is_rejected(want, author, listing):
    assert not acceptable({"title": listing}, want, "ebook", set(), author)[0]


@pytest.mark.parametrize("listing", [
    "Inés Montaño - The Glass Orchard [epub]",
    "Ines Montano - The Glass Orchard [epub]",
])
def test_accented_author_in_listing_is_not_a_title_mismatch(listing):
    assert acceptable({"title": listing}, "The Glass Orchard", "ebook", set(), "Inés Montaño")[0]


def test_descriptor_alone_is_not_a_release_title():
    assert not acceptable({"title": "Other Book: A Thriller - T. K. Doyle"}, "Glass Haus: A Thriller",
                          "ebook", set(), "T. K. Doyle")[0]
    assert not acceptable({"title": "Landfall: Special Edition - Irwin Ashby"}, "The Moon Cellar: Special Edition",
                          "ebook", set(), "Irwin Ashby")[0]


def test_italian_edition_without_a_language_word_is_rejected():
    listing = "James s. A. Corey - The Expanse (5) - Nemesis Games. L'esodo [EPUB]"
    assert acceptable({"title": listing}, "Nemesis Games", "ebook", set(), "James S. A. Corey") == (False, "language")
    assert acceptable({"title": "James s. A. Corey - The Expanse (5) - Nemesis Games [EPUB]"}, "Nemesis Games",
                      "ebook", set(), "James S. A. Corey")[0]


@pytest.mark.parametrize("suffix", [
    "Il giardino d'oro", "Nemesis Games edizione italiana", "Nemesis Games - Edición española",
    "Nemesis Games Deutsche Ausgabe", "Nemesis Games Nederlandse uitgave", "Nemesis Games traduzione di A. Rossi",
    "Nemesis Games Übersetzung", "Nemesis Games (Italian Edition)", "L'abisso", "Storia dell'arte",
])
def test_foreign_edition_signals_are_rejected(suffix):
    assert not acceptable({"title": "A. Writer - " + suffix + " [EPUB]"}, suffix, "ebook", set())[0]
    assert not acceptable({"title": "A. Writer - Nemesis Games - " + suffix + " [EPUB]"}, "Nemesis Games",
                          "ebook", set())[0]


@pytest.mark.parametrize("want,listing", [
    ("Ender's Game", "Orson Scott Card - Ender's Game [EPUB]"),
    ("The Hitchhiker's Guide to the Galaxy", "Douglas Adams - The Hitchhiker's Guide to the Galaxy [EPUB]"),
    ("The Hunt", "Flann O'Brien - The Hunt [EPUB]"),
    ("The Hunt", "Louis L'Amour - The Hunt [EPUB]"),
    ("A Wrinkle in Time", "Madeleine L'Engle - A Wrinkle in Time [EPUB]"),
    ("D'Artagnan", "Alexandre Dumas - D'Artagnan [EPUB]"),
    ("The Hunt", "A. Writer - The Hunt: D'Artagnan Romances [EPUB]"),
    ("D'oh", "A. Writer - D'oh [EPUB]"),
    ("The Hunt", "A. Writer - The Hunt (English Edition) [EPUB]"),
])
def test_english_apostrophes_are_not_foreign(want, listing):
    assert acceptable({"title": listing}, want, "ebook", set())[0]


def test_accepts_the_single_book():
    assert ok(R("Dune - Frank Herbert (Unabridged) [m4b]"))
    assert ok(R("Frank Herbert - Dune", fmt="mp3"))


def test_unstated_format_allowed_but_ranked_after_stated():
    unknown = R("Dune by Frank Herbert", fmt=None, size=2_000_000, seeders=99)
    stated = R("Dune by Frank Herbert EPUB", fmt=None, size=2_000_000, seeders=1)
    assert ok(unknown, fmt="ebook") and ok(stated, fmt="ebook")
    assert not ok(R("Dune by Frank Herbert PDF", fmt=None, size=2_000_000), fmt="ebook")
    assert sorted([unknown, stated], key=lambda r: _rank(r, "ebook"))[0] is stated


def test_two_books_in_one_listing_match_on_first_title():
    assert ok(R("Stephen Fry - Mythos (2017) epub", fmt="epub", size=3_000_000), want="Mythos / Heroes", fmt="ebook")


def test_format_language_size_and_tried():
    assert not ok(R("Dune", fmt="pdf"), fmt="ebook")
    assert ok(R("Dune epub", fmt="epub", size=1_200_000), fmt="ebook")
    assert not ok(R("Dune", lang="de"))
    assert not ok(R("Dune", size=5_000_000))                      # 5 MB is not an audiobook
    assert not ok(R("Dune", sid="x"), tried={"x"})
    assert not ok(R("Summary & Study Guide: Dune", fmt="epub", size=900_000), fmt="ebook")


def test_wanted_series_title_may_be_a_pack():
    assert ok(R("The Expanse Series Box Set", fmt="epub", size=9_000_000), want="The Expanse Series Box Set", fmt="ebook")


def test_rank_prefers_seeders_then_format():
    a, b = R("Dune", fmt="mp3", seeders=50), R("Dune", fmt="m4b", seeders=50)
    assert sorted([a, b], key=lambda r: _rank(r, "audiobook"))[0]["format"] == "m4b"
    c = R("Dune", fmt="mp3", seeders=200)
    assert sorted([a, b, c], key=lambda r: _rank(r, "audiobook"))[0] is c


# ── short, common titles (2026-12-04: "1984" pulled in 107 textbooks, albums and comics) ─────
def E(title, size=2_000_000, seeders=5):
    return R(title, fmt=None, size=size, seeders=seeders)


def book(r, want, author, fmt="ebook"):
    return acceptable(r, want, fmt, set(), author)[0]


def test_short_title_needs_the_author_or_to_be_the_title():
    yes = ["Nineteen Eighty-Four (1984) by George Orwell EPUB", "George Orwell - 1984 (Original) 1949"]
    no = ["Booker H. Cold Plasma Waves 1984", "Berger M. Problems in Geometry 1984",
          "Tadeusz Rojek - Polski savoir-vivre (1984)", "Topless Pictures Of Hot And Sexy Girls {Pack-75} [Spy1984]",
          "Playboy USA - 30th Anniversary Issue - January 1984", "Van Halen - 1984 (1984) Mp3 [320] vtwin88cube"]
    for t in yes:
        assert book(E(t), "1984", "George Orwell"), t
    for t in no:
        assert not book(E(t), "1984", "George Orwell"), t


def test_bare_title_listing_is_accepted():
    assert book(E("Animal Farm [EPUB]"), "Animal Farm", "George Orwell")
    assert book(E("Misery"), "Misery", "Stephen King")
    assert not book(E("Brave New World Economy: Global Finance Threatens Our Future"), "Brave New World", "Aldous Huxley")
    assert not book(E("Amanda Cook - Brave New World (2015)"), "Brave New World", "Aldous Huxley")
    assert not book(E("Irwin J. Astrophysics. Decoding the Cosmos 2ed 2021"), "Cosmos", "Carl Sagan")


def test_a_book_about_the_book_is_not_the_book():
    assert not book(E("Ministry of Truth: A Biography of George Orwell's 1984 by Dorian Lynskey"), "1984", "George Orwell")


def test_translations_and_other_media_are_rejected():
    assert not book(E("George.Orwell.Fido.Nesti.1984.2021.German.Graphic.Novel"), "1984", "George Orwell")
    assert not book(E("George Orwell - 1984 [Traduction de 2018].Epub"), "1984", "George Orwell")
    assert not book(E("Iron Maiden - Brave New World (Sheet Music and Guitar Tab)"), "Brave New World", "Aldous Huxley")
    assert not book(E("Animal Farm by George Orwell Narrated by Adam Buxton"), "Animal Farm", "George Orwell")


def test_no_seeders_is_rejected():
    assert not book(E("Animal Farm by George Orwell EPUB", seeders=0), "Animal Farm", "George Orwell")
    direct = {"title": "Animal Farm by George Orwell", "format": "epub", "size_bytes": 2_000_000,
              "source_id": "aa", "seeders": None, "protocol": "http"}
    assert book(direct, "Animal Farm", "George Orwell")


def test_first_author_of_several_and_comic_series_prefix():
    assert book(E("The Silmarillion - J.R.R. Tolkien epub"), "The Silmarillion",
                "J. R. R. Tolkien; Christopher Tolkien; Ted Nasmith")
    comic = R("Avatar - The Last Airbender - The Bounty Hunter and the Tea Brewer [CBZ] EN", fmt="cbz", size=80_000_000)
    assert book(comic, "The Bounty Hunter and the Tea Brewer", "Faith Erin Hicks", fmt="comic")
