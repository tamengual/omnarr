from app.wanted import _rank, acceptable


def R(title, fmt="m4b", size=500_000_000, lang="en", sid=None, seeders=5):
    return {"title": title, "format": fmt, "size_bytes": size, "language": lang, "source_id": sid or title, "seeders": seeders}


def ok(r, want="Dune", fmt="audiobook", tried=()):
    return acceptable(r, want, fmt, set(tried))[0]


def test_rejects_series_packs_for_a_single_book():
    assert not ok(R("The Dune Saga - All Six Books, Fully Chaptered"))
    assert not ok(R("Dune (Books 1-6)"))
    assert not ok(R("Frank Herbert Collection", fmt="mp3"))
    assert not ok(R("Dune Chronicles 1-8", size=5_390_000_000))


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
