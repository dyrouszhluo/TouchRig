"""Exercise device-lock ordering and crash cleanup without simulator processes."""

import fcntl
import multiprocessing
import tempfile
import time
import unittest
from pathlib import Path

from apploop.device import Device, DeviceError


def _waiter(lock_path, connection):
    device = Device(lock_path.parent / "work", lock_path=lock_path, lock_timeout=10,
                    cancelled=connection.poll)
    try:
        device._acquire_lock()
    except InterruptedError:
        connection.send("cancelled")
    else:
        try:
            connection.send("acquired")
            if connection.poll(10):
                connection.recv()
        finally:
            device._release_file_lock()
    finally:
        connection.close()


class TestDeviceLock(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.lock_path = self.root / "device.lock"
        self.queue_path = self.root / "device.lock.queue"
        self.context = multiprocessing.get_context("spawn")

    def start_waiter(self, existing_tickets):
        parent, child = self.context.Pipe()
        process = self.context.Process(target=_waiter, args=(self.lock_path, child))
        process.start()
        child.close()

        def stop():
            if process.is_alive():
                process.kill()
            process.join(5)
            parent.close()
            process.close()

        self.addCleanup(stop)
        deadline = time.monotonic() + 5
        while len(list(self.queue_path.glob("wait-*"))) != existing_tickets + 1:
            self.assertIsNone(process.exitcode)
            self.assertLess(time.monotonic(), deadline, "waiter did not register")
            time.sleep(0.01)
        return process, parent

    def receive(self, connection):
        self.assertTrue(connection.poll(5), "waiter did not report")
        return connection.recv()

    def hold_legacy_lock(self):
        lock = self.lock_path.open("xb")
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return lock

    def test_waiters_acquire_in_registration_order(self):
        lock = self.hold_legacy_lock()
        _, first = self.start_waiter(0)
        _, second = self.start_waiter(1)
        _, third = self.start_waiter(2)
        lock.close()

        for current, remaining in ((first, (second, third)), (second, (third,)), (third, ())):
            self.assertEqual(self.receive(current), "acquired")
            for waiter in remaining:
                self.assertFalse(waiter.poll(), "a later waiter overtook the lock holder")
            current.send("release")

        # The final waiter has already acquired the legacy file lock.
        self.assertEqual(list(self.queue_path.glob("wait-*")), [])

    def test_cancellation_and_timeout_remove_their_tickets(self):
        lock = self.hold_legacy_lock()
        _, first = self.start_waiter(0)
        _, second = self.start_waiter(1)
        first.send("cancel")
        self.assertEqual(self.receive(first), "cancelled")
        self.assertEqual(len(list(self.queue_path.glob("wait-*"))), 1)

        device = Device(self.root, lock_path=self.lock_path, lock_timeout=0.05)
        with self.assertRaisesRegex(DeviceError, "timed out waiting for device lock"):
            device._acquire_lock()
        self.assertEqual(len(list(self.queue_path.glob("wait-*"))), 1)

        lock.close()
        self.assertEqual(self.receive(second), "acquired")
        second.send("release")

    def test_killed_waiter_and_holder_do_not_strand_successors(self):
        lock = self.hold_legacy_lock()
        victim, _ = self.start_waiter(0)
        holder, next_peer = self.start_waiter(1)
        _, last = self.start_waiter(2)

        victim.kill()
        victim.join(5)
        self.assertIsNotNone(victim.exitcode)
        lock.close()
        self.assertEqual(self.receive(next_peer), "acquired")
        self.assertFalse(last.poll())
        holder.kill()
        holder.join(5)
        self.assertIsNotNone(holder.exitcode)

        self.assertEqual(self.receive(last), "acquired")
        last.send("release")
        self.assertEqual(list(self.queue_path.glob("wait-*")), [])

    def test_stale_high_ticket_cannot_hide_the_next_waiter(self):
        lock = self.hold_legacy_lock()
        self.queue_path.mkdir(mode=0o700)
        stale = self.queue_path / ("wait-" + "9" * 20 + "-" + "1" * 32)
        stale.touch(mode=0o600)
        _, peer = self.start_waiter(0)
        deadline = time.monotonic() + 5
        while stale.exists() or not list(self.queue_path.glob("wait-00000000000000000000-*")):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        self.assertTrue(list(self.queue_path.glob("wait-00000000000000000000-*")))
        lock.close()
        self.assertEqual(self.receive(peer), "acquired")
        peer.send("release")

    def test_rejects_linked_queue_and_does_not_remove_unrelated_entries(self):
        unrelated = self.root / "unrelated"
        unrelated.mkdir()
        self.queue_path.symlink_to(unrelated, target_is_directory=True)
        device = Device(self.root, lock_path=self.lock_path, lock_timeout=1)
        with self.assertRaises(OSError):
            device._acquire_lock()
        self.assertEqual(list(unrelated.iterdir()), [])

        self.queue_path.unlink()
        self.queue_path.mkdir(mode=0o700)
        target = unrelated / "data"
        target.write_bytes(b"keep")
        link = self.queue_path / ("wait-00000000000000000000-" + "0" * 32)
        link.symlink_to(target)
        file = self.queue_path / ("wait-00000000000000000001-" + "0" * 32)
        file.write_bytes(b"keep it too")
        device._acquire_lock()
        device._release_file_lock()
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_bytes(), b"keep")
        self.assertEqual(file.read_bytes(), b"keep it too")
