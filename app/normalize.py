"""Title/author normalisation for matching the same book across apps.

Ported (logic-wise) from an audiobook/ebook pairing script tuned against a real
~1,000-item library: author surname must agree AND the
normalised title similarity must be >= 0.90. A looser matcher once paired
"Star Wars: Heir to the Empire" with "Star Wars: Thrawn" -- different books.
"""
import difflib
import re
import unicodedata
from typing import NamedTuple

THRESHOLD = 0.90

_CARDINALS = """one two three four five six seven eight nine ten eleven twelve thirteen fourteen
                fifteen sixteen seventeen eighteen nineteen twenty"""
_ORDINALS = """first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth
               thirteenth fourteenth fifteenth sixteenth seventeenth eighteenth nineteenth twentieth"""
_NUMBERS = {word: i for words in (_CARDINALS, _ORDINALS) for i, word in enumerate(words.split(), 1)}
ORD = r"(?:\d+|" + "|".join(_NUMBERS) + ")"
_ROMANS = "i ii iii iv v vi vii viii ix x xi xii xiii xiv xv xvi xvii xviii xix xx".split()
_MARKED = rf"(?:{ORD}|\b(?:{'|'.join(_ROMANS)}))"
_VOLUME = re.compile(rf"(?:\b(?:book|vol(?:ume)?\.?|part)\s*({_MARKED})|#\s*({ORD}))\b", re.I)
_TRAILING_NUMBER = re.compile(r"(\d+|\b" + ORD + r")\s*[\])]*\s*(?:$|(?=:))", re.I)
_UNABRIDGED = re.compile(r"\(unabridged\)|\[unabridged\]|\bunabridged\b", re.I)


class VolumeNumber(NamedTuple):
    value: int
    explicit: bool


def volume_number(title):
    """A bare number at the end of the title or before a subtitle is a fallback."""
    title = _UNABRIDGED.sub("", title or "")
    marker = _VOLUME.search(title)
    match = marker or _TRAILING_NUMBER.search(title)
    if match:
        value = match[match.lastindex].lower()
        if value in _ROMANS:
            return VolumeNumber(_ROMANS.index(value) + 1, True)
        return VolumeNumber(int(value) if value.isdecimal() else _NUMBERS[value], marker is not None)


def volumes_agree(a, b):
    """Compare only like title numbers. Catalogues can order a series differently."""
    return a is None or b is None or a.explicit != b.explicit or a.value == b.value


# "Book 2: Title" and "Book 2 - Title" introduce the title rather than ending it.
SERIES_TAIL = re.compile(r"[:,]?\s*\(?(?:book|volume|vol\.?|part)\s+" + ORD + r"\b(?!\s*:|\s+[-–—]\s+).*$", re.I)
SERIES_HEAD = re.compile(r"^[^:]{0,40}?\s+\d+\s*[-–—]\s*")
# Only a subtitle that NAMES a series is dropped. Cutting every subtitle would make
# "Star Wars: Heir to the Empire" equal "Star Wars: Thrawn".
SERIES_SUBTITLE = re.compile(
    r"\s*:\s*(?:the\s+)?[\w'’ -]{1,40}?\s(?:saga|series|trilogy|chronicles|cycle|sequence|quartet|quintet|sextet)\s*$",
    re.I)
_PREFIX_SEPARATOR = re.compile(r":\s*|\s+[-–—]\s+")
_DESCRIPTOR = re.compile(
    r"\b(?:edition|series|novels?|saga|trilogy|chronicles|cycle|sequence|quartet|quintet|sextet)\s*$", re.I)
# Without a label, "The Gunslinger, Book 1" has the same shape as "The Expanse,
# Book 3". Keep ambiguous subtitles unless the series name is known.
_NAMED_SERIES = {"the expanse", "the wheel of time"}
GRAPHIC_NOVEL = re.compile(r"\bgraphic\s+novels?\b", re.I)


