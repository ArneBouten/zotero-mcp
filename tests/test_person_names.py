"""Names given as one string: every order the registries use, and repairing names a last-word split broke."""

import pytest

from zotero_mcp.person_names import looks_misparsed, repair_misparsed, split_person_name
from zotero_mcp.tools.write import _creator_from_display_name


@pytest.mark.parametrize("raw, expected", [
    ("Juan P Remy", ("Juan P", "Remy")),
    ("Remy, Juan P", ("Juan P", "Remy")),          # OpenAlex display name of a Liberty dissertation
    ("Robinson,Gregory L", ("Gregory L", "Robinson")),
    ("Newman, James C., Jr.", ("James C., Jr.", "Newman")),
    ("Fred R. Norton, Jr.", ("Fred R., Jr.", "Norton")),
    ("Rehman S", ("S", "Rehman")),
    ("Kanfer E.", ("E.", "Kanfer")),
    ("Janse van Vuuren J", ("J", "Janse van Vuuren")),
    ("刘 磊", ("磊", "刘")),
    ("Ludwig van Beethoven", ("Ludwig van", "Beethoven")),
    ("J. K. Rowling", ("J. K.", "Rowling")),
    ("Plato", ("", "Plato")),
    ("Mohammadzadeh. M", ("M", "Mohammadzadeh")),
    ("", ("", "")),
])
def test_split_person_name(raw, expected):
    assert split_person_name(raw) == expected


def test_creator_from_display_name_comma_order():
    assert _creator_from_display_name("Remy, Juan P") == {
        "creatorType": "author", "firstName": "Juan P", "lastName": "Remy"}
    assert _creator_from_display_name("Plato") == {"creatorType": "author", "name": "Plato"}


@pytest.mark.parametrize("first, last, repaired", [
    ("Remy, Juan", "P", ("Juan P", "Remy")),
    ("Prior,", "Margaret", ("Margaret", "Prior")),
    ("Newman, James C.,", "Jr.", ("James C., Jr.", "Newman")),
    ("Fred R.", "Norton, Jr.", ("Fred R., Jr.", "Norton")),
    ("Rehman", "S", ("S", "Rehman")),
    ("Ananthan, S", ".", ("S.", "Ananthan")),
])
def test_repair_misparsed(first, last, repaired):
    assert looks_misparsed(first, last)
    assert repair_misparsed(first, last) == repaired


@pytest.mark.parametrize("first, last", [
    ("Juan P", "Remy"), ("Paul T., Jr.", "Costa"), ("CHIN-HSIUNG", "LI"), ("J. K.", "Rowling"), ("", "Plato"),
])
def test_correct_names_are_not_flagged(first, last):
    assert not looks_misparsed(first, last)


@pytest.mark.parametrize("first, last", [
    ("Kolar Ross", "R."),                                       # Kolar, Ross R. or Ross R. Kolar?
    ("Rosman, Sudirman Zaid, Yusuf, Wahyuniati", "Hamid"),      # several people in one creator
])
def test_ambiguous_names_are_not_guessed(first, last):
    assert looks_misparsed(first, last)
    assert repair_misparsed(first, last) is None


def test_audit_proposes_the_repair():
    from zotero_mcp import metadata_audit as ma
    audit = ma.ItemAudit("JC5PKUHC", "Remy 2025", "thesis", title="t")
    ma._misparsed_names(audit, {"creators": [{"creatorType": "author", "firstName": "Remy, Juan", "lastName": "P"}]})
    (change,) = audit.changes
    assert change.field == "creators" and change.kind == "propose"
    assert change.new == "Remy, Juan P"
    data = {"creators": [{"creatorType": "author", "firstName": "Remy, Juan", "lastName": "P"}]}
    ma._set_field(data, change)
    assert data["creators"] == [{"creatorType": "author", "lastName": "Remy", "firstName": "Juan P"}]


def test_audit_flags_what_it_cannot_repair():
    from zotero_mcp import metadata_audit as ma
    audit = ma.ItemAudit("858ZGA8Y", "x", "journalArticle", title="t")
    ma._misparsed_names(audit, {"creators": [{"creatorType": "author", "firstName": "Kolar Ross", "lastName": "R."}]})
    assert not audit.changes and "Kolar Ross R." in audit.flags[0]
