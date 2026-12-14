import sys

import pytest

from pyvoyant import __main__, __version__


def test_defaults_are_the_restrictive_ones():
    options = __main__.parse([])
    assert (options.profile, options.redact, options.allow_command_lines) == ("observe", [], False)
    assert options.allow_auto_attach is False


def test_options_reach_the_server(monkeypatch):
    seen = {}

    class Server:
        def run(self, transport):
            seen["transport"] = transport

    def build(profile, **options):
        seen.update(profile=profile, **options)
        return Server()

    monkeypatch.setattr(__main__, "build_server", build)
    __main__.main(["--redact", "session_id", "--redact", "iban", "--allow-command-lines"])
    assert seen == {
        "profile": "observe",
        "redaction": ("session_id", "iban"),
        "allow_command_lines": True,
        "allow_auto_attach": False,
        "transport": "stdio",
    }
    __main__.main(["--profile", "debug", "--allow-auto-attach"])
    assert (seen["profile"], seen["allow_auto_attach"]) == ("debug", True)


def test_the_version_is_printed(capsys):
    with pytest.raises(SystemExit) as exit_:
        __main__.parse(["--version"])
    assert exit_.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_a_profile_that_does_not_exist_is_refused_on_the_command_line(capsys):
    with pytest.raises(SystemExit) as exit_:
        __main__.parse(["--profile", "everything"])
    assert exit_.value.code != 0


def test_the_debug_profile_is_chosen_on_the_command_line():
    assert __main__.parse(["--profile", "debug"]).profile == "debug"


def test_auto_attach_cannot_be_allowed_without_the_debug_profile():
    with pytest.raises(SystemExit) as exit_:
        __main__.main(["--allow-auto-attach"])
    assert exit_.value.code == "pyvoyant: --allow-auto-attach applies to the debug profile only"


def test_a_profile_the_installation_cannot_serve_ends_with_a_message_not_a_trace(monkeypatch):
    monkeypatch.setitem(sys.modules, "debugpy", None)  # as if it were not installed
    with pytest.raises(SystemExit) as exit_:
        __main__.main(["--profile", "debug"])
    assert exit_.value.code == (
        "pyvoyant: the debug profile needs debugpy, which is not installed: install "
        "pyvoyant[debug] (or requirements-debug.txt)"
    )
