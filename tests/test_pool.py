"""Offline deterministic tests for apploop.pool (P4)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
import time
import unittest

from apploop.extension_api import Fault
from apploop.pool import (
    PoolContentionFault,
    TOOLS,
    acquire_lease,
    handle,
    heartbeat_lease,
    leased,
    list_pool,
    release_lease,
    verify_lease,
)


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class PoolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.project = self.root / "project"
        self.home = self.root / "home"
        self.project.mkdir()
        self.home.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_tools_schema_names(self) -> None:
        names = [item["name"] for item in TOOLS]
        self.assertEqual(
            names,
            [
                "apploop_pool_list",
                "apploop_pool_acquire",
                "apploop_pool_heartbeat",
                "apploop_pool_release",
            ],
        )

    def test_list_never_leased_resources(self) -> None:
        result = handle(
            "pool_list",
            {"resources": ["sim-iphone-16", "sim-ipad-air"]},
            self.project,
            self.home,
        )
        self.assertEqual(result["leases"], [])
        by_name = {entry["resource"]: entry for entry in result["resources"]}
        self.assertEqual(set(by_name.keys()), {"sim-iphone-16", "sim-ipad-air"})
        for entry in by_name.values():
            self.assertTrue(entry["available"])
            self.assertIsNone(entry["leaseId"])
            self.assertIsNone(entry["fencingToken"])
            self.assertEqual(entry["ttlRemaining"], 0.0)

    def test_acquire_list_heartbeat_release_lifecycle(self) -> None:
        clock = FakeClock(2000.0)
        lease = acquire_lease(
            self.home,
            ["dev-b", "dev-a"],
            "job-1",
            ttl=60,
            request_id="req-1",
            clock=clock,
        )
        self.assertEqual(lease["resources"], ["dev-a", "dev-b"])
        self.assertEqual(lease["fencingToken"], 1)
        self.assertFalse(lease["replayed"])
        self.assertIn("leaseToken", lease)

        # pool_list must NEVER reveal leaseToken
        listed = list_pool(self.home, resources=["dev-a", "dev-c"], clock=clock)
        self.assertEqual(len(listed["leases"]), 1)
        self.assertNotIn("leaseToken", listed["leases"][0])
        self.assertNotIn(lease["leaseToken"], str(listed))

        by_name = {entry["resource"]: entry for entry in listed["resources"]}
        self.assertFalse(by_name["dev-a"]["available"])
        self.assertFalse(by_name["dev-b"]["available"])
        self.assertTrue(by_name["dev-c"]["available"])
        self.assertEqual(by_name["dev-a"]["fencingToken"], 1)

        # Heartbeat extends TTL
        clock.advance(40.0)
        hb = heartbeat_lease(
            self.home,
            lease["leaseId"],
            lease["leaseToken"],
            ttl=90,
            clock=clock,
        )
        self.assertTrue(hb["valid"])
        self.assertEqual(hb["expiresAt"], 2040.0 + 90.0)
        self.assertNotIn("leaseToken", hb)

        # Release frees resources and is idempotent
        rel = release_lease(self.home, lease["leaseId"], lease["leaseToken"], clock=clock)
        self.assertTrue(rel["released"])
        self.assertFalse(rel["alreadyReleased"])

        rel2 = release_lease(self.home, lease["leaseId"], lease["leaseToken"], clock=clock)
        self.assertTrue(rel2["released"])
        self.assertTrue(rel2["alreadyReleased"])

        listed_after = list_pool(self.home, resources=["dev-a", "dev-b"], clock=clock)
        self.assertEqual(listed_after["leases"], [])
        self.assertTrue(all(r["available"] for r in listed_after["resources"]))

    def test_contention_is_atomic_all_or_nothing(self) -> None:
        clock = FakeClock(3000.0)
        acquire_lease(self.home, ["dev-1"], "job-1", ttl=60, clock=clock)

        with self.assertRaises(PoolContentionFault) as ctx:
            acquire_lease(self.home, ["dev-1", "dev-2"], "job-2", ttl=60, clock=clock)
        self.assertEqual(ctx.exception.code, "POOL_BUSY")
        self.assertEqual(ctx.exception.exit_code, 3)
        self.assertEqual(ctx.exception.busy_resources, ("dev-1",))

        # dev-2 must NOT have been partially acquired
        listed = list_pool(self.home, resources=["dev-1", "dev-2"], clock=clock)
        by_name = {entry["resource"]: entry for entry in listed["resources"]}
        self.assertFalse(by_name["dev-1"]["available"])
        self.assertTrue(by_name["dev-2"]["available"])

    def test_concurrent_contention_no_duplicate_leases(self) -> None:
        workers = 12

        def worker(idx: int) -> str:
            barrier.wait(timeout=15)
            try:
                acquire_lease(home, ["shared-sim"], f"job-{idx}", ttl=60)
                return "acquired"
            except PoolContentionFault as exc:
                return exc.code

        # Start with a fresh database each time. Fetch all results so a
        # storage failure in a background worker cannot disappear.
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for attempt in range(8):
                barrier = threading.Barrier(workers)
                home = self.home / f"round-{attempt}"
                outcomes = list(pool.map(worker, range(workers)))
                self.assertEqual(outcomes.count("acquired"), 1)
                self.assertEqual(outcomes.count("POOL_BUSY"), workers - 1)

    def test_idempotent_request_id_replay_and_conflict(self) -> None:
        clock = FakeClock(4000.0)
        first = acquire_lease(
            self.home,
            ["sim-1", "sim-2"],
            "job-a",
            ttl=60,
            request_id="req-idem",
            clock=clock,
        )
        replay = acquire_lease(
            self.home,
            ["sim-2", "sim-1"],
            "job-a",
            ttl=60,
            request_id="req-idem",
            clock=clock,
        )
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["leaseId"], first["leaseId"])
        self.assertEqual(replay["leaseToken"], first["leaseToken"])
        self.assertEqual(replay["fencingToken"], first["fencingToken"])

        # Different jobId -> conflict
        with self.assertRaises(Fault) as ctx:
            acquire_lease(
                self.home,
                ["sim-1", "sim-2"],
                "job-b",
                ttl=60,
                request_id="req-idem",
                clock=clock,
            )
        self.assertEqual(ctx.exception.code, "REQUEST_CONFLICT")
        self.assertEqual(ctx.exception.exit_code, 4)

        # Different resources -> conflict
        with self.assertRaises(Fault) as ctx2:
            acquire_lease(
                self.home,
                ["sim-1"],
                "job-a",
                ttl=60,
                request_id="req-idem",
                clock=clock,
            )
        self.assertEqual(ctx2.exception.code, "REQUEST_CONFLICT")
        self.assertEqual(ctx2.exception.exit_code, 4)

        # Released lease -> requestId cannot be replayed
        release_lease(self.home, first["leaseId"], first["leaseToken"], clock=clock)
        with self.assertRaises(Fault) as ctx3:
            acquire_lease(
                self.home,
                ["sim-1", "sim-2"],
                "job-a",
                ttl=60,
                request_id="req-idem",
                clock=clock,
            )
        self.assertEqual(ctx3.exception.code, "REQUEST_CONFLICT")
        self.assertEqual(ctx3.exception.exit_code, 4)

    def test_expiry_fencing_and_old_owner_isolation(self) -> None:
        clock = FakeClock(5000.0)
        old = acquire_lease(self.home, ["sim-x"], "job-old", ttl=30, clock=clock)
        self.assertEqual(old["fencingToken"], 1)

        # Advance past TTL (simulating crashed/stalled process)
        clock.advance(31.0)
        self.assertFalse(verify_lease(self.home, old["leaseId"], old["leaseToken"], clock=clock))

        # New owner acquires with strictly higher fencing token
        new = acquire_lease(self.home, ["sim-x"], "job-new", ttl=60, clock=clock)
        self.assertEqual(new["fencingToken"], 2)
        self.assertGreater(new["fencingToken"], old["fencingToken"])

        # Old owner heartbeat fails
        with self.assertRaises(Fault) as ctx:
            heartbeat_lease(self.home, old["leaseId"], old["leaseToken"], clock=clock)
        self.assertEqual(ctx.exception.code, "LEASE_EXPIRED")
        self.assertEqual(ctx.exception.exit_code, 4)

        # Old owner release does NOT affect new owner's lease
        old_rel = release_lease(self.home, old["leaseId"], old["leaseToken"], clock=clock)
        self.assertFalse(old_rel["released"])
        self.assertEqual(old_rel["status"], "expired")
        self.assertTrue(verify_lease(self.home, new["leaseId"], new["leaseToken"], clock=clock))

    def test_wrong_token_rejected(self) -> None:
        clock = FakeClock(6000.0)
        lease = acquire_lease(self.home, ["sim-1"], "job-1", ttl=60, clock=clock)
        wrong_token = "wrong_token_value_1234567890"

        with self.assertRaises(Fault) as ctx:
            heartbeat_lease(self.home, lease["leaseId"], wrong_token, clock=clock)
        self.assertEqual(ctx.exception.code, "LEASE_TOKEN_MISMATCH")
        self.assertEqual(ctx.exception.exit_code, 4)

        with self.assertRaises(Fault) as ctx2:
            release_lease(self.home, lease["leaseId"], wrong_token, clock=clock)
        self.assertEqual(ctx2.exception.code, "LEASE_TOKEN_MISMATCH")
        self.assertEqual(ctx2.exception.exit_code, 4)

    def test_leased_context_manager_auto_heartbeat_and_release(self) -> None:
        with leased(
            self.home,
            ["sim-auto"],
            "job-auto",
            ttl=0.35,
            heartbeat_interval=0.08,
        ) as lease:
            self.assertTrue(lease.valid())
            initial_exp = lease.expires_at
            # Sleep longer than initial TTL; background heartbeat should keep it valid
            time.sleep(0.5)
            self.assertTrue(lease.valid())
            self.assertGreater(lease.expires_at, initial_exp)

            with self.assertRaises(PoolContentionFault):
                acquire_lease(self.home, ["sim-auto"], "job-other", ttl=10)

        self.assertFalse(lease.valid())
        listed = list_pool(self.home, resources=["sim-auto"])
        self.assertTrue(listed["resources"][0]["available"])

    def test_handle_validation_and_no_absolute_paths_in_errors(self) -> None:
        with self.assertRaises(Fault) as ctx:
            handle("pool_acquire", {"resources": ["../escape"], "jobId": "job-1"}, self.project, self.home)
        self.assertEqual(ctx.exception.exit_code, 2)
        self.assertNotIn(str(self.root), ctx.exception.message)

        with self.assertRaises(Fault) as ctx2:
            handle("pool_unknown", {}, self.project, self.home)
        self.assertEqual(ctx2.exception.exit_code, 2)

    def test_project_home_isolation(self) -> None:
        home_a = self.root / "home-a"
        home_b = self.root / "home-b"
        a = handle("pool_acquire", {"resources": ["sim-1"], "jobId": "job-1"}, self.project, home_a)
        b = handle("pool_acquire", {"resources": ["sim-1"], "jobId": "job-1"}, self.project, home_b)
        self.assertEqual(a["fencingToken"], 1)
        self.assertEqual(b["fencingToken"], 1)
        self.assertNotEqual(a["leaseId"], b["leaseId"])


if __name__ == "__main__":
    unittest.main()
