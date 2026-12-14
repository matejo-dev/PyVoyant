"""The server as an MCP client sees it: tool list, results, errors."""

import json
from contextlib import asynccontextmanager

import pytest
from mcp import Client

from pyvoyant import instructions
from pyvoyant.server import RESULT_LIMIT_BYTES, build_server
from pyvoyant.stacks import StackReader
from pyvoyant.tasks import TaskReader
from pyvoyant.values import REDACTED

from .conftest import RECORDED, FakePySpy, FakeTaskHelper, add_process

OBSERVE_TOOLS = {
    "get_instructions",
    "list_processes",
    "attach",
    "list_sessions",
    "session_status",
    "close_session",
    "get_stacks",
    "list_tasks",
    "set_probe",
    "list_probes",
    "get_captures",
    "remove_probe",
}


@asynccontextmanager
async def connect(procfs, stacks, tasks=None, **options):
    tasks = tasks or TaskReader(FakeTaskHelper())
    server = build_server("observe", procfs=procfs, stacks=stacks, tasks=tasks, **options)
    async with Client(server) as client:
        yield client


@pytest.fixture
async def client(procfs, stacks, tasks):
    async with connect(procfs, stacks, tasks) as connected:
        yield connected


async def call(client, tool, **arguments):
    result = await client.call_tool(tool, arguments)
    assert not result.is_error, result.content[0].text
    text = result.content[0].text
    return text if tool == "get_instructions" else json.loads(text)


async def error(client, tool, **arguments) -> str:
    result = await client.call_tool(tool, arguments)
    assert result.is_error
    return result.content[0].text


async def test_only_the_tools_of_the_profile_are_listed_and_each_is_described(client):
    tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    assert set(tools) == OBSERVE_TOOLS
    for tool in tools.values():
        assert tool.description and not tool.description.startswith(" ")
        assert tool.annotations.open_world_hint is False
    read_only = {name for name, tool in tools.items() if tool.annotations.read_only_hint}
    assert read_only == OBSERVE_TOOLS - {"attach", "close_session", "set_probe", "remove_probe"}
    assert tools["close_session"].annotations.destructive_hint is True


def test_a_profile_that_does_not_exist_is_refused():
    with pytest.raises(ValueError, match="'everything' does not exist: choose observe or debug"):
        build_server("everything")


async def test_the_playbook_is_served_both_ways(client):
    assert await call(client, "get_instructions") == instructions.OBSERVE
    assert client.instructions == instructions.OBSERVE


async def test_processes_are_listed_without_command_lines_by_default(client):
    assert await call(client, "list_processes") == [
        {"pid": 7, "parentPid": 1, "name": "python", "isPython": True, "user": "app"}
    ]
    everything = await call(client, "list_processes", pythonOnly=False)
    assert [p["pid"] for p in everything] == [7, 8]
    assert all("commandLine" not in p for p in everything)


async def test_command_lines_appear_only_when_the_server_was_started_to_allow_them(proc_root, procfs, stacks):
    add_process(proc_root, 9, cmdline=b"")
    async with connect(procfs, stacks, allow_command_lines=True) as client:
        by_pid = {p["pid"]: p for p in await call(client, "list_processes")}
    assert by_pid[7]["commandLine"] == "python hang.py"
    assert "commandLine" not in by_pid[9]


async def test_attach_opens_a_session_and_reports_what_the_target_supports(client):
    session = await call(client, "attach", pid=7)
    assert session["sessionId"] == "s1"
    assert (session["pid"], session["mode"], session["state"]) == (7, "Observe", "Running")
    assert session["python"] == {"version": "3.12.8", "user": "app"}
    capabilities = session["capabilities"]
    assert capabilities["stacks"] == {"available": True}
    assert capabilities["debugger"] == {
        "available": False,
        "reason": "The server runs with the observe profile.",
    }
    # The recorded target runs 3.12: tasks are refused by version, without starting a helper.
    assert capabilities["tasks"]["available"] is False and "3.14" in capabilities["tasks"]["reason"]
    assert capabilities["probes"]["available"] is False and capabilities["probes"]["reason"]


async def test_attaching_twice_to_the_same_process_returns_the_same_session(client):
    first = await call(client, "attach", pid=7)
    assert (await call(client, "attach", pid=7))["sessionId"] == first["sessionId"]
    assert len(await call(client, "list_sessions")) == 1


