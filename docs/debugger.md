# Debug a session with LLDB

The session worker binds the debugger to its current Debug process using the
launch PID, expected executable and process start time. The debugger uses
[Xcode's lldb-dap](https://lldb.llvm.org/use/lldbdap.html) over stdio on the Mac.
The worker owns app launch and cleanup. For an iOS simulator launch with
`simctl --wait-for-debugger`, pass `waitForDebugger: true` with the normal
`attach` operation after the worker obtains the PID. LLDB attaches to that PID
and installs the initial breakpoints before resuming. Use `stopOnEntry: true`
to inspect the initial stop.

A breakpoint or a suspended app still counts as a live process. After an
exception, detach LLDB to let the simulator finish handling the fault. The
worker checks for exit even while macOS retains the terminated process in
the process table. A matching crash report yields `APP_CRASHED`. An exit
without a matching report yields `APP_EXITED`. The timeline retains the
[original stop and the events preceding it](timeline.md).

## CLI and MCP

```sh
bin/apploop --json session start --path MyApp.xcodeproj --scheme MyApp \
  --debug --breakpoints '[{"path":"MyApp/Home.swift","line":42}]'
bin/apploop --json session debug "$SID" status
bin/apploop --json session debug "$SID" stack --params "{\"stopId\":\"$STOP\"}"
bin/apploop --json session debug "$SID" continue --params "{\"stopId\":\"$STOP\"}"
bin/apploop --json session debug "$SID" detach
```

Use `--stop-on-entry` with `--debug` to inspect initial execution. To debug an
already running session, call `session debug "$SID" attach`. The worker alone
sets `waitForDebugger`. The MCP tool `apploop_session_debug` requires a unique
`requestId` on each mutation. Omit it for reads. The CLI supplies one for writes.
Read the last snapshot via `session stream "$SID" snapshot`. A debugger stop
suspends liveness deadlines. Session expiry and evidence age still advance.
After continuing, the SDK connection that was present at the stop gets up to
60 seconds from resume before idle timeout while it waits for main-thread
progress. Its status remains stale with reason `resuming` until a heartbeat
shows that the main thread has advanced. A closed socket or protocol error
still ends the connection immediately.

Check `debugger.firstStackMs` for the time to a bounded stack summary after
LLDB reported a stop. Initial attach and symbol loading are timed separately.

## Operations

| Operation | Parameters | Result alongside debugger status |
| --- | --- | --- |
| `attach` | Optional `breakpoints`, `stopOnEntry` | Configured breakpoints |
| `breakpoints` | Omit `breakpoints` to query. Supply a list to replace all entries, or an empty list to clear them | Breakpoints with verification state |
| `pause` | None | The resulting stop, if the process is still alive |
| `continue`, `stepIn`, `stepOut`, `next` | `stopId` and optional `threadId` | Current state |
| `threads` | `stopId` | Thread IDs |
| `stack` | `stopId`, optional `threadId`, `startFrame` and `levels` | Frames and available project-relative source locations |
| `scopes` | `stopId` and a `frameId` returned by `stack` | Local and argument scopes |
| `variables` | `stopId`, a `variablesReference` returned by `scopes`, and optional `start` and `count` | Local variable names, types and scalar values |
| `detach`, `status` | None | Current state |

A breakpoint uses either `{"path":"Sources/Score.swift","line":42}` or
`{"symbol":"Score.recordLesson()"}`. Source paths must resolve to files in the
bound project. Paths in results are project-relative. Line numbers start at
one. A project can configure up to 32 breakpoints.

A stop event issues a new opaque `stopId`. The same stop ID must accompany
thread, stack, scope, variable and resume requests. Resuming invalidates the
stop and all of its frame and variable references. Use the next stop event
before inspecting again. An exception stop has state `stopped`. The `exited` state records process termination. Detach requests that LLDB release
and resume the target.

The remotely callable operations expose direct locals and arguments. They
show booleans, bounded decimal integers and finite decimal floating-point
values for recognized scalar types. Strings, pointers, aggregates and
privacy-related variable names produce `<redacted>`. Debug adapter output,
native command output, expressions and register/global scopes are outside this
interface. The worker's separate, authorized local native-command entry point
offers thread, frame, image, breakpoint, disassembly and register inspection.

### One-shot terminal inspection

Run `bin/apploop session lldb "$SID" --allow-native-command` in an interactive
terminal. Choose one of the displayed inspection commands. An optional
`--allow-expression` switches to a single LLDB expression that may run code
inside the disposable test process. Only type an expression you have reviewed.
Confirm the specific stop shown in the terminal. A resumed process or changed
stop invalidates the request. Never pass expression contents on the command
line, in a remote client, or through a card.

The expression and its result remain out of timeline records and request
receipts. The operation category and stop ID are recorded, and the debug
session cannot supply clean review evidence. Use a fresh process for acceptance.
CLI expression entry is absent from MCP, Studio and CI. There is no general
remote command or shell interpreter.

## Local verification

Run the module tests and the native check from the repository root with
Python 3.9 or newer on a Mac with Xcode.

```sh
python3 -m unittest discover -s tests -p test_debugger.py
python3 -m integration.debugger.check_native
```

The native check compiles and ad hoc signs a temporary Debug fixture, controls
its own child process and exercises source and symbol breakpoints, native
stepping, redacted locals, startup resume, pause, detach and an abort followed
by process exit.
