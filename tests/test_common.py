import pytest

from horizon.common import first_json, switched_on


@pytest.mark.parametrize("value,default,expected", [
    (None, True, True), ("", True, True), ("maybe", True, True), (" OFF ", True, False), ("0", True, False),
    (None, False, False), ("", False, False), ("maybe", False, False), (" Yes ", False, True), ("1", False, True)])
def test_switches_accept_the_usual_words_and_ignore_the_rest(value, default, expected):
    env = {} if value is None else {"SWITCH": value}
    assert switched_on("SWITCH", default=default, env=env) is expected


def test_first_json_skips_thinking_and_broken_starts():
    reply = '<think>{"a": 0} [0]</think> Sure {oops} here: {"a": [1]} and [2]'
    assert first_json(reply, "{") == {"a": [1]} and first_json(reply, "[") == [1]
    assert first_json("none", "{") is None and first_json(None, "[") is None
