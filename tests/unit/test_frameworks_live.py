"""Line probes in the workers of real servers: gunicorn's sync workers and Celery's
prefork pool. Both fork their workers, and both workers wait for work in a blocking
call, which is when a probe cannot be installed (its loader runs on the main thread).

Needs CPython 3.14 (probes) and root with CAP_SYS_PTRACE on Linux, as the other live
probe tests do.
"""

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from mcp import Client

from pyvoyant.server import build_server

from .test_peer_switch import _can_enter_other_users_processes

pytestmark = pytest.mark.skipif(
    sys.version_info < (3, 14) or not _can_enter_other_users_processes(),
    reason="needs CPython 3.14 and root with CAP_SYS_PTRACE on Linux",
)

WEB_APP = """\
import os

# Each worker imports the app after it forked, just before it waits for its first request.
open(os.path.join(os.path.dirname(os.path.abspath(__file__)), f"ready-{os.getpid()}"), "w").close()


def handle(path):
    answer = path.upper() + " " + str(os.getpid())  # PROBED
    return answer


def app(environ, start_response):
    body = handle(environ["PATH_INFO"]).encode()
    start_response("200 OK", [("Content-Type", "text/plain")])
    return [body]
"""

TASKS = """\
import os

from celery import Celery
from celery.signals import worker_process_init

here = os.path.dirname(os.path.abspath(__file__))
folder = os.path.join(here, "broker")
app = Celery("tasks", broker="filesystem://")
app.conf.broker_transport_options = {
    "data_folder_in": folder,
    "data_folder_out": folder,
    # kombu's default is "control" in the working directory, which is wherever the tests run.
    "control_folder": folder,
    "polling_interval": 0.1,
}
app.conf.worker_hijack_root_logger = False


@worker_process_init.connect
def ready(**_):  # in the pool process, just before it waits for its first task
    open(os.path.join(here, f"ready-{os.getpid()}"), "w").close()


@app.task
def work(number):
    total = number * 2  # PROBED
    return total
"""


@pytest.fixture
def folder():
    made = Path(tempfile.mkdtemp(dir="/tmp"))
    yield made
    for path in sorted(made.rglob("*"), reverse=True):
        path.rmdir() if path.is_dir() else path.unlink()
    made.rmdir()


def children(pid: int) -> list[int]:
    found = []
    for name in os.listdir("/proc"):
        if name.isdigit():
            try:
                stat = Path(f"/proc/{name}/stat").read_text(encoding="utf-8")
            except OSError:
                continue
            if int(stat[stat.rfind(")") + 2 :].split()[1]) == pid:
                found.append(int(name))
    return sorted(found)