def _base(t):
    t = _UNABRIDGED.sub("", t or "")
    t = re.sub(r"^[A-Z]{1,3}\d+(?:\.\d+)?\s+", "", t)    # reading-order codes: "EG2.0 Speaker for the Dead"
    t = t.replace("&", " and ")
    t = SERIES_HEAD.sub("", t)                            # "Hunger Games 2 - Catching Fire"
    while group := re.search(r"\s*\([^)]*\)\s*$", t):    # trailing "(Silo)", "(A Culture Novel Book 2)"...
        if GRAPHIC_NOVEL.search(group[0]):
            break
        t = t[:group.start()]
    head, colon, tail = t.rpartition(":")
    if colon and (marker := _VOLUME.search(tail)) and not tail[marker.end():].strip():
        # A marker can number a subtitle ("Mockingjay - Part 1") or a named
        # series ("A Culture Novel Book 2", "The Expanse, Book 3", "The Expanse #3").
        subtitle = tail[:marker.start()].strip(" ,-–—")
        if subtitle.casefold() in _NAMED_SERIES or (_DESCRIPTOR.search(subtitle) and not GRAPHIC_NOVEL.search(subtitle)):
            t = head
        elif marker[1] and marker[1].lower() not in _ROMANS:
            # "#N" and Roman numerals stay: "Ruins of the Empire #1" and "#3" are different books.
            t = head + ":" + subtitle
    t = SERIES_TAIL.sub("", t)                            # "...: Book Five of The Wheel of Time"
    t = SERIES_SUBTITLE.sub("", t)                        # "Wool: The Silo Saga" (addition vs stage-pairs)
    t = re.sub(r"\b(a novel|the illustrated edition|tv tie-in|\d+th anniversary edition)\b", "", t, flags=re.I)
    return t


def variants(t):
    """Try each successive title after a series prefix, with and without its article."""
    title = _base(t).strip()
    out = []

    def add(s):
        for x in (s, re.sub(r"^(the|a|an)\s+", "", s, flags=re.I)):
            k = normalize_word(x)
            if k and k not in out:
                out.append(k)

    while title:
        add(title)
        head, colon, tail = title.partition(":")
        if colon and ":" not in tail and _DESCRIPTOR.search(tail):
            if GRAPHIC_NOVEL.search(tail):
                break  # The adaptation needs the full title, including its subtitle.
            # An edition label by itself must never match another book's label.
            title = head.strip()
            continue
        sep = _PREFIX_SEPARATOR.search(title)
        if not sep:
            break
        title = title[sep.end():]
    return out


def key(t):
    v = variants(t)
    return v[0] if v else ""


_FOLD = str.maketrans({"ø": "o", "æ": "ae", "ł": "l", "đ": "d", "ı": "i", "þ": "th", "ð": "d", "œ": "oe"})
_SUFFIXES = {"dr", "jr", "sr", "md", "phd"}
_ROLES = {"editor", "editors", "translator", "translated", "essay", "foreword", "introduction", "narrator", "author",
          "illustrator", "illustrated", "contributor", "read by", "adapted by"}
_IGNORE = _SUFFIXES | _ROLES | set("and von van der de la le unknown various".split())
_ROLE_LABEL = "|".join(sorted(_ROLES))
_ROLE = re.compile(rf"(?:\s*[-–—]\s*(?:{_ROLE_LABEL})|\s*\(\s*(?:{_ROLE_LABEL})\s*\))(?=\s|$)", re.I)


def _credits(credit):
    """Yield each named contributor and whether the credit identifies a supporting role."""
    for part in (credit or "").split(";"):
        # A role can separate a supporting credit from the author without a semicolon.
        # "Ken Liu - Translator Baoshu" leaves Baoshu as the named author.
        names = _ROLE.split(part.strip())
        supporting = len(names) > 1 and not names[-1]
        name = names[-2 if supporting else -1].strip()
        if name and name.casefold() not in _ROLES:
            yield name, supporting


def primary_author(credit):
    return next((name for name, role in _credits(credit) if not role), "")


def fold(text):
    """Use the same spelling for accented and ASCII credits, including ø, æ and ß."""
    decomposed = unicodedata.normalize("NFKD", (text or "").casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c)).translate(_FOLD)


class Credits(NamedTuple):
    tokens: frozenset
    surnames: frozenset

    def agrees(self, other):
        return not (self.surnames.isdisjoint(other.tokens) and other.surnames.isdisjoint(self.tokens))


def author_keys(credit):
    """Either side may be badly ordered, but a shared given name alone is insufficient."""
    credits = [fold(name) for name, _ in _credits(credit)]
    tokens = {t for a in credits for t in re.findall(r"[a-z]+", a) if len(t) >= 3 and t not in _IGNORE}
    names = {_surname(a, _IGNORE) for a in credits} - {""}
    return Credits(frozenset(tokens | names), frozenset(names))


def _surname(raw, ignore):
    first = re.split(r"[,|;]", raw, maxsplit=1)[0]
    tok = [t for t in re.findall(r"[a-z]+", first) if t not in ignore]
    return tok[-1] if tok else ""


def surname(a):
    """Surname of the first author. Handles "Hugh Howey", "Howey, Hugh" and "Howey| Hugh"."""
    first = next((name for name, _ in _credits(a)), "")
    return _surname(fold(first), _SUFFIXES)


