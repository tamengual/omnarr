import pytest

from app import normalize


# Keys from HEAD (82740a5), except for the documented 18-series changes.
@pytest.mark.parametrize("title,expected", [
    ("The Ember Trials: Cinderwing - Part 1", "theembertrialscinderwing"),
    ("The Ember Trials: Cinderwing - Part 2", "theembertrialscinderwing"),
    ("Larkin's Gate: The Expanse, Book 3", "larkinsgate"),  # 18e strips the named series
    ("Series: Title, Book 2", "seriestitle"),
    ("Wren Hollis and the Iron-Hearted Heir (Wren Hollis, Book 6)", "wrenhollisandtheironheartedheir"),
    ("Starfall: The Ninth Beacon: The Shadow of Veyra (Veyra Novels, 2)", "starfalltheninthbeacontheshadowofveyra"),
    ("The Sower of Seeds: A Harrow Novel Book 2", "thesowerofseeds"),  # 18e strips the series descriptor
    ("The Tides of Morning: Book Five of The Wheel of Time", "thetidesofmorning"),
    ("Skyreach: Heir to the Crown", "skyreachheirtothecrown"),
    ("Skyreach: Kestrel", "skyreachkestrel"),
    ("Wool: The Silo Saga", "wool"),
    ("The Weaver's Tale (The Graphic Novel)", "theweaverstalethegraphicnovel"),  # 18f preserves adaptations
    ("The Weaver's Tale: The Graphic Novel", "theweaverstalethegraphicnovel"),
    ("Tales of the Moon Warden, Vol. 4", "talesofthemoonwarden"),
    ("Outlaws' Anecdotes: Volume 2", "outlawsanecdotes"),
    ("Gideon the Ninth (The Locked Tomb Series Book 1)", "gideontheninth"),
    ("Catch-22 (Catch-22, #1)", "catch22"),
    ("I Am Number Four", "iamnumberfour"),
    ("Cellar Walker Wes, Book 1", "cellarwalkerwes"),
    ("Sword Art Online 1: Aincrad", "swordartonline1aincrad"),
    ("QT2.0 Keeper of the Tide", "keeperofthetide"),
    ("Ashfall 03 - Larkin's Gate", "larkinsgate"),
    ("Landfall and Empire", "landfallandempire"),
    ("Saltmarch Rising", "saltmarchrising"),
    ("Glass Haus: A Thriller", "glasshausathriller"),
    ("Where the Herons Rest: Marlo's Book Club", "wheretheheronsrestmarlosbookclub"),
    ("The Reach [Unabridged]", "thereach"),
    ("Book 2: The Shadow of Veyra", "book2theshadowofveyra"),  # 18e keeps a title after a numbered prefix
    ("The Dark Tower: The Gunslinger, Vol. 1", "thedarktowerthegunslinger"),
    ("Nightowl: Year Zero #1", "nightowlyearzero1"),  # unchanged from HEAD: issue numbers are not stripped
])
def test_representative_title_keys(title, expected):
    assert normalize.key(title) == expected


@pytest.mark.parametrize("one,two", [
    ("Outlaws' Anecdotes Volume I", "Outlaws' Anecdotes: Volume 2"),
    ("Outlaws' Anecdotes: Volume I", "Outlaws' Anecdotes Volume 2"),
    ("Outlaws' Anecdotes Volume I", "Outlaws' Anecdotes Volume II"),
    ("The Saga of Brindle: Fallen Spires #1", "The Saga of Brindle: Fallen Spires #3"),
    ("Nightowl: Year Zero #1", "Nightowl: Year Zero #3"),
])
def test_numbered_volumes_are_distinct_works(one, two):
    assert normalize.key(one) != normalize.key(two)
    assert normalize.display_title(one) != normalize.display_title(two)


def test_roman_and_hash_numbers_keep_their_head_keys():
    assert normalize.key("Outlaws' Anecdotes Volume I") == "outlawsanecdotesvolumei"
    assert normalize.key("The Saga of Brindle: Fallen Spires #1") == "thesagaofbrindlefallenspires1"
    assert normalize.display_title("The Saga of Brindle: Fallen Spires #3") == "The Saga of Brindle: Fallen Spires #3"
    assert normalize.display_title("Outlaws' Anecdotes Volume I") == "Outlaws' Anecdotes Volume I"


