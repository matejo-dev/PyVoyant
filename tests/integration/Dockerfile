# The server's side of the integration tests: the package installed as a user
# would install it, plus the test runner. Build context: the repository root.
# PYTHON is the target's CPython version: the debug profile's tests run programs with it.
ARG PYTHON=3.14
FROM python:${PYTHON}-slim AS target-python

FROM python:3.12-slim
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
