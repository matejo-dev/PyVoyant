"""The playbook an agent reads: sent as the MCP server instructions and by get_instructions."""

OBSERVE = """\
PyVoyant (observe profile): diagnose a RUNNING Python process without stopping it.

This profile never suspends the target and never runs code you supply in it.
Installing a line probe runs briefly on the target's main thread.
Linux: the server has to see the target's processes (same PID namespace).
Windows: only processes of the server's own user. A venv's python.exe starts the
interpreter as a child process: attach to the child (isPython), not to it.

TYPICAL LOOP
1. list_processes -> pick the pid. attach(pid) -> a session and its `capabilities`:
   read them first, they say what works on this target and why not.
2. get_stacks -> every thread's Python stack, innermost frame first. Works on a
   process that is completely stuck (deadlock, blocked call). Add locals=true to see
   arguments and local variables of each frame.
   list_tasks (CPython 3.14+) -> every asyncio task of the main thread's event loop,
   its coroutines and who waits for it (loops on other threads are not seen). With
   the loop blocked it still answers; get_stacks then shows, on the loop's thread
   (same osThreadId), the coroutine that blocks it. Hundreds of tasks: groupBy="stack"
   gives one item per distinct coroutineStack, with count and samples; function=<name>
   keeps the tasks with a frame of that function. One group can wait on different
   things (two locks), and a group has no id across reads.
3. Not stuck but wrong (CPython 3.14+, `probes` capability): set_probe(file,
   content=<source text of the line>) captures locals and stack just BEFORE that line
   runs, at most once per intervalMs, until maxCaptures or expiresAt. Then
   get_captures(timeoutMs=...) waits for them; pass nextSeq as the next afterSeq.
   remove_probe when you have enough, or let it end on its own.
4. close_session when done: it removes the probes. Closing never ends the process.

GOTCHAS
- Each get_stacks call is a NEW read of a process that keeps running (`readAt`).
  A thread that is running can be seen mid-change; a blocked thread is stable.
- A read shows where a thread or task is at readAt, not for how long. The same frames
  in two reads may mean it is still waiting; they do not show that nothing happened in
  between: it can have moved on and come back. Report what was read, and say what you
  infer from it.
- awaitedBy says who waits for a task, not what the task waits for. A wait for a lock,
  a queue, a socket or a sleep has no edge: only the task's innermost coroutineStack
  frame shows it, and who holds a lock is not read. Two tasks deadlocked on each
  other's locks look like any two tasks waiting for a lock.
- No captures means no capture was returned, not that the line did not run. Look at
  list_probes first: a Pending probe is not installed; an Armed one captures at most
  once per intervalMs, in this process only, until maxCaptures or expiresAt, and is
  silent once its code was reloaded. `dropped` counts captures taken and gone.
- Values in get_stacks are text rendered from memory: numbers, bool, None and str by
  value, dict/list/tuple as one string, any other object as `<Type at 0x...>`. Names that
  look like secrets (password, token, ...) are replaced by "<redacted>"; that is
  best-effort, by name only.
- `idle` is absent when the reader cannot tell (CPython 3.9): read the
  frames instead. `isPython` is absent when this server may not inspect a process.
- With several sessions open, pass sessionId: there is no default among them.
- One session is one process. A server with worker processes needs one attach each.
- A failed call returns an error result whose text says what to do next.
- A probe is installed by the target's MAIN thread the next time it runs Python:
  set_probe returns Pending if that thread is blocked or idle (an asyncio server with
  no traffic and no timers, a gunicorn or Celery worker waiting for work): it installs
  on the next request or task. Use get_stacks on a process that is stuck instead.
- file is the path as the TARGET loaded it, or a suffix of whole path components
  (get_stacks shows the paths). Prefer content to line: it survives line drift.
  A wrong file or line ends the probe as Failed, with the candidates in `error`.
- Probes take no condition and no expression. Captured values are rendered without
  calling the target's code: exact built-in types, Decimal and the datetime types by
  value, other objects as their type and stored attributes, with what they hold if
  they extend a built-in container (defaultdict, named tuples); redacted by name like
  get_stacks.
- At most 8 probes at a time and 10 installs a minute per target.
"""

DEBUG = """\
PyVoyant (debug profile): debug a Python program with breakpoints, stepping and evaluation.

This profile CAN pause the target and RUN CODE in it (evaluate, conditions, log messages;
showing a value calls its __repr__ and property getters, an exception its __str__). It is
meant for local and development use.
Linux and Windows; the target needs CPython 3.10 or later (debugpy's own requirement).
The observe tools (get_stacks, list_tasks, ...) are here too.

TYPICAL LOOP
1. debug_launch(program=... or module=..., stopAtEntry=true) or debug_test(target=<pytest
   node id>): a session stopped before its first line. Without stopAtEntry a short program
   can finish before the first breakpoint is set. A running process: list_processes, then
   debug_attach(pid); it must run as this server's user, in its container (attach(pid)
   first: capabilities.debugger says why not).
2. set_breakpoint(file, content=<source text of the line>): prefer content over line, it
   survives miscounts. set_function_breakpoint(functionName) stops in every function with that
   bare name. set_exception_breakpoints(["uncaught"]) stops where an error escapes.
3. continue: BLOCKS until the next stop, the exit or timeoutMs, and returns where it
   stopped. So do step_over / step_into / step_out. No separate wait after them.
4. At a stop: get_callstack -> get_scopes(frameId) -> get_variables(variablesReference).
   Expand a variable with its own variablesReference. Prefer get_variables to evaluate:
   get_variables runs only the target's __repr__ and getters, evaluate RUNS any code you write.
5. get_output for the program's stdout/stderr and exit code. close_session when done: it
   kills a process this server launched and only detaches from one it attached to
   (terminate=true ends that one too). restart_debugging runs a launched program again
   with the same breakpoints.

GOTCHAS
- Frame ids and variable references are valid only until the target resumes: after
  continue or a step, call get_callstack again.
- threadId is the debugger's id (from a stop or get_threads), not get_stacks' osThreadId.
- continue resumes every thread. pause is best-effort; the stop it causes is reported by
  wait_for_any_stop, as is any stop that happens while no continue/step was waiting.
- get_variables shows only the first items of a large collection (100 of a list): evaluate
  a slice for more, list(d)[500:] for a dict or a set. Values are the debugger's
  rendering and are NOT redacted.
- With several sessions, an omitted sessionId means the session that stopped most
  recently; pass it to be sure.
- get_stacks and list_tasks work stopped or running, not once the process exited. Line probes
  (set_probe, CPython 3.14+) work too, but are neither set nor removed while the session
  is stopped: continue first. debug_attach and set_probe each wait until the other's
  script has run in the target: the error says which, and what to wait for.
- The "raised" exception filter also stops inside the standard library, often: turn it
  on close to the code in question. A condition that cannot run never stops, silently.
- A request the debugger does not answer within 30 s (an evaluate that never returns)
  closes the debugger: the session becomes Faulted, and a launched program ends.
- A failed call returns an error result whose text says what to do next.
"""
