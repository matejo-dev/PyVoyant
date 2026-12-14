"""Command line: ``pyvoyant`` starts the server on stdio."""

import argparse
import logging
import sys

from pyvoyant import __version__
from pyvoyant.server import build_server


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="pyvoyant",
        description="MCP server for diagnosing running Python processes. Speaks MCP on stdin/stdout.",
    )
    parser.add_argument("--version", action="version", version=f"pyvoyant {__version__}")
    parser.add_argument(
        "--profile",
        choices=["observe", "debug"],
        default="observe",
        help="which tools the server offers. 'observe' never suspends a target and never runs "
        "caller-supplied code in it. 'debug' adds the interactive debugger (pause, step, "
        "evaluate), for local and development use; it needs pyvoyant[debug].",
    )
    parser.add_argument(
        "--redact",
        action="append",
        default=[],
        metavar="NAME",
        help="an extra name whose values are replaced by <redacted> (repeatable). "
        "The built-in list cannot be shortened.",
    )
    parser.add_argument(
        "--allow-command-lines",
        action="store_true",
        help="let list_processes return command lines, which can contain secrets.",
    )
    parser.add_argument(
        "--allow-auto-attach",
        action="store_true",
        help="debug profile: let set_auto_attach turn on. While it is on, debugpy listens on a "
        "loopback port that any local process in the server's network can connect to, without "
        "authentication, and control the programs being debugged.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    options = parse(argv)
    # stdout carries the protocol: everything else goes to stderr.
    logging.basicConfig(
        stream=sys.stderr, level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s"
    )
    try:
        server = build_server(
            options.profile,
            redaction=tuple(options.redact),
            allow_command_lines=options.allow_command_lines,
            allow_auto_attach=options.allow_auto_attach,
        )
    except ValueError as error:  # a profile this installation cannot serve, or a bad combination
        sys.exit(f"pyvoyant: {error}")
    server.run("stdio")


if __name__ == "__main__":
    main()
