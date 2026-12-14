#!/bin/sh
# Regenerates the hash-locked requirement files from pyproject.toml.
# Run from the repository root, inside a Linux container so that the result does not
# depend on the host:
#   docker run --rm -v "$PWD:/repo" -w /repo python:3.12-slim sh scripts/lock.sh
# The files are universal (every platform and every supported CPython), so one run
# serves x86-64 and arm64 alike.
set -eu
pip install --quiet --root-user-action=ignore --disable-pip-version-check --require-hashes -r scripts/uv-requirements.txt
uv pip compile pyproject.toml --universal --python-version 3.11 --generate-hashes --quiet \
  --custom-compile-command "sh scripts/lock.sh" --output-file requirements.txt
uv pip compile pyproject.toml --extra debug --universal --python-version 3.11 --generate-hashes --quiet \
  --custom-compile-command "sh scripts/lock.sh" --output-file requirements-debug.txt
# The tests exercise the debug profile, so the development file carries debugpy too.
uv pip compile pyproject.toml --extra dev --extra debug --universal --python-version 3.11 --generate-hashes --quiet \
  --custom-compile-command "sh scripts/lock.sh" --output-file requirements-dev.txt
