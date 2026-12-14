# The server's side of the integration tests: the package installed as a user
# would install it, plus the test runner. Build context: the repository root.
# PYTHON is the target's CPython version: the debug profile's tests run programs with it.
ARG PYTHON=3.14
FROM python:${PYTHON}-slim AS target-python

# The server runs CPython 3.14, the version tasks and probes need: where the kernel's Yama
# module restricts tracing, as on CI's hosted runners, only a server of the target's
# version can read a 3.14 target's tasks and install probes (ADR-0006). The 3.9 and 3.12
# targets show that it still reads other versions' stacks.
FROM python:3.14-slim
WORKDIR /repo
COPY requirements-dev.txt ./
RUN pip install --no-cache-dir --root-user-action=ignore --require-hashes -r requirements-dev.txt
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir --root-user-action=ignore --no-deps --no-build-isolation .
# The target's interpreter next to the server's own (it finds its library through its
# relative run path, so it runs from any directory).
COPY --from=target-python /usr/local /opt/target-python
COPY tests ./tests
CMD ["sleep", "infinity"]