async def test_attach_refuses_a_missing_process_and_one_that_is_not_python(client):
    assert "no process 999" in await error(client, "attach", pid=999)
    assert "no Python interpreter" in await error(client, "attach", pid=8)
    assert await call(client, "list_sessions") == []


async def test_a_process_this_server_may_not_inspect_is_listed_as_undecided_and_can_be_attached(
    proc_root, client, py_spy
):
    (add_process(proc_root, 15, passwd=None) / "maps").unlink()
    listed = {p["pid"]: p for p in await call(client, "list_processes")}
    assert listed[15] == {"pid": 15, "parentPid": 1, "name": "python", "user": "1000"}
    py_spy.failure = "Error: Permission denied (os error 13)\n"
    session = await call(client, "attach", pid=15)
    assert session["capabilities"]["stacks"]["available"] is False


async def test_a_target_whose_memory_cannot_be_read_still_gets_a_session(client, py_spy):
    py_spy.failure = "Error: Permission denied (os error 13)\n"
    session = await call(client, "attach", pid=7)
    assert session["python"] == {"user": "app"}  # the version is not known without a read
    stacks = session["capabilities"]["stacks"]
    assert stacks["available"] is False and "Permission denied" in stacks["reason"]
    assert "Permission denied" in await error(client, "get_stacks")
    # session_status checks again: the capability can come back.
    py_spy.failure = None
    assert (await call(client, "session_status"))["capabilities"]["stacks"] == {"available": True}


async def test_list_sessions_leaves_capabilities_out(client):
    await call(client, "attach", pid=7)
    (listed,) = await call(client, "list_sessions")
    assert listed["sessionId"] == "s1" and "capabilities" not in listed


async def test_stacks_are_read_through_the_session(client):
    await call(client, "attach", pid=7)
    result = await call(client, "get_stacks")
    assert (result["total"], result["truncated"]) == (3, False)
    assert result["items"][0]["frames"][0] == {"function": "take_twice", "file": "/srv/hang.py", "line": 34}
    assert result["readAt"].endswith("Z")


async def test_stacks_with_locals_are_redacted_at_the_tool_boundary(procfs, stacks):
    async with connect(procfs, stacks, redaction=("customer",)) as client:
        await call(client, "attach", pid=7)
        top = (await call(client, "get_stacks", locals=True))["items"][0]["frames"][0]
    values = {v["name"]: v["value"] for v in top["locals"]}
    assert values["order_id"] == "42"
    assert values["api_token"] == REDACTED  # built-in list
    assert values["customer"] == REDACTED  # added when the server started


async def test_the_default_frame_bound_is_lower_with_locals(procfs):
    frames = [{"name": f"f{i}", "filename": "a.py", "line": i, "locals": []} for i in range(60)]
    stacks = StackReader(FakePySpy(threads=[{**RECORDED[0], "frames": frames}]))
    async with connect(procfs, stacks) as client:
        await call(client, "attach", pid=7)
        assert len((await call(client, "get_stacks"))["items"][0]["frames"]) == 50
        assert len((await call(client, "get_stacks", locals=True))["items"][0]["frames"]) == 20
        assert len((await call(client, "get_stacks", maxFrames=60))["items"][0]["frames"]) == 60


async def test_one_thread_can_be_selected_by_name_or_by_os_thread_id(client):
    await call(client, "attach", pid=7)
    by_name = await call(client, "get_stacks", thread="worker-spin")
    by_id = await call(client, "get_stacks", thread="9")
    assert by_name["items"] == by_id["items"] and by_name["total"] == 1
    assert (await call(client, "get_stacks", thread="nobody"))["items"] == []


async def test_threads_are_paged(client):
    await call(client, "attach", pid=7)
    first = await call(client, "get_stacks", max=2)
    assert (len(first["items"]), first["truncated"], first["nextOffset"]) == (2, True, 2)
    last = await call(client, "get_stacks", max=2, offset=first["nextOffset"])
    assert len(last["items"]) == 1 and "nextOffset" not in last