@pytest.mark.parametrize("number,roman", list(enumerate(
    "I II III IV V VI VII VIII IX X XI XII XIII XIV XV XVI XVII XVIII XIX XX".split(), 1)))
def test_explicit_roman_volumes(number, roman):
    for marker in ("Volume", "Vol.", "Book", "Part"):
        assert normalize.volume_number(f"Stories {marker} {roman}") == normalize.VolumeNumber(number, True)
    assert normalize.volume_number(f"Stories {roman}") is None


def test_nested_prefixes_and_descriptors():
    wrapped = "A very long series name spanning several words: Another - Subseries — The Title"
    keys = normalize.variants(wrapped)
    assert {"anothersubseriesthetitle", "subseriesthetitle", "thetitle", "title"} <= set(keys)
    for label in ("Special Edition", "The Veyra Novels", "The Veyra Novels, Book 2", "A Landfall Novel"):
        assert "thetitle" in normalize.variants("The Title: " + label)


@pytest.mark.parametrize("subtitle", ["The Expanse, Book 3", "The Expanse #3"])
def test_numbered_series_descriptor(subtitle):
    assert "larkinsgate" in normalize.variants("Larkin's Gate: " + subtitle)


@pytest.mark.parametrize("one,two", [
    ("Landfall", "Landfall and Empire"), ("Second Landfall", "Landfall"), ("Saltmarch", "Saltmarch Rising"),
    ("Skyreach: Heir to the Crown", "Skyreach: Kestrel"), ("Saltmarch: Special Edition", "Landfall: Special Edition"),
])
def test_no_shared_prefix_or_descriptor_match(one, two):
    assert normalize.same_book(one, "Writer", two, "Writer") < normalize.THRESHOLD


@pytest.mark.parametrize("role", ["translator", "essay", "foreword", "introduction", "editor", "narrator",
                                  "illustrator", "illustrated", "contributor", "read by", "adapted by"])
def test_clean_each_credit(role):
    assert normalize.surname("Ann Smith - " + role) == "smith"
    assert normalize.surname("Ann Smith (" + role.title() + ")") == "smith"
    assert normalize.author_keys(f"Ann Smith - {role}; Bo Smith").surnames == {"smith"}
    assert normalize.author_keys(f"A. Ng ({role}); {role}; Bo Smith").surnames == {"ng", "smith"}
    assert not normalize.author_keys(role).tokens
    assert normalize.surname(f"{role}; Bo Smith") == "smith"


def test_translator_between_names():
    credit = "Ann Smith - Translator Korvan"
    assert normalize.primary_author(credit) == "Korvan"
    assert normalize.author_keys(credit).surnames == {"korvan"}


def test_numbered_subtitle_can_start_with_an_article():
    assert normalize.key("The Dark Tower: The Gunslinger, Book 1") == "thedarktowerthegunslinger"


def test_numbered_graphic_novel_preserves_adaptation():
    assert normalize.key("The Weaver's Tale: The Graphic Novel, Book 2") == "theweaverstalethegraphicnovel"


@pytest.mark.parametrize("suffix", [": The Graphic Novel", " (The Graphic Novel)"])
def test_graphic_novel_is_a_distinct_edition(suffix):
    prose = "The Weaver's Tale"
    graphic = prose + suffix
    assert normalize.display_title(graphic) == graphic
    assert normalize.same_book(prose, "Marian Ashwood", graphic, "Marian Ashwood") < normalize.THRESHOLD
    assert normalize.same_book("Other: The Graphic Novel", "Writer", graphic, "Writer") < normalize.THRESHOLD


def test_display_title_nested_series_parentheticals():
    s = "Tales of Dunk and Egg (A Game of Thrones)"
    assert normalize.display_title("The Hedge Knight (A Game of Thrones)", s) == "The Hedge Knight"
    assert normalize.display_title("The Sworn Sword (A Game of Thrones) (The Hedge Knight (A Game of Thrones))", s) == "The Sworn Sword"


def test_display_title_keeps_non_series_parentheticals():
    assert normalize.display_title("Leviathan Wakes (The Expanse)", "") == "Leviathan Wakes (The Expanse)"
    assert normalize.display_title("Forward the Foundation (The Foundation Series: Prequels, Book 2)") == "Forward the Foundation"
