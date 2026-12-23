"""A stand-in for debugpy's adapter that misbehaves on purpose, to reach the failure paths.

It speaks the Debug Adapter Protocol over stdin and stdout, as the real adapter does, and
does what the PYV_FAKE_ADAPTER environment variable names. Every other test drives the
real adapter; this one exists for what a healthy debugpy rarely does.
"""

import contextlib
import json
import os
import socket
import subprocess
import sys
import threading
import time

SCENARIO = os.environ.get("PYV_FAKE_ADAPTER", "")
# The pid the debugger says it runs in (pydevdSystemInfo); none: the request is answered
# without one, and the process debugpy started stands.
RUNS_IN = []
_seq = [0]
_lock = threading.Lock()


def send(message):
    with _lock:
        _seq[0] += 1
        message["seq"] = _seq[0]
        body = json.dumps(message).encode("utf-8")
        sys.stdout.buffer.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
        sys.stdout.buffer.flush()


def report_a_stranger():
    """A "child process" that is no child of the debuggee (this adapter itself), offered on
    a port that does answer: the server must not even connect."""
    listener = socket.create_server(("127.0.0.1", 0))

    def accept():
        listener.accept()
        event("output", {"category": "stdout", "output": "the server connected for the stranger\n"})

    threading.Thread(target=accept, daemon=True).start()
    configuration = {
        "subProcessId": os.getpid(),
        "connect": {"host": "127.0.0.1", "port": listener.getsockname()[1]},
    }
    send({"type": "request", "command": "startDebugging", "arguments": {"configuration": configuration}})


def event(name, body=None):
    send({"type": "event", "event": name, "body": body or {}})


def respond(request, body=None, error=None):
    message = {"type": "response", "request_seq": request["seq"], "command": request["command"]}
    if error is None:
        message.update(success=True, body=body or {})
    else:
        message.update(success=False, message=error)
    send(message)


def receive():
    length = None
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            sys.exit(0)
        if line in (b"\r\n", b"\n"):
            break
        name, _, value = line.decode("ascii").partition(":")
        if name.strip().lower() == "content-length":
            length = int(value)
    return json.loads(sys.stdin.buffer.read(length))


def start(request):
    """launch or attach: answered later, after configurationDone, as debugpy does."""
    if SCENARIO == "refuses":
        respond(request, error="cannot start this")
    elif SCENARIO == "unconfigured":
        respond(request)
    elif SCENARIO.startswith("inject:"):
        # As debugpy 1.8.22 reports it: a header, then what its injector printed.
        event("output", {"category": "stderr", "output": "Attach to PID failed.\n\n"})
        event("output", {"category": "stderr", "output": SCENARIO.partition(":")[2] + "\n"})
    elif SCENARIO == "attach-gives-up":
        time.sleep(1)  # the target's main thread never runs the injected code
        respond(request, error="Timed out waiting for debug server to connect.")
    else:
        if SCENARIO.startswith("attach-late"):
            time.sleep(float(SCENARIO.rpartition(":")[2]))  # until the target runs Python
        send({"type": "request", "command": "runInTerminal", "arguments": {}})
        event("initialized")
    return request


def configured(request, started, debuggee):
    respond(request)
    if started["command"] == "attach":
        respond(started)
    elif SCENARIO == "fails-late":
        respond(started, error="the launcher went away")
    elif SCENARIO != "never-starts":
        # Reported only once it runs Python, as debugpy does (its own code runs in the
        # debuggee before it reports it): read any earlier, the process may still be in
        # the middle of its exec and not look like Python yet.
        program = "print('up', flush=True); import time; time.sleep(60)"
        if SCENARIO == "runs-in-child":
            # The started program runs the interpreter as its child, as a wrapper script
            # without exec does; the child says its pid once it runs Python.
            child = "import os, time; print(os.getpid(), flush=True); time.sleep(60)"
            program = f"import subprocess, sys; subprocess.run([sys.executable, '-I', '-S', '-c', {child!r}])"
        process = subprocess.Popen([sys.executable, "-I", "-S", "-c", program], stdout=subprocess.PIPE)
        said = process.stdout.readline()
        debuggee.append(process)
        if SCENARIO == "runs-in-child":
            RUNS_IN.append(int(said))
        elif SCENARIO == "runs-elsewhere":
            # A pid as seen in another pid namespace: here it names an unrelated process,
            # this adapter. (Not the server: taken for the program, closing would end it.)
            RUNS_IN.append(os.getpid())
        if SCENARIO == "children":  # two child processes the server cannot reach
            for configuration in ({}, {"subProcessId": 1, "connect": {"host": "127.0.0.1", "port": 1}}):
                send(
                    {
                        "type": "request",
                        "command": "startDebugging",
                        "arguments": {"configuration": configuration},
                    }
                )
        event("process", {"systemProcessId": debuggee[0].pid})
        respond(started)
        if SCENARIO != "no-entry":
            event("stopped", {"reason": "exception", "threadId": 1})


def main(debuggee):
    if SCENARIO == "dies":
        sys.exit(1)
    started = None
    running = False
    while True:
        request = receive()
        if request.get("type") != "request":
            continue  # the server's answer to a request of the adapter's
        command = request["command"]
        arguments = request.get("arguments") or {}
        if command == "initialize":
            respond(request)
        elif SCENARIO == "attach-drops" and command == "threads":
            return  # the adapter goes away while the target it attached to runs on
        elif SCENARIO == "silent":
            continue
        elif command in ("launch", "attach"):
            started = start(request)
        elif command == "configurationDone":
            configured(request, started, debuggee)
        elif command == "stackTrace":
            frames = [] if arguments.get("levels") == 1 else [{"id": "odd"}, {"id": 7, "name": "f"}]
            respond(request, {"stackFrames": frames})
        elif command == "threads" and running:
            running = False
            respond(request, {"threads": []})
            event("stopped", {"reason": "pause"})  # without a thread
        elif command == "threads":
            event("breakpoint", {"breakpoint": {"id": 50, "verified": False, "line": 2}})
            respond(request, {"threads": [{"id": 1, "name": "MainThread"}]})
        elif command == "setBreakpoints":
            respond(request, {"breakpoints": [{"id": 50, "verified": True, "line": 1}]})
        elif command == "setFunctionBreakpoints":
            respond(request, error="no functions here")
        elif command == "exceptionInfo":
            if SCENARIO == "runs-on":  # as for "scopes" below
                event("continued", {"threadId": 1})
            respond(request, {"exceptionId": "Boom", "description": "it broke"})
        elif command == "continue":
            respond(request, error="cannot continue now")
        elif command == "scopes":
            # The target runs again before the answer comes: sent the other way round, the
            # event could reach the server after the answer was already returned.
            running = True
            event("continued", {"threadId": 1})
            respond(request, {"scopes": []})
        elif command == "evaluate":
            for process in debuggee:  # a launched one ends, and the adapter does not say so
                process.kill()
                process.wait()
            respond(request, {"result": "1"})
        elif command == "pydevdSystemInfo":
            respond(request, {"process": {"pid": RUNS_IN[0]}} if RUNS_IN else {})
        elif command == "stepIn":
            return  # the adapter goes away
        elif command == "setExceptionBreakpoints" and SCENARIO == "stranger":
            respond(request)
            report_a_stranger()  # once the session is bound, as a real child would come
        else:
            respond(request)


DEBUGGEE = []
try:
    main(DEBUGGEE)
finally:
    for process in DEBUGGEE:
        process.kill()
        process.wait()
    if SCENARIO == "runs-in-child" and RUNS_IN:
        with contextlib.suppress(OSError):
            os.kill(RUNS_IN[0], 9)