async def test_one_thread_larger_than_the_limit_is_refused_with_advice_not_returned(procfs):
    frames = [{"name": "f" * 150, "filename": "a" * 150, "line": i, "locals": []} for i in range(1000)]
    stacks = StackReader(FakePySpy(threads=[{**RECORDED[0], "frames": frames}]))
    async with connect(procfs, stacks) as client:
        await call(client, "attach", pid=7)
        assert "lower maxFrames" in await error(client, "get_stacks", maxFrames=1000)


async def test_text_that_no_transport_can_encode_is_replaced_not_fatal(procfs):
    threads = [{**RECORDED[0], "thread_name": "bad\ud800name"}]
    async with connect(procfs, StackReader(FakePySpy(threads=threads))) as client:
        await call(client, "attach", pid=7)
        assert (await call(client, "get_stacks"))["items"][0]["name"] == "bad?name"


async def test_a_result_over_the_size_limit_is_cut_at_a_whole_thread(procfs):
    frames = [{"name": "f" * 150, "filename": "a" * 150, "line": i, "locals": []} for i in range(200)]
    threads = [{**RECORDED[0], "os_thread_id": n, "frames": frames} for n in range(10)]
    async with connect(procfs, StackReader(FakePySpy(threads=threads))) as client:
        await call(client, "attach", pid=7)
        raw = await client.call_tool("get_stacks", {"maxFrames": 200})
        text = raw.content[0].text
        result = json.loads(text)
        assert len(text.encode()) <= RESULT_LIMIT_BYTES + 64  # readAt is added after the cut
        assert 0 < len(result["items"]) < 10 and result["total"] == 10
        assert result["truncated"] is True and result["nextOffset"] == len(result["items"])
        rest = await call(client, "get_stacks", maxFrames=200, offset=result["nextOffset"])
        assert rest["items"][0]["osThreadId"] == result["nextOffset"]


@pytest.mark.parametrize(
    "arguments", [{"max": 0}, {"max": 1001}, {"offset": -1}, {"maxFrames": 0}, {"maxFrames": 1001}]
)
async def test_out_of_range_arguments_are_refused_before_anything_is_read(client, py_spy, arguments):
    await call(client, "attach", pid=7)
    reads = len(py_spy.calls)
    assert "must be" in await error(client, "get_stacks", **arguments)
    assert len(py_spy.calls) == reads


async def test_without_a_session_the_error_says_how_to_open_one(client):
    assert "attach(pid)" in await error(client, "get_stacks")
    assert "No session is open" in await error(client, "session_status", sessionId="s9")


async def test_with_several_sessions_there_is_no_default_among_them(proc_root, client):
    add_process(proc_root, 12, start=6000)
    await call(client, "attach", pid=7)
    await call(client, "attach", pid=12)
    message = await error(client, "get_stacks")
    assert "pass sessionId" in message and "s1 (pid 7)" in message and "s2 (pid 12)" in message
    assert (await call(client, "session_status", sessionId="s2"))["pid"] == 12
    assert "s1 (pid 7)" in await error(client, "get_stacks", sessionId="nope")


async def test_a_process_that_exits_leaves_an_exited_session(proc_root, client, py_spy):
    await call(client, "attach", pid=7)
    (proc_root / "7" / "stat").unlink()
    reads = len(py_spy.calls)
    assert "has exited" in await error(client, "get_stacks")
    status = await call(client, "session_status")
    assert status["state"] == "Exited"
    assert len(py_spy.calls) == reads  # nothing is read from a pid that may be someone else's
    assert (await call(client, "list_sessions"))[0]["state"] == "Exited"


async def test_a_reused_pid_is_a_different_process(proc_root, client):
    first = await call(client, "attach", pid=7)
    stat = proc_root / "7" / "stat"
    stat.write_text(stat.read_text(encoding="utf-8").replace(" 5000 ", " 9000 "), encoding="utf-8")
    assert "has exited" in await error(client, "get_stacks", sessionId=first["sessionId"])
    second = await call(client, "attach", pid=7)
    assert second["sessionId"] != first["sessionId"]
    assert (await call(client, "session_status", sessionId="s1"))["state"] == "Exited"
    assert (await call(client, "get_stacks", sessionId=second["sessionId"]))["total"] == 3


