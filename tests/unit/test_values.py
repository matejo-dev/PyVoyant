import pytest

from pyvoyant.values import CUT_MARK, MAX_TEXT, REDACTED, Redactor


@pytest.mark.parametrize(
    "name", ["password", "DB_PASSWORD", "api-key", "apiKey", "X_Auth_Token", "private_key"]
)
def test_a_listed_name_is_redacted_whatever_its_case_and_separators(name):
    assert Redactor().render(name, '"hunter2"') == REDACTED


def test_an_ordinary_name_keeps_its_value():
    assert Redactor().render("customer", '"acme"') == '"acme"'


def test_a_container_mentioning_a_listed_name_is_hidden_whole():
    assert Redactor().render("headers", '{"Authorization": "Bearer x", "Accept": "*/*"}') == REDACTED


def test_a_plain_string_mentioning_a_listed_name_is_not_a_container():
    # By name only: the contract does not promise to recognise secrets by content.
    assert Redactor().render("message", '"your password expired"') == '"your password expired"'


def test_the_list_can_be_extended_but_blank_entries_do_not_redact_everything():
    redactor = Redactor(("Session-Id", " "))
    assert redactor.render("session_id", '"abc"') == REDACTED
    assert redactor.render("customer", '"acme"') == '"acme"'


def test_long_text_is_cut_and_the_cut_is_marked():
    rendered = Redactor().render("body", "x" * (MAX_TEXT + 1))
    assert rendered == "x" * MAX_TEXT + CUT_MARK
    assert Redactor().render("body", "x" * MAX_TEXT) == "x" * MAX_TEXT