@asynccontextmanager
async def running(command, cwd):
    process = subprocess.Popen(command, cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        yield process
    finally:
        process.terminate()
        process.wait(timeout=30)


async def call(client, tool, **arguments):
    result = await client.call_tool(tool, arguments)
    assert not result.is_error, result.content[0].text
    return json.loads(result.content[0].text)


async def probe_state(client, session_id):
    (probe,) = (await call(client, "list_probes", sessionId=session_id))["items"]
    return probe


def ready_workers(folder: Path, parent: int, count: int, seconds: float = 60.0) -> list[int]:
    """The workers that said they wait for work (a ready-<pid> file each), once `count` have.
    Their own word, not the first children seen: a parent may start other processes too."""
    deadline = time.monotonic() + seconds
    while len(found := sorted(folder.glob("ready-*"))) < count:
        assert time.monotonic() < deadline, f"{count} workers never got ready: {found}"
        time.sleep(0.05)
    workers = sorted(int(path.name.removeprefix("ready-")) for path in found)
    assert set(workers) <= set(children(parent)), (workers, children(parent))
    return workers


def listening_port(log: Path, seconds: float = 30.0) -> int:
    """The port gunicorn bound, from its log: asked for port 0, it takes a free one itself."""
    deadline = time.monotonic() + seconds
    while not (found := re.search(r"Listening at: http://127\.0\.0\.1:(\d+)", read(log))):
        assert time.monotonic() < deadline, read(log)
        time.sleep(0.05)
    return int(found.group(1))


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


async def test_gunicorn_workers_install_on_their_next_request_and_capture_only_their_own(folder):
    (folder / "webapp.py").write_text(WEB_APP, encoding="utf-8")
    log = folder / "gunicorn.log"
    # A sync worker also wakes up every half --timeout without a request (15 s by default):
    # a longer one keeps that wake-up from installing the probe in this test.
    command = [sys.executable, "-m", "gunicorn", "-w", "2", "-b", "127.0.0.1:0", "--timeout", "120"]
    command += ["--error-logfile", str(log), "webapp:app"]
    async with running(command, folder) as master, Client(build_server("observe")) as client:
        port = listening_port(log)
        workers = ready_workers(folder, master.pid, 2)
        sessions = {}
        for worker in workers:
            sessions[worker] = (await call(client, "attach", pid=worker))["sessionId"]
            probe = await call(
                client,
                "set_probe",
                sessionId=sessions[worker],
                file=str(folder / "webapp.py"),
                content='answer = path.upper() + " " + str(os.getpid())  # PROBED',
                intervalMs=100,
                maxCaptures=1000,
                timeoutMs=1000,
            )
            # An idle sync worker waits in select(): its main thread runs no Python, so
            # the probe waits for the next request (or the worker's own periodic wake-up).
            assert probe["state"] == "Pending", probe

        served = {worker: 0 for worker in workers}
        for number in range(20):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/r{number}", timeout=30) as answer:
                served[int(answer.read().decode().split()[-1])] += 1
            # Three intervals: the agent's thread re-arms the line before the next request.
            await anyio.sleep(0.3)
        for worker in workers:
            # The request that ran the loader may pass the line before the install.
            with anyio.fail_after(15):  # the agent writes its captures out on its own thread
                while True:
                    page = await call(client, "get_captures", sessionId=sessions[worker], max=1000)
                    if len(page["items"]) >= served[worker] - 1:
                        break
                    await anyio.sleep(0.1)
            assert {capture["osThreadId"] for capture in page["items"]} <= {worker}
            assert len(page["items"]) <= served[worker], served  # never more than one per request
            if served[worker]:
                assert (await probe_state(client, sessions[worker]))["state"] == "Armed"

        master.send_signal(signal.SIGHUP)  # gunicorn replaces its workers
        with anyio.fail_after(15):
            while (await probe_state(client, sessions[workers[0]]))["state"] != "Ended":
                await anyio.sleep(0.1)
        ended = await probe_state(client, sessions[workers[0]])
        assert ended["endReason"] == "TargetExited", ended
        status = await call(client, "session_status", sessionId=sessions[workers[0]])
        assert status["state"] == "Exited"


async def test_a_celery_pool_process_installs_when_a_task_arrives(folder):
    (folder / "tasks.py").write_text(TASKS, encoding="utf-8")
    (folder / "broker").mkdir()
    command = [sys.executable, "-m", "celery", "-A", "tasks", "worker", "--pool", "prefork", "-c", "1"]
    async with running(command, folder) as main, Client(build_server("observe")) as client:
        (pool,) = ready_workers(folder, main.pid, 1)  # it then waits on its pipe for a task
        await call(client, "attach", pid=pool)
        probe = await call(
            client,
            "set_probe",
            file=str(folder / "tasks.py"),
            content="total = number * 2  # PROBED",
            intervalMs=100,
            timeoutMs=1000,
        )
        # The pool process waits for a task in a blocking read of its pipe.
        assert probe["state"] == "Pending", probe

        sys.path.insert(0, str(folder))
        try:
            import tasks  # the module written above: it sends through the broker
        finally:
            sys.path.remove(str(folder))
            sys.modules.pop("tasks", None)
        sent = 0
        with anyio.fail_after(30):
            while True:  # tasks one at a time, until one reaches the armed line
                tasks.work.delay(sent)
                sent += 1
                await anyio.sleep(1)
                page = await call(client, "get_captures")
                if page["items"]:
                    break
        capture = page["items"][0]
        assert capture["osThreadId"] == pool and capture["function"] == "work"
        assert {"name": "number", "value": capture["locals"][0]["value"], "argument": True} == capture[
            "locals"
        ][0]
        assert (await call(client, "list_probes"))["items"][0]["state"] == "Armed"
