# The server as a sidecar image, built from a clone of this repository.
# Build context: the repository root.
#   docker build -f examples/kubernetes/Dockerfile -t pyvoyant-sidecar .
# CPython 3.14, the version tasks and probes need in a target: where the kernel's Yama
# module restricts tracing, the server acts with its own interpreter, which must be the
# target's major and minor version (docs/adr/0006).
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