async def test_closing_forgets_the_session_and_never_ends_the_process(client):
    await call(client, "attach", pid=7)
    assert "never ends a process" in await error(client, "close_session", terminate=True)
    assert "never ends a process" in await error(client, "close_session", terminate=False)
    assert len(await call(client, "list_sessions")) == 1
    result = await client.call_tool("close_session", {})
    assert result.content[0].text == "closed"
    assert await call(client, "list_sessions") == []
    # Ids are not reused, so a stale id can never name a new session.
    assert (await call(client, "attach", pid=7))["sessionId"] == "s2"


async def test_an_unforeseen_error_is_reported_with_its_type_and_logged(client, py_spy, caplog):
    await call(client, "attach", pid=7)
    py_spy.script = [KeyError("boom")]
    message = await error(client, "get_stacks")
    assert "Unexpected KeyError" in message
    assert "boom" not in message  # the exception's text may come from the target
    assert "unexpected error in get_stacks" in caplog.text


async def test_tasks_are_read_on_a_314_target_and_paged(client, py_spy, task_helper):
    py_spy.text = "Python v3.14.10 (/usr/local/bin/python3.14)\n"
    session = await call(client, "attach", pid=7)
    assert session["capabilities"]["tasks"] == {"available": True}
    assert task_helper.calls == [(7, 5000, "count")]  # tried at attach, bound to the start time
    result = await call(client, "list_tasks", max=2)
    assert task_helper.calls[-1] == (7, 5000, "tasks")
    assert (result["total"], result["truncated"], result["nextOffset"]) == (3, True, 2)
    assert result["items"][1] == {
        "taskId": "0x7d0",
        "name": "gatherer",
        "osThreadId": 11,
        "coroutineStack": [{"function": "gatherer", "file": "/srv/app.py", "line": 3}],
        "awaitedBy": ["0x3e8"],
    }
    assert result["readAt"].endswith("Z")


async def test_tasks_on_an_older_target_are_refused_with_the_version(client, task_helper):
    await call(client, "attach", pid=7)
    assert "this target runs 3.12.8" in await error(client, "list_tasks")
    assert task_helper.calls == []


async def test_list_tasks_checks_its_range_and_the_session(client):
    assert "attach(pid)" in await error(client, "list_tasks")
    await call(client, "attach", pid=7)
    assert "must be" in await error(client, "list_tasks", max=0)


# A service at the moment it is diagnosed, as the reader returns it: requests waiting on one
# queue, two tasks deadlocked on each other's locks, and a few one-off tasks.
QUEUE = [["Queue.get", "/usr/lib/asyncio/queues.py", 186]] + [["level", "/srv/app.py", 5]] * 3
LOCK = [
    ["Lock.acquire", "/usr/lib/asyncio/locks.py", 113],
    ["_ContextManagerMixin.__aenter__", "/usr/lib/asyncio/locks.py", 14],
    ["holder", "/srv/app.py", 13],
]
SERVICE_ROWS = (
    [[11, 1000, "Task-1", [["main", "/srv/app.py", 30]], []]]
    + [[11, 9000 - i, f"request-{i}", QUEUE, [1000]] for i in range(7)]
    + [[11, 5000, "lock-B", LOCK, [1000]], [11, 4000, "lock-A", LOCK, [1000]]]
    + [
        [
            11,
            6000,
            "sleeper",
            [["sleep", "/usr/lib/asyncio/tasks.py", 702], ["sleeper", "/srv/app.py", 20]],
            [1000],
        ]
    ]
)


@pytest.fixture
async def service(client, py_spy, task_helper):
    py_spy.text = "Python v3.14.11 (/usr/local/bin/python3.14)\n"
    task_helper.rows = SERVICE_ROWS
    await call(client, "attach", pid=7)
    return client


async def test_without_the_new_parameters_list_tasks_returns_what_it_always_did(service):
    result = await call(service, "list_tasks")
    assert set(result) == {"items", "total", "truncated", "readAt"}
    assert len(result["items"]) == result["total"] == 11


