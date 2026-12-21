"""SQLite-backed independent scheduler and device lease pool (P4)."""

from __future__ import annotations

from contextlib import contextmanager
import hmac
import json
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple
import uuid

from .extension_api import Fault, tool
from .session_protocol import SessionError, lease

POOL_DB_NAME = "pool.sqlite3"
DEFAULT_TTL = 120
MIN_TTL = 1
MAX_TTL = 86400
MAX_RESOURCES_PER_LEASE = 64

_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_LEASE_ID_RE = re.compile(r"^[a-f0-9]{32}$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")

_NONEMPTY_STR = {"type": "string", "minLength": 1, "maxLength": 128}
_RESOURCE_ARRAY = {
    "type": "array",
    "items": _NONEMPTY_STR,
    "minItems": 1,
    "maxItems": MAX_RESOURCES_PER_LEASE,
}

TOOLS: List[Dict[str, Any]] = [
    tool(
        "pool_list",
        "List active device leases and resource availability for the project pool.",
        {
            "resources": {
                "type": "array",
                "items": _NONEMPTY_STR,
                "maxItems": MAX_RESOURCES_PER_LEASE,
                "description": "Optional list of resource IDs to include in availability output even if never leased.",
            },
            "includeExpired": {
                "type": "boolean",
                "default": False,
                "description": "Include expired and released leases in the leases list.",
            },
        },
    ),
    tool(
        "pool_acquire",
        "Atomically acquire exclusive leases for one or more opaque resource IDs.",
        {
            "resources": {
                **_RESOURCE_ARRAY,
                "description": "List of safe opaque resource IDs to lease exclusively.",
            },
            "jobId": {
                **_NONEMPTY_STR,
                "description": "Safe owner job identifier.",
            },
            "requestId": {
                **_NONEMPTY_STR,
                "description": "Optional idempotency key for safe replay detection.",
            },
            "ttl": {
                "type": "integer",
                "minimum": MIN_TTL,
                "maximum": MAX_TTL,
                "default": DEFAULT_TTL,
                "description": "Lease time-to-live in seconds.",
            },
        },
        required=("resources", "jobId"),
    ),
    tool(
        "pool_heartbeat",
        "Extend an active lease using its leaseId and secret leaseToken.",
        {
            "leaseId": {
                **_NONEMPTY_STR,
                "description": "Lease identifier returned by pool_acquire.",
            },
            "leaseToken": {
                **_NONEMPTY_STR,
                "description": "Secret lease token returned by pool_acquire.",
            },
            "ttl": {
                "type": "integer",
                "minimum": MIN_TTL,
                "maximum": MAX_TTL,
                "description": "Optional new TTL in seconds; defaults to the lease's current TTL.",
            },
        },
        required=("leaseId", "leaseToken"),
    ),
    tool(
        "pool_release",
        "Release an active lease using its leaseId and secret leaseToken.",
        {
            "leaseId": {
                **_NONEMPTY_STR,
                "description": "Lease identifier returned by pool_acquire.",
            },
            "leaseToken": {
                **_NONEMPTY_STR,
                "description": "Secret lease token returned by pool_acquire.",
            },
        },
        required=("leaseId", "leaseToken"),
    ),
]


class PoolContentionFault(Fault):
    """Typed fault raised when one or more requested resources are already leased."""

    def __init__(
        self,
        busy_resources: Sequence[str],
        message: Optional[str] = None,
    ) -> None:
        self.busy_resources: Tuple[str, ...] = tuple(sorted(set(busy_resources)))
        msg = message or (
            "Requested resources are currently leased: "
            + ", ".join(self.busy_resources)
            + "."
        )
        super().__init__("POOL_BUSY", msg, 3)


