import pytest

from horizon import autonomy, cli


@pytest.mark.parametrize(("reply", "expected"), [
    ("The setting is missing. Should I set `retry_limit` to `3`?",
     "Should I set `retry_limit` to `3`?"),
    ("```text\nWould you like me to continue?\n```\nWhich value do you want for `mode`?",
     "Which value do you want for `mode`?"),
    ("```text\nWould you like me to continue?\n```", None),
    ("Should I use `ready?`", None),
    ("`ready? yes` is the default; should I keep it?",
     "`ready? yes` is the default; should I keep it?"),
    ("All set. Let me know if you’d like me to change `mode`.",
     "Let me know if you’d like me to change `mode`."),
])
def test_asking_returns_the_original_question(reply, expected):
    assert autonomy.asking(reply) == expected


def test_asking_looks_only_at_the_end_of_a_long_reply():
    question = "Should I update `version`?"
    assert autonomy.asking("word " * autonomy.ASK_CHARS + "\n" + question) == question
    assert autonomy.asking(question + "\n" + "word " * autonomy.ASK_CHARS) is None


def test_asking_does_not_count_the_length_of_code_blocks():
    code = "```diff\n" + "x" * autonomy.ASK_CHARS + "\n```"
    question = "Should I apply this to `version.py`?"
    assert autonomy.asking(f"{code}\n{question}") == question
    assert autonomy.asking(f"{question}\n{code}") == question


def test_asking_limits_the_returned_question(monkeypatch):
    monkeypatch.setattr(autonomy, "QUESTION_CHARS", len("Should I use `value`"))
    assert autonomy.asking("Should I use `value` here?") == "Should I use `value`"


def test_goal_start_help_explains_repository_options(capsys):
    with pytest.raises(SystemExit) as exit:
        cli.main(["goal", "start", "--help"])
    assert exit.value.code == 0
    help_text = capsys.readouterr().out.split("options:", 1)[1]
    repo, verify, criteria = help_text.split("--repo ", 1)[1].split("\n  --", 3)[:3]
    assert "needs --verify" in repo
    assert verify.startswith("verify ") and "Needs --repo" in " ".join(verify.split())
    assert criteria.startswith("criteria ") and "Needs --repo" in " ".join(criteria.split())
