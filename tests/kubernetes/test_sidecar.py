"""The recipe of examples/kubernetes, in a real cluster: the server runs in the pod's sidecar
and an MCP client reaches it through `kubectl exec -i`, as the recipe's README says.

The CI job "kubernetes" creates the cluster and the pods; run locally, it needs pods made
the same way (CONTRIBUTING.md). PYVOYANT_POD names the pod of pod.yaml as it is,
PYVOYANT_POD_FEWER one whose sidecar lacks CHOWN, FOWNER and DAC_OVERRIDE. kubectl uses
its own configuration: KUBECONFIG, or the current context.
"""

import json
import os
import subprocess
import time

import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

POD = os.environ.get("PYVOYANT_POD", "")
POD_FEWER = os.environ.get("PYVOYANT_POD_FEWER", "")
PROBED = "total = order_id * 2  # a line to probe"

pytestmark = pytest.mark.skipif(not POD, reason="needs a pod made from examples/kubernetes/pod.yaml")

# The servers running in the sidecar: their command line is the interpreter, then the
# `pyvoyant` script. Run there with the sidecar's own interpreter.
SERVERS = """
import os
for pid in os.listdir("/proc"):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as file:
            args = file.read().split(b"\\0")
    except OSError:
        continue
    if len(args) > 1 and args[1].endswith(b"/pyvoyant"):
        print(pid)
"""


def exec_server(pod: str) -> list[str]:
    """The command an MCP client is configured with (examples/kubernetes/README.md)."""
    return ["kubectl", "exec", "-i", pod, "-c", "pyvoyant", "--", "pyvoyant"]


def server_parameters(pod: str) -> StdioServerParameters:
    # The MCP client passes on only a few variables of its own by default: without the
    # whole environment, kubectl would not see KUBECONFIG and would use its default file.
    command, *args = exec_server(pod)
    return StdioServerParameters(command=command, args=args, env=dict(os.environ))


def in_pod(pod: str, container: str, *command: str) -> str:
    done = subprocess.run(
        ["kubectl", "exec", pod, "-c", container, "--", *command], capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def servers(pod: str) -> list[str]:
    return in_pod(pod, "pyvoyant", "python", "-c", SERVERS).split()


def none_left(pod: str, seconds: float = 30.0) -> bool:
    deadline = time.monotonic() + seconds
    while servers(pod):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.5)
    return True


async def call(client, tool, **arguments):
    result = await client.call_tool(tool, arguments)
    text = result.content[0].text
    assert not result.is_error, f"{tool}: {text}"
    try:
        return json.loads(text)
    except ValueError:
        return text


async def attach_to_the_service(client) -> dict:
    listed = await call(client, "list_processes")
    (service,) = [found for found in listed if found["user"] == "1000"]
    return await call(client, "attach", pid=service["pid"])


async def test_every_observe_tool_works_on_the_service_and_leaves_nothing_behind():
    async with Client(server_parameters(POD)) as client:
        session = await attach_to_the_service(client)
        assert {name: found["available"] for name, found in session["capabilities"].items()} == {
            "stacks": True,
            "tasks": True,
            "probes": True,
            "debugger": False,  # the observe profile
        }, session

        stacks = await call(client, "get_stacks")
        frames = [frame for thread in stacks["items"] for frame in thread["frames"]]
        assert any(frame["file"] == "/app/app.py" for frame in frames), stacks

        tasks = await call(client, "list_tasks")
        functions = {step["function"] for task in tasks["items"] for step in task["coroutineStack"]}
        assert "main" in functions, tasks

        probe = await call(client, "set_probe", file="/app/app.py", content=PROBED)
        assert probe["state"] == "Armed", probe
        captures = await call(client, "get_captures", timeoutMs=10_000)
        assert captures["items"], captures
        assert "order_id" in {variable["name"] for variable in captures["items"][0]["locals"]}, captures
        removed = await call(client, "remove_probe", probeId=probe["probeId"])
        assert removed["state"] == "Ended" and removed["endReason"] == "Removed", removed

        await call(client, "close_session", sessionId=session["sessionId"])
        assert not [name for name in in_pod(POD, "app", "ls", "/tmp").split() if name.startswith("pyvoyant-")]
    assert none_left(POD), "a server was left running in the sidecar after the client closed"


def test_a_server_whose_client_is_killed_ends():
    client = subprocess.Popen(exec_server(POD), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        }
        client.stdin.write(json.dumps(request).encode() + b"\n")
        client.stdin.flush()
        assert b'"id":1' in client.stdout.readline().replace(b" ", b"")  # the server is up
        assert servers(POD)
    finally:
        client.kill()
        client.wait()
        client.stdin.close()
        client.stdout.close()
    assert none_left(POD), "the server outlived its killed client"


@pytest.mark.skipif(not POD_FEWER, reason="needs the pod without CHOWN, FOWNER and DAC_OVERRIDE")
async def test_without_the_three_ownership_capabilities_probes_are_unavailable_and_say_why():
    async with Client(server_parameters(POD_FEWER)) as client:
        session = await attach_to_the_service(client)
        assert session["capabilities"]["stacks"] == {"available": True}, session
        assert session["capabilities"]["tasks"] == {"available": True}, session
        probes = session["capabilities"]["probes"]
        assert not probes["available"], session
        assert probes["reason"].startswith("The server lacks CAP_CHOWN, CAP_DAC_OVERRIDE, CAP_FOWNER:"), (
            session
        )
        await call(client, "close_session", sessionId=session["sessionId"])
