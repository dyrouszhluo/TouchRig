# Device Lease Pool (P4)

`apploop/pool.py` provides a SQLite-backed, project-scoped exclusive lease pool with TTLs, heartbeats, strictly increasing fencing tokens, and idempotent acquisition.

## Storage & Schema

State is stored in `<home>/pool.sqlite3` (WAL mode, `BEGIN IMMEDIATE` transactions, `foreign_keys=ON`). Each project's private `home` directory has an isolated pool. A short-lived file lock on `.pool-init.lock` serializes the initial SQLite journal-mode check and WAL transition across workers. The schema and lease operations run within the same immediate transaction.

```sql
CREATE TABLE pool_meta (
    key TEXT PRIMARY KEY,
    value INTEGER NOT NULL
); -- stores 'fencing_seq'

CREATE TABLE leases (
    lease_id TEXT PRIMARY KEY,
    lease_token TEXT NOT NULL,
    job_id TEXT NOT NULL,
    request_id TEXT UNIQUE,
    resources_json TEXT NOT NULL,
    fencing_token INTEGER NOT NULL UNIQUE,
    ttl REAL NOT NULL,
    acquired_at REAL NOT NULL,
    heartbeat_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active', 'released', 'expired'))
);

CREATE TABLE resource_locks (
    resource TEXT PRIMARY KEY,
    lease_id TEXT NOT NULL REFERENCES leases(lease_id),
    fencing_token INTEGER NOT NULL,
    expires_at REAL NOT NULL
);
```

- `resource_locks.resource` is a `PRIMARY KEY`, guaranteeing mutual exclusion at the database level under concurrent contention.
- Expired leases (`expires_at <= now`) are reclaimed automatically on any pool operation, including after process crashes or restarts.

## Tools

| Tool | Required Args | Optional Args | Notes |
|---|---|---|---|
| `apploop_pool_list` | — | `resources`, `includeExpired` | Lists availability for active locks and any supplied `resources` (including never-leased IDs). Never returns `leaseToken`. |
| `apploop_pool_acquire` | `resources`, `jobId` | `requestId`, `ttl` (default `120`) | All-or-nothing exclusive acquire. Returns `leaseId`, `leaseToken`, `fencingToken`, and `replayed`. |
| `apploop_pool_heartbeat` | `leaseId`, `leaseToken` | `ttl` | Extends an active lease after constant-time `leaseToken` verification. |
| `apploop_pool_release` | `leaseId`, `leaseToken` | — | Releases an active lease (idempotent). Expired leases return `released: false, status: "expired"` without affecting a new owner. |

### Error Codes

- `INVALID_ARGUMENTS` / `UNKNOWN_TOOL` (exit `2`): Invalid safe identifier, schema mismatch, or out-of-range TTL.
- `POOL_BUSY` / `POOL_UNAVAILABLE` (exit `3`): One or more requested resources are currently leased (`PoolContentionFault`), or SQLite storage is unavailable.
- `REQUEST_CONFLICT` / `LEASE_NOT_FOUND` / `LEASE_TOKEN_MISMATCH` / `LEASE_EXPIRED` / `LEASE_RELEASED` (exit `4`): Idempotency conflict or invalid/stale lease operation.

## Python API

```python
from pathlib import Path
from apploop.pool import PoolContentionFault, leased

try:
    with leased(home, ["sim-iphone-16"], job_id="ci-run-42", ttl=120) as lease:
        if lease.valid():
            token = lease.fencing_token
            ...
except PoolContentionFault as err:
    busy = err.busy_resources
```

`leased(...)` spawns a daemon heartbeat thread (default interval `max(0.05, ttl / 3)`), exposes `lease.valid() -> bool`, and always releases on exit.

## Known Limits

- Lease expiry uses wall-clock UTC epoch seconds (`time.time()`) so TTLs survive process restarts; large backward host clock jumps can extend an active lease until the clock catches up.
- Contention is fail-fast (`POOL_BUSY`, exit `3`); callers that want queuing or backoff should retry with a fresh or idempotent `requestId`.