async def test_grouped_tasks_are_counted_over_the_whole_read_largest_group_first(service):
    result = await call(service, "list_tasks", groupBy="stack")
    assert [group["count"] for group in result["items"]] == [7, 2, 1, 1]
    assert (result["total"], result["truncated"]) == (4, False)
    assert (result["tasksRead"], result["tasksInPage"]) == (11, 11)
    assert "tasksMatched" not in result  # no filter
    requests, locks = result["items"][:2]
    assert requests["coroutineStack"][0] == {
        "function": "Queue.get",
        "file": "/usr/lib/asyncio/queues.py",
        "line": 186,
    }
    # Samples: the lowest task ids, at most five, with their names.
    assert requests["samples"] == [{"taskId": hex(9000 - i), "name": f"request-{i}"} for i in (6, 5, 4, 3, 2)]
    # The deadlocked pair is one group: the same stack is not the same wait.
    assert locks["samples"] == [{"taskId": "0xfa0", "name": "lock-A"}, {"taskId": "0x1388", "name": "lock-B"}]
    # Ties (1 and 1) are ordered by the stack, not by the order of the reader.
    assert [group["coroutineStack"][0]["function"] for group in result["items"][2:]] == ["main", "sleep"]


async def test_the_function_filter_keeps_the_tasks_with_a_frame_of_that_function(service):
    alone = await call(service, "list_tasks", function="holder")
    assert [task["name"] for task in alone["items"]] == ["lock-B", "lock-A"]  # tasks, in the reader's order
    assert (alone["total"], alone["tasksRead"], alone["tasksMatched"]) == (2, 11, 2)
    # The last part of a listed name matches too; part of a word does not.
    assert (await call(service, "list_tasks", function="acquire"))["tasksMatched"] == 2
    assert (await call(service, "list_tasks", function="Lock.acquire"))["tasksMatched"] == 2
    assert (await call(service, "list_tasks", function="quire"))["items"] == []
    # Filter, then group: the counts are of the matching tasks.
    grouped = await call(service, "list_tasks", function="level", groupBy="stack")
    assert [group["count"] for group in grouped["items"]] == [7]
    assert (grouped["tasksRead"], grouped["tasksMatched"], grouped["tasksInPage"]) == (11, 7, 7)
    # An awaitedBy can name a task the filter left out (main, here).
    assert alone["items"][0]["awaitedBy"] == ["0x3e8"]


async def test_a_page_of_groups_says_how_much_of_the_read_it_covers(service, task_helper):
    first = await call(service, "list_tasks", groupBy="stack", max=1)
    assert [group["count"] for group in first["items"]] == [7]
    assert (first["total"], first["truncated"], first["nextOffset"]) == (4, True, 1)
    assert (first["tasksRead"], first["tasksInPage"]) == (11, 7)
    rest = await call(service, "list_tasks", groupBy="stack", offset=1)
    assert [group["count"] for group in rest["items"]] == [2, 1, 1]
    assert (rest["truncated"], rest["tasksInPage"]) == (False, 4)
    # With the filter alone, max and offset count the matching tasks.
    page = await call(service, "list_tasks", function="level", max=3, offset=3)
    assert ([t["name"] for t in page["items"]], page["nextOffset"]) == (
        ["request-3", "request-4", "request-5"],
        6,
    )


async def test_groups_are_cut_whole_at_the_result_limit_and_the_page_says_so(client, py_spy, task_helper):
    py_spy.text = "Python v3.14.11 (/usr/local/bin/python3.14)\n"
    # 400 distinct stacks of 50 long frames each: about 1 MiB of groups.
    long = "/srv/" + "x" * 280
    task_helper.rows = [
        [11, 1000 + i, None, [[f"f{i}", long, n + 1] for n in range(50)], []] for i in range(400)
    ]
    await call(client, "attach", pid=7)
    result = await client.call_tool("list_tasks", {"groupBy": "stack"})
    assert len(result.content[0].text.encode()) <= RESULT_LIMIT_BYTES
    found = json.loads(result.content[0].text)
    kept = len(found["items"])
    assert 0 < kept < 400
    assert (found["total"], found["truncated"], found["nextOffset"]) == (400, True, kept)
    assert (found["tasksRead"], found["tasksInPage"]) == (400, kept)
    assert all(len(group["coroutineStack"]) == 50 for group in found["items"])
    assert "samples" in found["items"][-1]  # the last group is whole


async def test_list_tasks_refuses_an_unknown_grouping_and_an_empty_function(service):
    assert "stack" in await error(service, "list_tasks", groupBy="name")
    assert "function must be" in await error(service, "list_tasks", function="")