def similarity(va, vb):
    """Best ratio across every normalisation variant of both titles."""
    if not va or not vb:
        return 0.0
    return max(difflib.SequenceMatcher(None, x, y).ratio() for x in va for y in vb)


def same_book(title_a, author_a, title_b, author_b):
    sa, sb = surname(author_a), surname(author_b)
    if sa and sb and sa != sb:
        return 0.0
    if not volumes_agree(volume_number(title_a), volume_number(title_b)):
        return 0.0
    return similarity(variants(title_a), variants(title_b))


_SERIESY = re.compile(r"\b(book|series|saga|novel|vol\.?|volume|part|trilogy|chronicles|cycle|quintet|sextet|universe|#\s*\d)\b|#\d", re.I)


def lookup_titles(title):
    """Title variants to try against outside databases (Wikidata etc.), most specific first:
    "The Handmaid's Tale: Special Edition" -> [..., "The Handmaid's Tale"]."""
    out = []
    for t in (title, re.sub(r"\s*\([^)]*\)\s*$", "", title or ""), (title or "").split(":")[0],
              re.sub(r"\s*[-–—]\s.*$", "", title or ""),
              (title or "").split(":", 1)[1] if ":" in (title or "") else ""):   # "Avatar…: The Reckoning of Roku"
        t = t.strip()
        if t and t not in out:
            out.append(t)
    return out


def display_title(t, series=""):
    """A clean title for display: "Expanse 03 - Abaddon's Gate" -> "Abaddon's Gate",
    "Forward the Foundation (The Foundation Series: Prequels, Book 2)" -> "Forward the Foundation"."""
    s = re.sub(r"\s*[\(\[]\s*unabridged\s*[\)\]]", "", t or "", flags=re.I).strip()
    while True:                                           # trailing series-ish parentheticals
        start, raw = _trailing_group(s)
        inner, sw = normalize_word(raw), normalize_word(series)
        if GRAPHIC_NOVEL.search(raw):
            break
        if start is None or not (_SERIESY.search(raw) or (sw and inner and (sw in inner or inner in sw))
                                 or _is_series_list(raw, series)):
            break
        s = s[:start].rstrip()
    m = re.match(r"^([^:]{1,40}?)\s+\d{1,3}(?:\.\d)?\s*[-–—]\s+(.+)$", s)    # "Expanse 03 - Title"
    if m and (not series or normalize_word(m.group(1)) in normalize_word(series) or normalize_word(series) in normalize_word(m.group(1))):
        s = m.group(2)
    s = SERIES_TAIL.sub("", s).strip()                    # ": Book Five of The Wheel of Time", ", Book 6"
    if series:                                            # trailing ": The Expanse"
        s = re.sub(r"\s*:\s*(the\s+)?" + re.escape(re.sub(r"^the\s+", "", series, flags=re.I)) + r"\s*$", "", s, flags=re.I)
    s = SERIES_SUBTITLE.sub("", s).strip(" :,-")
    return s or (t or "").strip()


def _trailing_group(s):
    """(start index, inner text) of a balanced "(...)" at the end of s, else (None, "").
    Handles nesting: "X (A (B))" -> inner "A (B)"."""
    t = s.rstrip()
    if not t.endswith(")"):
        return None, ""
    depth = 0
    for i in range(len(t) - 1, -1, -1):
        depth += {")": 1, "(": -1}.get(t[i], 0)
        if depth == 0:
            return i, t[i + 1:-1]
    return None, ""


def _is_series_list(raw, series):
    """A nested group whose own trailing part names the series, e.g. calibre's
    "(The Hedge Knight (A Game of Thrones))" on the sequel."""
    start, inner = _trailing_group(raw)
    sw, iw = normalize_word(series), normalize_word(inner)
    return start is not None and bool(sw and iw and (iw in sw or sw in iw))


def normalize_word(s):
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def series_key(s):
    """One key per series however an app spells it: "The Silo Saga" == "Silo",
    "The Expanse Series" == "Expanse". Different words (Robots vs Robot) still need series_aliases."""
    s = re.sub(r"^\s*the\s+", "", (s or "").strip(), flags=re.I)
    s = re.sub(r"\s+(saga|series|trilogy|cycle|chronicles|sequence|books|novels)\s*$", "", s, flags=re.I)
    return normalize_word(s)


def sort_title(t):
    t = (t or "").strip()
    return re.sub(r"^(the|a|an)\s+", "", t, flags=re.I).lower()
