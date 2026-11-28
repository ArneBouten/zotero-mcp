"""Splitting a person's name that arrives as one string into given and family name.

Registries and pages give names in several orders: "Juan P Remy", "Remy, Juan P" (OpenAlex shows that
form as its display name for many repository records), "Rehman S" (Vancouver style, family name first)
and "刘 磊" (CJK, family name first). Taking the last word as the surname turns "Remy, Juan P" into
the surname "P" with "Remy, Juan" as the given name, so every place that builds a creator from one
string goes through :func:`split_person_name`.
"""

from __future__ import annotations

import re

#: Generational suffixes. Zotero keeps them with the given name: {"lastName": "Costa", "firstName": "Paul T., Jr."}.
_SUFFIX_RE = re.compile(r"^(jr|sr|ii|iii|iv|v)\.?$", re.I)
#: One to three capital initials, with or without dots: "S", "E.", "JA", "J.-P.".
_INITIALS_RE = re.compile(r"^(?:[A-Z][a-z]?\.?-?){1,3}$")
_STRICT_INITIALS_RE = re.compile(r"^(?:[A-Z]\.?-?){1,3}$")
_CJK_RE = re.compile(r"^[぀-ヿ㐀-䶿一-鿿가-힯豈-﫿]+$")


def _tidy(raw: str) -> str:
    name = " ".join((raw or "").split())
    name = re.sub(r"\s*,\s*", ", ", name)          # "Robinson,Gregory" -> "Robinson, Gregory"
    name = re.sub(r"\s+\.", ".", name)               # "S ." -> "S."
    return name.strip(" ,;")


def _undot(word: str) -> str:
    """A stray full stop after a whole word ("Mohammadzadeh.", "Wayne.") goes; initials keep theirs."""
    return word[:-1] if word.endswith(".") and len(word) > 3 and not _SUFFIX_RE.match(word) else word


def _split(raw: str) -> tuple[str, str]:
    """``(given, family)`` for one person's name given as a single string.

    A one-word name (or an organisation) comes back as ``("", name)``; callers decide whether that
    is a single-field creator.

        >>> split_person_name("Juan P Remy")
        ('Juan P', 'Remy')
        >>> split_person_name("Remy, Juan P")
        ('Juan P', 'Remy')
        >>> split_person_name("Newman, James C., Jr.")
        ('James C., Jr.', 'Newman')
        >>> split_person_name("Fred R. Norton, Jr.")
        ('Fred R., Jr.', 'Norton')
        >>> split_person_name("Rehman S")
        ('S', 'Rehman')
        >>> split_person_name("Janse van Vuuren J")
        ('J', 'Janse van Vuuren')
        >>> split_person_name("刘 磊")
        ('磊', '刘')
    """
    name = _tidy(raw)
    if not name:
        return ("", "")
    suffix = ""
    parts = [p.strip() for p in name.split(",")]
    if len(parts) >= 2 and _SUFFIX_RE.match(parts[-1]):
        suffix = parts.pop()
    if len(parts) >= 2:
        # "Family, Given" (a second comma only ever holds more of the given name).
        family, given = parts[0], ", ".join(p for p in parts[1:] if p)
        if not given:
            return (suffix, family)
        return (f"{given}, {suffix}" if suffix else given, family)
    words = parts[0].split(" ")
    if len(words) == 1:
        return (suffix, words[0])
    if all(_CJK_RE.match(w) for w in words):
        return (" ".join(words[1:]), words[0])            # CJK order: family name first
    if _STRICT_INITIALS_RE.match(words[-1]) and not _INITIALS_RE.match(words[0]):
        # Vancouver: "Rehman S", "Kanfer E.", "Janse van Vuuren J".
        family, given = " ".join(words[:-1]), words[-1]
    else:
        family, given = words[-1], " ".join(words[:-1])
    if suffix:
        given = f"{given}, {suffix}"
    return (given, family)


def split_person_name(raw: str) -> tuple[str, str]:
    """``(given, family)`` for one person's name given as a single string (see :func:`_split`)."""
    return _clean(*_split(raw))


def _clean(given: str, family: str) -> tuple[str, str]:
    return (" ".join(_undot(w) for w in given.split(" ")) if given else given,
            " ".join(_undot(w) for w in family.split(" ")) if family else family)


def looks_misparsed(first: str, last: str) -> bool:
    """True for a stored two-field creator that a last-word split got wrong.

    Signs: a comma in the surname ("Fred R." / "Norton, Jr."), a comma in the given name that isn't
    before a suffix ("Remy, Juan" / "P", "Sahin," / "Nail"), or initials as the surname after whole
    words ("Rehman" / "S", "Mohammadzadeh." / "M"). A CJK name stored the wrong way round can't be told
    from a right one and is left alone.
    """
    first, last = (first or "").strip(), (last or "").strip()
    if not first or not last:
        return False
    if "," in last:                                   # "Fred R." / "Norton, Jr."
        return True
    if "," in first:
        head, _, tail = first.rpartition(",")
        if not tail.strip() or not _SUFFIX_RE.match(tail.strip()) or "," in head:
            return True
    words = first.rstrip(".").split(" ")
    if _STRICT_INITIALS_RE.match(last) and not any(_INITIALS_RE.match(w) for w in words) \
            and all(w[:1].isupper() and not w.isupper() for w in words if w) and len(words) <= 3:
        # A lone initial as the surname after whole words: "Rehman" / "S", "Mohammadzadeh." / "M".
        return True
    return False


def repair_misparsed(first: str, last: str) -> tuple[str, str] | None:
    """The ``(given, family)`` a :func:`looks_misparsed` creator should have had.

    The stored pair came from ``given = all but the last word, family = last word``, so joining them
    back with a space gives the original string, which is then split properly.
    Returns None when the string itself is ambiguous: several commas (an organisation, or several
    people packed into one creator) or "Kolar Ross R." (Kolar, Ross R. or Ross R. Kolar?).
    """
    original = _tidy(f"{(first or '').strip()} {(last or '').strip()}")
    commas = original.count(",") - (1 if _SUFFIX_RE.match(original.rpartition(",")[2].strip()) else 0)
    if commas >= 2:
        return None
    words = original.split(" ")
    if commas == 0 and len(words) >= 3 and re.fullmatch(r"[A-Z]\.", words[-1]):
        return None
    return split_person_name(original)
