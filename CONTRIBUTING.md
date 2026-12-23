# Contributing to PyVoyant

Thanks for considering a contribution. By participating you agree to the
[Code of Conduct](CODE_OF_CONDUCT.md).

**The project is alpha.** The server ([src/pyvoyant](src/pyvoyant)) implements the
whole [tool contract](docs/tool-contract.md); the decisions behind it are in
[docs/adr](docs/adr). The most useful contributions right now are runs on other
environments (another kernel, another container runtime, another CPython build, the
items the contract marks **to verify**) and feedback on the contract.

## Before you start

- **Bugs and ideas**: open an issue using one of the templates. The environment details
  the bug template asks for are what make a report reproducible.
- **Security problems**: do not open a public issue. Follow [SECURITY.md](SECURITY.md).
- **Larger changes**: open an issue first and describe the approach. Decisions that
  shape the design are recorded as ADRs in [docs/adr](docs/adr); read them before
  proposing to change one.

## Run the tests

You need Docker with Compose; nothing is installed on the host. These are the commands
CI runs.

Lint, format check and unit tests (replace `3.12` with any supported version; on 3.11 CI
also leaves `*/pyvoyant/agent.py` out of the report, since the probe agent needs
`sys.monitoring`, and on 3.12 it installs `gdb` so that the attach through it is tested):

```sh
docker run --rm --cap-add SYS_PTRACE -v "$PWD:/repo" -w /repo python:3.12-slim sh -c '
  pip install --quiet --root-user-action=ignore --require-hashes -r requirements-dev.txt &&
  pip install --quiet --root-user-action=ignore --no-deps --no-build-isolation . &&
  ruff check . && ruff format --check . &&
  coverage run -m pytest -rs && coverage combine --quiet &&
  coverage report --omit="*/pyvoyant/winapi.py" --fail-under=93'
```

That is one CI unit job. CI also holds the combined report of every Linux and Windows run
to the 95% of `pyproject.toml` (ADR-0005), which no single run reaches.

The unit tests replay recorded reader output against a proc tree built on disk, and talk
to the server through an in-memory MCP client. They need Linux: some build links and
pipes. A few start processes as another user and switch to them the way the server
does; they need root and `CAP_SYS_PTRACE`, hence the flag, and are skipped without it.

On Windows, `python -m pytest` in an environment with `requirements-dev.txt` and then the
package itself installed (`pip install --no-deps --no-build-isolation .`) runs the rest, with `tests/unit/test_winapi.py` and `tests/unit/test_windows_live.py`,
which drive real processes of your user, the debugger included. The modules built on
Linux mechanisms are not collected there (`tests/unit/conftest.py`).

Integration tests start the installed `pyvoyant` command and speak MCP to it over
stdio, against a process that is deadlocked on purpose and runs as another user:

```sh
cd tests/integration
PYTHON=3.14 docker compose up -d --build     # the target's CPython: 3.9, 3.12 or 3.14
docker compose exec -T server python -m pytest tests/integration -rs
docker compose exec -T server-nocap python -m pytest tests/integration -rs
docker compose down -v
```

`server` holds `CAP_SYS_PTRACE`; `server-nocap` does not, and its run checks that the
server says so instead of reading (the tests that need to read are skipped there by
design).

The Kubernetes recipe in [examples/kubernetes](examples/kubernetes) is tested in a real
cluster by the CI job `kubernetes` (`.github/workflows/ci.yml`): it builds the sidecar
image, applies `pod.yaml` as it is plus a copy without `CHOWN`, `FOWNER` and
`DAC_OVERRIDE`, and runs `tests/kubernetes` through `kubectl exec -i`. To run it on a
cluster of your own, repeat that job's steps, then:

```sh
PYVOYANT_POD=orders PYVOYANT_POD_FEWER=orders-fewer python -m pytest tests/kubernetes -rs
```

kubectl uses its own configuration, so point `KUBECONFIG` (or the current context) at a
cluster meant for tests before running it.

The CPython images are named by tag (`python:3.14-slim`), not by digest, on purpose: the
tests then run on the latest patch release of each CPython, the one a user installs, and
the sidecar image in [examples/kubernetes](examples/kubernetes) does not hold whoever
copies it to an old patch. The price is that a new patch release can change a result
without a commit here; a CI run names the image it pulled in its log.

## What a change needs

- **Checks that can fail.** A test or check must break when the behaviour it names
  breaks. No sleeps used as the only synchronisation where a condition can be awaited,
  and every wait bounded.
- **Linux is the reference.** The code runs in Linux containers; CI runs on Linux x64
  and arm64, and the unit tests on Windows too. Do not assume a drive letter, a
  case-insensitive file system or CRLF line endings; in code that runs on Windows, do
  not assume the reverse either.
- **Measured claims.** A number or a "works on X" in the docs names the test or command
  that produced it, and the environment it ran on.
- **Docs follow the code.** Update the documentation your change makes stale.
- **English** for code comments, documentation and commit messages.
- **No private identifiers**: no internal host names, private package indexes or
  machine-specific paths in code, tests, docs or commit messages.

## Dependencies

Every dependency is installed from a hash-locked file: `requirements.txt` for running
the server, `requirements-debug.txt` for the debug profile, `requirements-dev.txt` for
tests and CI. All three are generated from
`pyproject.toml` by [scripts/lock.sh](scripts/lock.sh) (the command is in its header);
never edit them by hand. A change to the dependencies in `pyproject.toml` comes with the
regenerated files in the same pull request. A program the server runs, or whose
behaviour it reports on, is also listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Releases

A release is published by [the release workflow](.github/workflows/release.yml), from a
version tag on `main`; its header lists the one-time setup. The version lives in one
place, `__version__` in [src/pyvoyant/__init__.py](src/pyvoyant/__init__.py), and changes
through a pull request. Once that is merged, the workflow can be run by hand on `main` to
upload the same files to TestPyPI first; then `git tag v<version>` on the merge commit and
`git push origin v<version>` start the release. It runs the whole CI again, builds the
source package and the wheel, installs the wheel on the oldest and the newest supported
CPython, and waits for the maintainer's approval before it uploads to PyPI with Trusted
Publishing and creates the GitHub Release. The tag must equal the version, written as
PEP 440 spells it (`v0.2.0`, `v0.2.0rc1`).

## Pull requests

Keep a pull request to one concern, explain the why in the description, and expect CI
to pass before review. Dependency updates arrive through Dependabot; if you bump a
dependency by hand, say what changed for this project.
