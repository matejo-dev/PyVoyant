# Running the server as a sidecar in Kubernetes

The server runs in a container of the target's pod, sharing the pod's process namespace.
It is not left running there: the MCP client starts one server per connection, through
`kubectl exec`, and talks to it over that command's stdin and stdout. Nothing listens on
the network.

This recipe covers the `observe` profile. The `debug` profile attaches only to a process
of the server's own user, mount and network namespace (the
[tool contract](../../docs/tool-contract.md#debug-profile)): a process in another
container, as the service is to its sidecar, is refused.

## 1. Build the sidecar image

From the repository root:

```sh
docker build -f examples/kubernetes/Dockerfile -t pyvoyant-sidecar .
```

Push it where the cluster pulls images from, and put that name in `pod.yaml`. The image
runs CPython 3.14. Reading stacks does not depend on that; where the node's kernel
restricts tracing (`kernel.yama.ptrace_scope` 1, Ubuntu's default), listing tasks and
probes need the image's CPython to be the target's major and minor version
([ADR-0006](../../docs/adr/0006-own-interpreter-acts-on-a-target-of-its-version.md)).

## 2. Add the sidecar to the pod

[`pod.yaml`](pod.yaml) is a complete example: a small asyncio service running as user
1000, and the `pyvoyant` container next to it. What a real pod needs from it:

- `shareProcessNamespace: true` on the pod, so the sidecar sees the service's processes;
- the sidecar running as root, with every capability dropped and eight added back; the
  comments in `pod.yaml` say what each is used for. Without `CHOWN`, `FOWNER` and
  `DAC_OVERRIDE`, stacks and tasks still work, and `attach` reports probes unavailable
  and names the missing capabilities. Probes failed with any one of those three
  dropped (measured once in Docker, with `tests/unit/test_probes_live.py`); the other five are what the server's helper uses to start as the target's
  user, and were not dropped one by one;
- a sidecar command that keeps the container alive (`sleep infinity` in the image).

```sh
kubectl apply -f examples/kubernetes/pod.yaml
```

Under the Pod Security Standards, `SYS_PTRACE` is outside the *Baseline* profile: the
namespace has to admit *Privileged* pods. The other seven are allowed by Baseline.

## 3. Register the server in the MCP client

A stdio server whose command is `kubectl`:

```json
{
  "mcpServers": {
    "pyvoyant-orders": {
      "command": "kubectl",
      "args": ["exec", "-i", "orders", "-c", "pyvoyant", "--", "pyvoyant"]
    }
  }
}
```

`-i` passes the client's stdin through. Do not add `-t`: a terminal would change the
bytes of the protocol. Name the cluster with `--context` or `--kubeconfig` (and
`--namespace`) in `args`: an MCP client may start the command with only a few variables of
its own environment, and then `kubectl` does not see `KUBECONFIG` and uses its default
file and current context. Whoever may `kubectl exec` into the pod may use the server.

## What is tested

The CI job `kubernetes` (`.github/workflows/ci.yml`) runs this recipe on every change, in
a [kind](https://kind.sigs.k8s.io/) cluster, with `pod.yaml` as it is (the image loaded
into the node rather than pulled). An MCP client, started with the configuration above,
checks with `tests/kubernetes/test_sidecar.py` that:

- `attach` reports `stacks`, `tasks` and `probes` available; `get_stacks` shows the
  service's code, `list_tasks` its coroutines, a probe on `total = order_id * 2` captures
  `order_id`, and `remove_probe` ends it as `Removed`;
- after `close_session` the target's `/tmp` holds no probe directory, and after the client
  closes no server is left in the sidecar;
- when the client is killed, the server ends with it;
- with only `SYS_PTRACE`, `SYS_CHROOT`, `SETUID`, `SETGID` and `SETPCAP`, `attach` reports
  `probes` unavailable: `The server lacks CAP_CHOWN, CAP_DAC_OVERRIDE, CAP_FOWNER: ...`.

Measured once, outside CI, on minikube v1.35.0 (Kubernetes v1.32.0, Docker driver, Docker
Desktop on Windows, x86-64): connecting took about 1 s; after the client was killed while
a probe was armed, the probe's directory (`pyvoyant-` and a random suffix) was still in
the target's `/tmp` after the probe's expiry. As the
[tool contract](../../docs/tool-contract.md) says, a directory the server leaves behind
stays until the target's filesystem is cleaned, here until the container is recreated.