def _validate_safe_name(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _SAFE_NAME.fullmatch(value):
        raise Fault("INVALID_ARGUMENTS", f"Invalid {field}: must be a safe identifier.", 2)
    return value


def _validate_resources(
    value: Any,
    *,
    allow_empty: bool = False,
) -> List[str]:
    if not isinstance(value, list):
        raise Fault("INVALID_ARGUMENTS", "resources must be a list of safe resource IDs.", 2)
    if not allow_empty and len(value) == 0:
        raise Fault("INVALID_ARGUMENTS", "resources must contain at least one resource ID.", 2)
    if len(value) > MAX_RESOURCES_PER_LEASE:
        raise Fault(
            "INVALID_ARGUMENTS",
            f"resources exceeds maximum of {MAX_RESOURCES_PER_LEASE} items.",
            2,
        )
    seen = set()
    cleaned: List[str] = []
    for item in value:
        name = _validate_safe_name(item, "resource")
        if name not in seen:
            seen.add(name)
            cleaned.append(name)
    cleaned.sort()
    return cleaned


def _validate_ttl(value: Any, *, default: Optional[float] = DEFAULT_TTL) -> float:
    if value is None:
        if default is None:
            raise Fault("INVALID_ARGUMENTS", "ttl is required.", 2)
        return float(default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise Fault("INVALID_ARGUMENTS", "ttl must be a positive number of seconds.", 2)
    ttl = float(value)
    if ttl <= 0 or ttl > MAX_TTL:
        raise Fault(
            "INVALID_ARGUMENTS",
            f"ttl must be greater than 0 and at most {MAX_TTL} seconds.",
            2,
        )
    return ttl


def _validate_lease_id(value: Any) -> str:
    if not isinstance(value, str) or not _LEASE_ID_RE.fullmatch(value):
        raise Fault("INVALID_ARGUMENTS", "Invalid leaseId.", 2)
    return value


def _validate_lease_token(value: Any) -> str:
    if not isinstance(value, str) or not _TOKEN_RE.fullmatch(value):
        raise Fault("INVALID_ARGUMENTS", "Invalid leaseToken.", 2)
    return value


def _db_path(home: Path) -> Path:
    return Path(home) / POOL_DB_NAME


def _connect(home: Path) -> sqlite3.Connection:
    home_path = Path(home)
    try:
        home_path.mkdir(mode=0o700, parents=True, exist_ok=True)
        # On a new database, competing read-to-write journal upgrades can
        # fail immediately, even with busy_timeout. Serialize just that switch
        # across both processes and threads. SQLite owns transaction locking.
        with lease(home_path / ".pool-init.lock"):
            conn = sqlite3.connect(str(_db_path(home_path)), timeout=30.0, isolation_level=None)
            try:
                conn.row_factory = sqlite3.Row
                if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                    if conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                        raise sqlite3.OperationalError("WAL unavailable")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA foreign_keys=ON")
            except BaseException:
                conn.close()
                raise
        return conn
    except sqlite3.Error:
        raise Fault("POOL_UNAVAILABLE", "Lease pool storage is unavailable.", 3) from None
    except (OSError, SessionError):
        raise Fault("POOL_UNAVAILABLE", "Lease pool state directory is unavailable.", 3) from None


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS pool_meta (
            key TEXT PRIMARY KEY,
            value INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO pool_meta (key, value) VALUES ('fencing_seq', 0)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS leases (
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
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS resource_locks (
            resource TEXT PRIMARY KEY,
            lease_id TEXT NOT NULL REFERENCES leases(lease_id),
            fencing_token INTEGER NOT NULL,
            expires_at REAL NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_leases_status_expires
        ON leases (status, expires_at)
        """
    )


@contextmanager
def _transaction(home: Path) -> Iterator[sqlite3.Connection]:
    conn = _connect(home)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _init_schema(conn)
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    except sqlite3.Error:
        raise Fault("POOL_UNAVAILABLE", "Lease pool transaction failed.", 3) from None
    finally:
        conn.close()


def _expire_stale(conn: sqlite3.Connection, now: float) -> int:
    """Mark expired active leases and remove their resource locks."""
    cur = conn.execute(
        """
        UPDATE leases
        SET status = 'expired'
        WHERE status = 'active' AND expires_at <= ?
        """,
        (now,),
    )
    conn.execute(
        """
        DELETE FROM resource_locks
        WHERE lease_id IN (
            SELECT lease_id FROM leases WHERE status != 'active'
        )
        """
    )
    return cur.rowcount


def _lease_public_dict(row: sqlite3.Row, now: float) -> Dict[str, Any]:
    """Serialize a lease row without ever exposing lease_token."""
    expires_at = float(row["expires_at"])
    remaining = max(0.0, round(expires_at - now, 6)) if row["status"] == "active" else 0.0
    return {
        "leaseId": row["lease_id"],
        "jobId": row["job_id"],
        "requestId": row["request_id"],
        "resources": json.loads(row["resources_json"]),
        "fencingToken": int(row["fencing_token"]),
        "ttl": float(row["ttl"]),
        "acquiredAt": float(row["acquired_at"]),
        "heartbeatAt": float(row["heartbeat_at"]),
        "expiresAt": expires_at,
        "ttlRemaining": remaining,
        "status": row["status"],
    }


def list_pool(
    home: Path,
    resources: Optional[Sequence[str]] = None,
    *,
    include_expired: bool = False,
    clock: Callable[[], float] = time.time,
) -> Dict[str, Any]:
    """List resource availability and leases (never revealing leaseToken)."""
    requested = _validate_resources(list(resources), allow_empty=True) if resources is not None else []
    now = float(clock())

    with _transaction(home) as conn:
        _expire_stale(conn, now)

        active_rows = conn.execute(
            """
            SELECT rl.resource, rl.lease_id, rl.fencing_token, rl.expires_at, l.job_id
            FROM resource_locks rl
            JOIN leases l ON l.lease_id = rl.lease_id
            WHERE l.status = 'active'
            ORDER BY rl.resource ASC
            """
        ).fetchall()

        active_by_resource = {row["resource"]: row for row in active_rows}
        all_resource_names = sorted(set(active_by_resource.keys()) | set(requested))

        resource_entries: List[Dict[str, Any]] = []
        for name in all_resource_names:
            row = active_by_resource.get(name)
            if row is None:
                resource_entries.append(
                    {
                        "resource": name,
                        "available": True,
                        "leaseId": None,
                        "jobId": None,
                        "fencingToken": None,
                        "expiresAt": None,
                        "ttlRemaining": 0.0,
                    }
                )
            else:
                expires_at = float(row["expires_at"])
                resource_entries.append(
                    {
                        "resource": name,
                        "available": False,
                        "leaseId": row["lease_id"],
                        "jobId": row["job_id"],
                        "fencingToken": int(row["fencing_token"]),
                        "expiresAt": expires_at,
                        "ttlRemaining": max(0.0, round(expires_at - now, 6)),
                    }
                )

        if include_expired:
            lease_rows = conn.execute(
                "SELECT * FROM leases ORDER BY fencing_token ASC"
            ).fetchall()
        else:
            lease_rows = conn.execute(
                "SELECT * FROM leases WHERE status = 'active' ORDER BY fencing_token ASC"
            ).fetchall()

        leases = [_lease_public_dict(row, now) for row in lease_rows]

    return {
        "now": now,
        "resources": resource_entries,
        "leases": leases,
    }


def acquire_lease(
    home: Path,
    resources: Sequence[str],
    job_id: str,
    *,
    ttl: float = DEFAULT_TTL,
    request_id: Optional[str] = None,
    clock: Callable[[], float] = time.time,
) -> Dict[str, Any]:
    """Atomically acquire exclusive leases for all requested resources."""
    cleaned_resources = _validate_resources(list(resources), allow_empty=False)
    cleaned_job = _validate_safe_name(job_id, "jobId")
    cleaned_ttl = _validate_ttl(ttl)
    cleaned_req = _validate_safe_name(request_id, "requestId") if request_id is not None else None
    resources_json = json.dumps(cleaned_resources, separators=(",", ":"))
    now = float(clock())

    with _transaction(home) as conn:
        _expire_stale(conn, now)

        if cleaned_req is not None:
            existing = conn.execute(
                "SELECT * FROM leases WHERE request_id = ?",
                (cleaned_req,),
            ).fetchone()
            if existing is not None:
                same_job = existing["job_id"] == cleaned_job
                same_resources = existing["resources_json"] == resources_json
                if not (same_job and same_resources):
                    raise Fault(
                        "REQUEST_CONFLICT",
                        "requestId already exists with different acquire parameters.",
                        4,
                    )
                if existing["status"] != "active":
                    raise Fault(
                        "REQUEST_CONFLICT",
                        "requestId was already used for a lease that is no longer active.",
                        4,
                    )
                return {
                    **_lease_public_dict(existing, now),
                    "leaseToken": existing["lease_token"],
                    "replayed": True,
                }

        placeholders = ",".join("?" for _ in cleaned_resources)
        busy_rows = conn.execute(
            f"SELECT resource FROM resource_locks WHERE resource IN ({placeholders})",
            tuple(cleaned_resources),
        ).fetchall()
        if busy_rows:
            busy = [row["resource"] for row in busy_rows]
            raise PoolContentionFault(busy)

        conn.execute(
            "UPDATE pool_meta SET value = value + 1 WHERE key = 'fencing_seq'"
        )
        fencing_token = int(
            conn.execute(
                "SELECT value FROM pool_meta WHERE key = 'fencing_seq'"
            ).fetchone()["value"]
        )

        lease_id = uuid.uuid4().hex
        lease_token = secrets.token_urlsafe(24)
        expires_at = now + cleaned_ttl

        conn.execute(
            """
            INSERT INTO leases (
                lease_id, lease_token, job_id, request_id, resources_json,
                fencing_token, ttl, acquired_at, heartbeat_at, expires_at, status
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active')
            """,
            (
                lease_id,
                lease_token,
                cleaned_job,
                cleaned_req,
                resources_json,
                fencing_token,
                cleaned_ttl,
                now,
                now,
                expires_at,
            ),
        )
        conn.executemany(
            """
            INSERT INTO resource_locks (resource, lease_id, fencing_token, expires_at)
            VALUES (?, ?, ?, ?)
            """,
            [(res, lease_id, fencing_token, expires_at) for res in cleaned_resources],
        )

    return {
        "leaseId": lease_id,
        "leaseToken": lease_token,
        "jobId": cleaned_job,
        "requestId": cleaned_req,
        "resources": cleaned_resources,
        "fencingToken": fencing_token,
        "ttl": cleaned_ttl,
        "acquiredAt": now,
        "heartbeatAt": now,
        "expiresAt": expires_at,
        "ttlRemaining": cleaned_ttl,
        "status": "active",
        "replayed": False,
    }


def heartbeat_lease(
    home: Path,
    lease_id: str,
    lease_token: str,
    *,
    ttl: Optional[float] = None,
    clock: Callable[[], float] = time.time,
) -> Dict[str, Any]:
    """Extend an active lease's TTL after verifying leaseId and leaseToken."""
    cleaned_id = _validate_lease_id(lease_id)
    cleaned_token = _validate_lease_token(lease_token)
    override_ttl = _validate_ttl(ttl, default=None) if ttl is not None else None
    now = float(clock())

    with _transaction(home) as conn:
        _expire_stale(conn, now)

        row = conn.execute(
            "SELECT * FROM leases WHERE lease_id = ?",
            (cleaned_id,),
        ).fetchone()
        if row is None:
            raise Fault("LEASE_NOT_FOUND", "Lease does not exist.", 4)
        if not hmac.compare_digest(row["lease_token"], cleaned_token):
            raise Fault("LEASE_TOKEN_MISMATCH", "Lease token does not match.", 4)
        if row["status"] != "active":
            raise Fault(
                "LEASE_EXPIRED" if row["status"] == "expired" else "LEASE_RELEASED",
                f"Lease is no longer active (status: {row['status']}).",
                4,
            )

        effective_ttl = override_ttl if override_ttl is not None else float(row["ttl"])
        expires_at = now + effective_ttl

        conn.execute(
            """
            UPDATE leases
            SET ttl = ?, heartbeat_at = ?, expires_at = ?
            WHERE lease_id = ?
            """,
            (effective_ttl, now, expires_at, cleaned_id),
        )
        conn.execute(
            """
            UPDATE resource_locks
            SET expires_at = ?
            WHERE lease_id = ?
            """,
            (expires_at, cleaned_id),
        )

        updated = conn.execute(
            "SELECT * FROM leases WHERE lease_id = ?",
            (cleaned_id,),
        ).fetchone()

    result = _lease_public_dict(updated, now)
    result["valid"] = True
    return result


def release_lease(
    home: Path,
    lease_id: str,
    lease_token: str,
    *,
    clock: Callable[[], float] = time.time,
) -> Dict[str, Any]:
    """Release an active lease after verifying leaseId and leaseToken."""
    cleaned_id = _validate_lease_id(lease_id)
    cleaned_token = _validate_lease_token(lease_token)
    now = float(clock())

    with _transaction(home) as conn:
        _expire_stale(conn, now)

        row = conn.execute(
            "SELECT * FROM leases WHERE lease_id = ?",
            (cleaned_id,),
        ).fetchone()
        if row is None:
            raise Fault("LEASE_NOT_FOUND", "Lease does not exist.", 4)
        if not hmac.compare_digest(row["lease_token"], cleaned_token):
            raise Fault("LEASE_TOKEN_MISMATCH", "Lease token does not match.", 4)

        resources = json.loads(row["resources_json"])
        if row["status"] == "released":
            return {
                "leaseId": cleaned_id,
                "resources": resources,
                "fencingToken": int(row["fencing_token"]),
                "status": "released",
                "released": True,
                "alreadyReleased": True,
            }
        if row["status"] == "expired":
            return {
                "leaseId": cleaned_id,
                "resources": resources,
                "fencingToken": int(row["fencing_token"]),
                "status": "expired",
                "released": False,
                "alreadyReleased": False,
            }

        conn.execute(
            "UPDATE leases SET status = 'released' WHERE lease_id = ?",
            (cleaned_id,),
        )
        conn.execute(
            "DELETE FROM resource_locks WHERE lease_id = ?",
            (cleaned_id,),
        )

    return {
        "leaseId": cleaned_id,
        "resources": resources,
        "fencingToken": int(row["fencing_token"]),
        "status": "released",
        "released": True,
        "alreadyReleased": False,
    }


def verify_lease(
    home: Path,
    lease_id: str,
    lease_token: str,
    *,
    clock: Callable[[], float] = time.time,
) -> bool:
    """Return True iff the lease is currently active, unexpired, and matches lease_token."""
    try:
        cleaned_id = _validate_lease_id(lease_id)
        cleaned_token = _validate_lease_token(lease_token)
    except Fault:
        return False

    now = float(clock())
    with _transaction(home) as conn:
        _expire_stale(conn, now)
        row = conn.execute(
            "SELECT lease_token, status, expires_at FROM leases WHERE lease_id = ?",
            (cleaned_id,),
        ).fetchone()
        if row is None:
            return False
        return (
            row["status"] == "active"
            and float(row["expires_at"]) > now
            and hmac.compare_digest(row["lease_token"], cleaned_token)
        )


class LeaseHandle:
    """Active lease handle with optional automatic background heartbeat."""

    def __init__(
        self,
        home: Path,
        data: Dict[str, Any],
        *,
        heartbeat_interval: Optional[float] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._home = Path(home)
        self._clock = clock
        self.lease_id: str = data["leaseId"]
        self.lease_token: str = data["leaseToken"]
        self.job_id: str = data["jobId"]
        self.request_id: Optional[str] = data.get("requestId")
        self.resources: Tuple[str, ...] = tuple(data["resources"])
        self.fencing_token: int = int(data["fencingToken"])
        self.ttl: float = float(data["ttl"])
        self.expires_at: float = float(data["expiresAt"])
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._closed = False
        self._thread: Optional[threading.Thread] = None

        interval = heartbeat_interval
        if interval is None:
            interval = max(0.05, self.ttl / 3.0)
        self._heartbeat_interval = float(interval)

    def _start_heartbeat(self) -> None:
        if self._heartbeat_interval <= 0:
            return
        thread = threading.Thread(
            target=self._heartbeat_loop,
            name=f"apploop-lease-{self.lease_id[:8]}",
            daemon=True,
        )
        self._thread = thread
        thread.start()

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(self._heartbeat_interval):
            try:
                self.heartbeat()
            except Fault:
                self._stop.set()
                return

    def heartbeat(self, ttl: Optional[float] = None) -> bool:
        """Manually refresh the lease TTL. Returns False if already closed/expired."""
        with self._lock:
            if self._closed:
                return False
            res = heartbeat_lease(
                self._home,
                self.lease_id,
                self.lease_token,
                ttl=ttl,
                clock=self._clock,
            )
            self.ttl = float(res["ttl"])
            self.expires_at = float(res["expiresAt"])
            return True

    def valid(self) -> bool:
        """Return True if this lease is still active and held by this handle."""
        with self._lock:
            if self._closed:
                return False
        return verify_lease(
            self._home,
            self.lease_id,
            self.lease_token,
            clock=self._clock,
        )

    def release(self) -> bool:
        """Stop background heartbeat and release the lease."""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        with self._lock:
            if self._closed:
                return False
            self._closed = True
        try:
            res = release_lease(
                self._home,
                self.lease_id,
                self.lease_token,
                clock=self._clock,
            )
            return bool(res.get("released"))
        except Fault:
            return False


@contextmanager
def leased(
    home: Path,
    resources: Sequence[str],
    job_id: str,
    ttl: float = DEFAULT_TTL,
    *,
    request_id: Optional[str] = None,
    heartbeat_interval: Optional[float] = None,
    clock: Callable[[], float] = time.time,
) -> Iterator[LeaseHandle]:
    """Acquire exclusive leases with automatic background heartbeat and guaranteed release."""
    data = acquire_lease(
        home,
        resources,
        job_id,
        ttl=ttl,
        request_id=request_id,
        clock=clock,
    )
    handle_obj = LeaseHandle(
        home,
        data,
        heartbeat_interval=heartbeat_interval,
        clock=clock,
    )
    handle_obj._start_heartbeat()
    try:
        yield handle_obj
    finally:
        handle_obj.release()


def handle(
    name: str,
    args: Dict[str, Any],
    project: Path,
    home: Path,
) -> Dict[str, Any]:
    """Extension API entrypoint for pool_* tools."""
    _ = project  # Pool state is scoped to project-private `home`.
    if not isinstance(args, dict):
        raise Fault("INVALID_ARGUMENTS", "Arguments must be a JSON object.", 2)

    if name == "pool_list":
        allowed = {"resources", "includeExpired"}
        if set(args.keys()) - allowed:
            raise Fault("INVALID_ARGUMENTS", "Unexpected arguments for pool_list.", 2)
        include_expired = args.get("includeExpired", False)
        if not isinstance(include_expired, bool):
            raise Fault("INVALID_ARGUMENTS", "includeExpired must be a boolean.", 2)
        return list_pool(
            home,
            resources=args.get("resources"),
            include_expired=include_expired,
        )

    if name == "pool_acquire":
        allowed = {"resources", "jobId", "requestId", "ttl"}
        if set(args.keys()) - allowed:
            raise Fault("INVALID_ARGUMENTS", "Unexpected arguments for pool_acquire.", 2)
        if "resources" not in args or "jobId" not in args:
            raise Fault("INVALID_ARGUMENTS", "resources and jobId are required.", 2)
        return acquire_lease(
            home,
            args["resources"],
            args["jobId"],
            ttl=args.get("ttl", DEFAULT_TTL),
            request_id=args.get("requestId"),
        )

    if name == "pool_heartbeat":
        allowed = {"leaseId", "leaseToken", "ttl"}
        if set(args.keys()) - allowed:
            raise Fault("INVALID_ARGUMENTS", "Unexpected arguments for pool_heartbeat.", 2)
        if "leaseId" not in args or "leaseToken" not in args:
            raise Fault("INVALID_ARGUMENTS", "leaseId and leaseToken are required.", 2)
        return heartbeat_lease(
            home,
            args["leaseId"],
            args["leaseToken"],
            ttl=args.get("ttl"),
        )

    if name == "pool_release":
        allowed = {"leaseId", "leaseToken"}
        if set(args.keys()) - allowed:
            raise Fault("INVALID_ARGUMENTS", "Unexpected arguments for pool_release.", 2)
        if "leaseId" not in args or "leaseToken" not in args:
            raise Fault("INVALID_ARGUMENTS", "leaseId and leaseToken are required.", 2)
        return release_lease(
            home,
            args["leaseId"],
            args["leaseToken"],
        )

    raise Fault("UNKNOWN_TOOL", f"Unknown pool tool: {name}.", 2)
