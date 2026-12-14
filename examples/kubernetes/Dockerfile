# The server as a sidecar image, built from a clone of this repository.
# Build context: the repository root.
#   docker build -f examples/kubernetes/Dockerfile -t pyvoyant-sidecar .
# Its own CPython is independent of the target's: what runs in a target is started with
# the target's own interpreter.
FROM python:3.14-slim
WORKDIR /build
COPY requirements.txt pyproject.toml README.md LICENSE ./
COPY src ./src
# The dependencies are checked against their hashes; building the package itself fetches
# its build backend, hatchling, without one.
RUN pip install --no-cache-dir --root-user-action=ignore --require-hashes -r requirements.txt \
    && pip install --no-cache-dir --root-user-action=ignore --no-deps .
WORKDIR /
# The server is not started here: each MCP client starts its own, through kubectl exec.
CMD ["sleep", "infinity"]
