"""A model that runs out of tokens inside a long free-text field must not lose a finished decision."""

from bidpilot.jsonparse import parse_json_object, salvage_truncated_object

CUT_IN_WHY = (
    '{"action": "open", "link": 3, "why": "This is the homepage. The user needs the '
    "'Development and IT' category page (/"
)


def test_the_real_truncated_answer_from_the_log_is_recovered():
    assert parse_json_object(CUT_IN_WHY) is None  # strict parsing still refuses it
    assert salvage_truncated_object(CUT_IN_WHY) == {"action": "open", "link": 3}


def test_fenced_or_chatty_prefix_is_fine():
    raw = 'Sure!\n```json\n{"action": "collect", "links": [0, 2], "why": "list page, the'
    assert salvage_truncated_object(raw) == {"action": "collect", "links": [0, 2]}


def test_a_half_written_value_is_never_accepted():
    # "link": 1 might be the start of 12 — no comma follows, so it is not a finished pair
    assert salvage_truncated_object('{"action": "open", "link": 1') == {"action": "open"}
    assert salvage_truncated_object('{"action": "ope') is None


def test_commas_inside_strings_and_arrays_do_not_split_pairs():
    raw = '{"why": "a, b, c", "links": [1, 2, 3], "action": "collect", "note": "cut off'
    assert salvage_truncated_object(raw) == {
        "why": "a, b, c",
        "links": [1, 2, 3],
        "action": "collect",
    }


def test_escaped_quotes_are_respected():
    raw = r'{"action": "open", "why": "say \"hi, there\"", "link": 4, "extra": "tru'
    assert salvage_truncated_object(raw) == {"action": "open", "why": 'say "hi, there"', "link": 4}


def test_nothing_to_recover_returns_none():
    assert salvage_truncated_object("") is None
    assert salvage_truncated_object("no json here") is None
    assert salvage_truncated_object("{") is None
