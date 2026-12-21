# SSH loopback check

On macOS, with uv installed, run from the repository root:

```sh
uv run --no-project --with asyncssh python integration/mac_runner/check_ssh.py
```

AsyncSSH is a test-only dependency. The check creates disposable keys, homes and
a Git repository, and starts an SSH server on an ephemeral port bound to
127.0.0.1. The server accepts only the generated client key and the fixed
`apploop runner-receive` command, which invokes the real receiver.

The check submits `offline-check` through AppLoop's SSH transport, verifies
replay, five assertions and workspace cleanup, then replaces the pinned host
key and verifies the connection is rejected. Successful output is a JSON object
with `"ok": true`. Temporary files and the listener are removed on exit.

This exercises loopback SSH transport. A separate Mac and its device tooling
are required to check a deployed runner.
