"""Relay a bounded live-host stream to one authenticated simulator process."""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import secrets
import select
import signal
import socket
import stat
import struct
import subprocess
import tempfile
import threading
import time
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from .process_control import signal_group
from .session_protocol import DELIVERY_LAYERS, MEDIA_MESSAGES

ROOT = Path(__file__).resolve().parents[1]
_MODALITIES = {"camera": "video", "microphone": "audio"}
_MODES = ("off", "synthetic", "device")
_RANGES = {"duration": (60, 1, 300), "fps": (8, 1, 24), "tone": (440, 80, 2000), "seed": (1, 0, 9999)}
_TRACKS = {b"V": ("camera", "videoFrames"), b"A": ("microphone", "audioPackets")}
_AUDIO_DROP_REASONS = {
    "queueDropped": "audioQueueDropped",
    "disconnectDropped": "audioDisconnectDropped",
    "deliveryDropped": "audioDeliveryDropped",
}
_VIDEO_BYTES = 640 * 480 * 4
_HANDSHAKE_TIMEOUT = 0.5
_CONNECT_TIMEOUT = 12.0
_READY_TIMEOUT = 10.0
# First launch of a newly built helper can be slow during a simulator boot.
# This allowance is independent of both the capture window and permission waits.
_HOST_START_TIMEOUT = 12.0
# A slow app callback (e.g. QR recognition on a cold simulator) can outlive the
# producer. Wait only for outstanding receipts; an explicit stop still interrupts.
_DRAIN_TIMEOUT = 2.0
_POLL = 0.05
_MAX_RECEIPT = 4096

_HOST_ERRORS = {code.lower(): message for code, message in MEDIA_MESSAGES.items() if code in {
    "PERMISSION_DENIED", "PERMISSION_TIMEOUT", "DEVICE_UNAVAILABLE", "CAPTURE_START_TIMEOUT",
    "CAPTURE_START_FAILED", "CAPTURE_CONFIGURATION_FAILED", "CAPTURE_RUNTIME_ERROR", "CAPTURE_STALLED",
    "CAMERA_FRAME_FAILED", "MICROPHONE_FORMAT_FAILED", "MICROPHONE_FRAME_FAILED",
    "MICROPHONE_CONVERSION_FAILED", "STDOUT_FAILED", "STDOUT_STALLED",
}}


def _home() -> Path:
    return Path(os.environ.get("APPLOOP_HOME") or
                Path.home() / "Library" / "Application Support" / "AppLoop").expanduser().resolve()


def _stop_process(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        for sig, timeout in ((signal.SIGTERM, 0.5), (signal.SIGKILL, 1.0)):
            signal_group(proc, sig)
            try:
                proc.wait(timeout)
                return
            except subprocess.TimeoutExpired:
                continue


def _producer_env() -> dict:
    credentials = {"APPLOOP_MEDIA_TOKEN", "APPLOOP_STREAM_TOKEN", "APPLOOP_STREAM_KEY"}
    return {key: value for key, value in os.environ.items()
            if key.removeprefix("SIMCTL_CHILD_") not in credentials}


def prepare(work: Path, cancelled: Callable[[], bool]) -> Path:
    """Build the trusted native host once per source revision."""
    source = ROOT / "providers" / "live-host"
    cache = _home() / "live-host"
    try:
        digest = hashlib.sha256()
        for path in sorted([source / "build.sh", source / "Info.plist", *source.glob("Sources/*.swift")]):
            digest.update(path.relative_to(source).as_posix().encode() + b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
        cache.mkdir(parents=True, exist_ok=True)
        host = cache / digest.hexdigest() / "apploop-live-host"
        host.parent.mkdir(mode=0o700, exist_ok=True)
        deadline = time.monotonic() + 120
        with tempfile.TemporaryDirectory(dir=host.parent) as scratch:
            lock = os.open(host.parent / "build.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                while True:
                    if cancelled():
                        raise InterruptedError("Live host preparation cancelled.")
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise RuntimeError("Timed out waiting for the live host build.")
                        time.sleep(_POLL)
                if host.is_file() and os.access(host, os.X_OK):
                    return host
                output = Path(scratch) / host.name
                proc = subprocess.Popen(
                    ["/bin/bash", str(source / "build.sh"), str(output)], cwd=work,
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    env=_producer_env(), start_new_session=True,
                )
                try:
                    while proc.poll() is None:
                        if cancelled():
                            raise InterruptedError("Live host preparation cancelled.")
                        if time.monotonic() >= deadline:
                            raise RuntimeError("The live host build timed out.")
                        time.sleep(_POLL)
                    if proc.returncode or not os.access(output, os.X_OK):
                        raise RuntimeError("The live host could not be built.")
                    os.replace(output, host)
                    return host
                finally:
                    _stop_process(proc)
            finally:
                os.close(lock)
    except InterruptedError:
        raise
    except OSError:
        raise RuntimeError("The live host could not be prepared.") from None


def devices() -> dict:
    """Query device presence and authorization without opening either device."""
    try:
        host = prepare(ROOT, lambda: False)
        result = subprocess.run(
            [str(host), "devices"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=_producer_env(), timeout=5, check=True,
        )
        info = json.loads(result.stdout)
        report = {}
        for kind in _MODALITIES:
            item = info[kind]
            available, authorization = item["available"], item["authorization"]
            if type(available) is not bool or authorization not in (
                "authorized", "notDetermined", "denied", "restricted", "unknown"
            ):
                raise ValueError
            report[kind] = {"available": available, "authorization": authorization}
        return {"ok": True, "exitCode": 0, **report}
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return {"error": {"code": "live_host_unavailable", "message": "Device availability could not be checked."},
                "exitCode": 3}


def authorize(*, camera: bool, microphone: bool, allow_device: bool) -> dict:
    """Request permission for selected inputs without opening a capture session."""
    def error(code, message, exit_code=3):
        return {"error": {"code": code, "message": message}, "exitCode": exit_code}

    if not all(type(value) is bool for value in (camera, microphone, allow_device)) or not (camera or microphone):
        return error("INVALID_ARGUMENTS", "Select a camera or microphone.", 2)
    if not allow_device:
        return error("DEVICE_CONSENT_REQUIRED", "Physical input requires --allow-device.")
    selected = [kind for kind, enabled in (("camera", camera), ("microphone", microphone)) if enabled]
    try:
        host = prepare(ROOT, lambda: False)
        command = [str(host), "authorize", "--allow-device"]
        for kind in selected:
            command.extend(["--" + kind, "device"])
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=_producer_env(),
                                timeout=185 * len(selected) + 5, check=False)
        if result.returncode:
            try:
                code = json.loads(result.stderr[:4096])["code"]
                if code not in ("permission_denied", "permission_timeout", "device_unavailable"):
                    raise ValueError
                return error(code, _HOST_ERRORS[code])
            except (ValueError, KeyError, TypeError, RecursionError):
                return error("live_host_failed", "Device authorization could not be completed.")
        if len(result.stdout) > 4096:
            raise ValueError
        info = json.loads(result.stdout)
        report = {}
        for kind in selected:
            item = info[kind]
            if item["available"] is not True or item["authorization"] != "authorized":
                raise ValueError
            report[kind] = {"available": True, "authorization": "authorized"}
        return {"ok": True, "exitCode": 0, **report}
    except subprocess.TimeoutExpired:
        return error("permission_timeout", _HOST_ERRORS["permission_timeout"])
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, RecursionError):
        return error("live_host_failed", "Device authorization could not be completed.")


def _options(options: dict) -> dict:
    if not isinstance(options, dict) or options.keys() - {*_MODALITIES, *_RANGES, "allowDevice"}:
        raise ValueError("Invalid media options.")
    config = {}
    for kind in _MODALITIES:
        config[kind] = options.get(kind, "off")
        if config[kind] not in _MODES:
            raise ValueError("Invalid media source.")
    allow = options.get("allowDevice", False)
    if type(allow) is not bool or ("device" in config.values() and not allow):
        raise ValueError("Device sources require explicit allowDevice=true.")
    for name, (default, minimum, maximum) in _RANGES.items():
        value = options.get(name, default)
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f"Invalid media {name}.")
        config[name] = value
    return config


def _media(config: dict, generation: int) -> dict:
    return {
        **{name: config[name] for name in (*_MODALITIES, "fps", "seed", "tone")},
        "active": config["camera"] != "off" or config["microphone"] != "off",
        "generation": generation, "videoFrames": 0, "audioPackets": 0,
        "videoDelivered": 0, "audioDelivered": 0, "videoDropped": 0, "audioDropped": 0,
        "audioReceived": 0, "audioHostDropped": 0, **dict.fromkeys(_AUDIO_DROP_REASONS.values(), 0),
        "videoReady": False, "audioReady": False, "startedAt": 0, "endsAt": 0,
    }


class _StreamError(RuntimeError):
    def __init__(self, code: str, message: str):
        self.payload = {"code": code, "message": message}


@dataclass(eq=False)
class _Peer:
    socket: socket.socket
    number: int


class Relay:
    def __init__(self, host: Path, documents: Path):
        self._host = host
        self._documents = documents
        self._token = secrets.token_hex(32)
        self._operations = threading.Lock()
        self._state = threading.Lock()
        self._closing = threading.Event()
        self._cancel = threading.Event()
        self._listener: Optional[socket.socket] = None
        self._acceptor: Optional[threading.Thread] = None
        self._stream: Optional[threading.Thread] = None
        self._peer: Optional[_Peer] = None
        self._media = _media(_options({}), 0)

    def __enter__(self) -> Relay:
        with self._operations:
            if self._listener is not None or self._closing.is_set():
                raise RuntimeError("The media relay cannot be reopened.")
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                listener.bind(("127.0.0.1", 0))
                listener.listen(4)
                listener.settimeout(_POLL)
            except OSError:
                listener.close()
                raise RuntimeError("The media relay could not listen on loopback.") from None
            self._listener = listener
            self._acceptor = threading.Thread(target=self._accept, args=(listener,), daemon=True)
            self._acceptor.start()
        return self

    @property
    def env(self) -> dict:
        with self._operations:
            if self._listener is None:
                raise RuntimeError("The media relay is closed.")
            return {
                "APPLOOP_MEDIA_PORT": str(self._listener.getsockname()[1]),
                "APPLOOP_MEDIA_TOKEN": self._token, "APPLOOP_CAMERA": "1", "APPLOOP_AUDIO": "1",
            }

    def start(self, options: dict) -> None:
        config = _options(options)
        with self._operations:
            if self._listener is None:
                raise RuntimeError("The media relay is closed.")
            self._stop()
            with self._state:
                self._media = _media(config, self._media["generation"] + 1)
                active = self._media["active"]
            if active:
                self._cancel.clear()
                self._stream = threading.Thread(target=self._run, args=(config,), daemon=True)
                self._stream.start()

    def status(self) -> dict:
        with self._state:
            peer = self._peer
        receipts = self._receipts(peer)
        with self._state:
            status = self._media.copy()
            if peer is self._peer:
                for kind, prefix in _MODALITIES.items():
                    receipt = receipts.get(kind, {})
                    status[prefix + "Ready"] = receipt.get("ready", False)
                    layer = prefix + "Layer"
                    if receipt.get("ready") and receipt.get("deliveryLayer") in DELIVERY_LAYERS[layer]:
                        status[layer] = receipt["deliveryLayer"]
            return status

    def stop(self) -> None:
        with self._operations:
            self._stop()

    def _stop(self) -> None:
        if self._stream is not None:
            self._cancel.set()
            self._stream.join()
            self._stream = None

    def close(self) -> None:
        with self._operations:
            self._closing.set()
            self._stop()
            if self._acceptor is not None:
                self._acceptor.join()
                self._acceptor = None
            self._disconnect(self._peer)
            if self._listener is not None:
                self._listener.close()
                self._listener = None

    def __exit__(self, *_exc) -> None:
        self.close()

    def _accept(self, listener: socket.socket) -> None:
        greeting = f"APPLOOP/2 {self._token}\n".encode("ascii")
        while not self._closing.is_set():
            with self._state:
                peer = self._peer
            if peer is not None:
                try:
                    readable, _, _ = select.select((peer.socket,), (), (), 0)
                except (OSError, ValueError):
                    readable = [peer.socket]
                # The peer never writes another byte after the greeting.
                if readable:
                    self._disconnect(peer)
            try:
                client, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            authenticated = False
            try:
                deadline = time.monotonic() + _HANDSHAKE_TIMEOUT
                received = bytearray()
                while len(received) < len(greeting):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    client.settimeout(remaining)
                    part = client.recv(len(greeting) - len(received))
                    if not part:
                        break
                    received.extend(part)
                if not hmac.compare_digest(received, greeting):
                    continue
                with self._state:
                    if self._peer is not None or self._closing.is_set():
                        continue
                    peer = _Peer(client, 1 + secrets.randbelow((1 << 53) - 1))
                    client.settimeout(_HANDSHAKE_TIMEOUT)
                    client.sendall(struct.pack(">cIQ", b"G", 8, peer.number))
                    self._peer = peer
                    authenticated = True
            except OSError:
                pass
            finally:
                if not authenticated:
                    client.close()

    def _disconnect(self, peer: Optional[_Peer]) -> None:
        with self._state:
            if peer is None or self._peer is not peer:
                return
            self._peer = None
            try:
                peer.socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            peer.socket.close()

    def _receipts(self, peer: Optional[_Peer]) -> dict:
        if peer is None:
            return {}
        receipts = {}
        for kind, file_kind in (("camera", "camera"), ("microphone", "audio")):
            try:
                path = self._documents / f"apploop-{file_kind}.json"
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as file:
                    if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                        continue
                    raw = file.read(_MAX_RECEIPT + 1)
                if len(raw) > _MAX_RECEIPT:
                    continue
                data = json.loads(raw)
                if (type(data["connection"]) is int and data["connection"] == peer.number
                        and type(data["ready"]) is bool
                        and all(type(data[key]) is int and 0 <= data[key] <= 2**53 - 1
                                for key in ("received", "delivered", "dropped"))):
                    receipts[kind] = data
            except (OSError, ValueError, KeyError, TypeError, RecursionError):
                continue
        return receipts

    def _update_counts(self, receipts: dict) -> None:
        with self._state:
            for kind, prefix in _MODALITIES.items():
                if self._media[kind] == "off" or kind not in receipts:
                    continue
                sent = self._media["videoFrames" if kind == "camera" else "audioPackets"]
                data = receipts[kind]
                if data["received"] <= sent and data["delivered"] + data["dropped"] <= data["received"]:
                    if data["delivered"] < self._media[prefix + "Delivered"] or data["dropped"] < self._media[prefix + "Dropped"]:
                        continue
                    self._media[prefix + "Delivered"] = data["delivered"]
                    self._media[prefix + "Dropped"] = data["dropped"]
                    if kind == "microphone":
                        self._media["audioReceived"] = max(self._media["audioReceived"], data["received"])
                        reasons = {field: data.get(key) for key, field in _AUDIO_DROP_REASONS.items()}
                        if (all(type(value) is int and value >= self._media[field]
                                for field, value in reasons.items())
                                and sum(reasons.values()) == data["dropped"]):
                            self._media.update(reasons)
                    layer = prefix + "Layer"
                    if data["ready"] and data.get("deliveryLayer") in DELIVERY_LAYERS[layer]:
                        self._media[layer] = data["deliveryLayer"]

    def _wait_for_peer(self) -> Optional[_Peer]:
        deadline = time.monotonic() + _CONNECT_TIMEOUT
        while not self._cancel.is_set():
            with self._state:
                if self._peer is not None:
                    return self._peer
            if time.monotonic() >= deadline:
                raise _StreamError("stream_not_connected", "The simulator media plugin did not connect.")
            self._cancel.wait(_POLL)
        return None

    def _check_peer(self, peer: _Peer) -> None:
        with self._state:
            if self._peer is peer:
                return
        raise _StreamError("stream_disconnected", "The simulator media plugin disconnected.")

    def _lease_devices(self, kinds: tuple, leases: ExitStack) -> list:
        if not kinds:
            return []
        lock_dir = _home() / "live-host"
        lock_dir.mkdir(parents=True, exist_ok=True)
        fds = []
        for kind in kinds:
            fd = os.open(lock_dir / (kind + ".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            leases.callback(os.close, fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise _StreamError("device_busy", f"The {kind} is in use by another session.") from None
            fds.append(fd)
        return fds

    def _run(self, config: dict) -> None:
        peer = None
        failure = None
        physical = tuple(kind for kind in _MODALITIES if config[kind] == "device")
        try:
            peer = self._wait_for_peer()
            if peer is None:
                return
            deadline = time.monotonic() + _READY_TIMEOUT
            while physical and not self._cancel.is_set():
                self._check_peer(peer)
                receipts = self._receipts(peer)
                if all(receipts.get(kind, {}).get("ready") for kind in physical):
                    break
                if time.monotonic() >= deadline:
                    raise _StreamError("media_not_ready", "The app did not subscribe to the selected device inputs.")
                self._cancel.wait(_POLL)
            if self._cancel.is_set():
                return
            with ExitStack() as leases:
                fds = self._lease_devices(physical, leases)
                self._forward(peer, config, physical, fds)
        except _StreamError as error:
            failure = error.payload
        except (OSError, ValueError, subprocess.SubprocessError):
            failure = {"code": "live_host_failed", "message": "The live host failed."}
        finally:
            self._disconnect(peer)
            with self._state:
                self._media["active"] = False
                if failure is not None and not self._cancel.is_set():
                    self._media["error"] = failure

    def _forward(self, peer: _Peer, config: dict, physical: tuple, fds: list) -> None:
        command = [str(self._host), "stream", "--camera", config["camera"],
                   "--microphone", config["microphone"], "--seconds", str(config["duration"]),
                   "--fps", str(config["fps"]), "--tone", str(config["tone"]), "--seed", str(config["seed"])]
        if physical:
            command.append("--allow-device")
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=_producer_env(), start_new_session=True, pass_fds=tuple(fds))
        try:
            self._copy_records(proc, peer, config, physical)
        finally:
            try:
                _stop_process(proc)
            finally:
                proc.stdout.close()
                proc.stderr.close()
                self._update_counts(self._receipts(peer))

    def _copy_records(self, proc: subprocess.Popen, peer: _Peer, config: dict, physical: tuple) -> None:
        out, err = proc.stdout.fileno(), proc.stderr.fileno()
        # The host can request permission for each physical modality before camera startup.
        deadline = time.monotonic() + _HOST_START_TIMEOUT + len(physical) * 30
        pipes = [out, err]
        stderr = bytearray()
        buffer = bytearray()
        needed = 5
        frame_count = None
        next_check = 0.0
        started = False
        while out in pipes and not self._cancel.is_set():
            self._check_peer(peer)
            now = time.monotonic()
            if now >= deadline:
                raise _StreamError("live_host_timeout", "The live host did not finish streaming in time.")
            if now >= next_check:
                receipts = self._receipts(peer)
                self._update_counts(receipts)
                if any(not receipts.get(kind, {}).get("ready") for kind in physical):
                    raise _StreamError("media_not_ready", "The app stopped subscribing to a selected device input.")
                next_check = now + 0.1
            readable, _, _ = select.select(pipes, (), (), _POLL)
            if err in readable:
                data = os.read(err, _MAX_RECEIPT)
                if not data:
                    pipes.remove(err)
                stderr.extend(data[:_MAX_RECEIPT - len(stderr)])
            if out not in readable:
                continue
            data = os.read(out, min(65536, needed - len(buffer)))
            if not data:
                pipes.remove(out)
                break
            buffer.extend(data)
            if len(buffer) < needed:
                continue
            if needed == 5:
                tag, size = struct.unpack(">cI", buffer)
                valid_size = (tag == b"V" and size == _VIDEO_BYTES) or (
                    tag == b"A" and 2 <= size <= 32000 and size % 2 == 0
                )
                if not valid_size or config[_TRACKS[tag][0]] == "off":
                    raise _StreamError("invalid_stream_frame", "The live host sent an invalid media record.")
                frame_count = _TRACKS[tag][1]
                needed = 5 + size
                continue
            if self._cancel.is_set():
                return
            try:
                peer.socket.sendall(buffer)
            except OSError:
                raise _StreamError("stream_write_failed", "The media plugin stopped receiving frames.") from None
            with self._state:
                if not started:
                    start = time.time()
                    self._media.update(startedAt=start, endsAt=start + config["duration"])
                self._media[frame_count] += 1
            if not started:
                started = True
                # Allow a blocked record, the bounded host audio flush, and
                # device shutdown to complete after the capture window.
                deadline = time.monotonic() + config["duration"] + 8
            needed = 5
            buffer.clear()
        if self._cancel.is_set():
            return
        code = proc.wait(timeout=0.5)
        if err in pipes and select.select((err,), (), (), 0)[0]:
            stderr.extend(os.read(err, _MAX_RECEIPT - len(stderr)))
        if code:
            try:
                detail = json.loads(stderr)
                host_code = detail["code"]
                message = _HOST_ERRORS[host_code]
            except (ValueError, KeyError, TypeError, RecursionError):
                host_code, message = "live_host_failed", "The live host failed."
            raise _StreamError(host_code, message)
        if buffer:
            raise _StreamError("invalid_stream_frame", "The live host ended with an incomplete media record.")
        if stderr and config["microphone"] != "off":
            try:
                dropped = json.loads(stderr).get("audioHostDropped")
            except (ValueError, AttributeError, RecursionError):
                dropped = None
            if type(dropped) is int and 0 < dropped <= 2**53 - 1:
                with self._state:
                    self._media["audioHostDropped"] = dropped
        self._drain(peer, config)

    def _drain(self, peer: _Peer, config: dict) -> None:
        expected = [prefix + "Delivered" for kind, prefix in _MODALITIES.items() if config[kind] != "off"]
        deadline = time.monotonic() + _DRAIN_TIMEOUT
        while not self._cancel.is_set():
            self._update_counts(self._receipts(peer))
            with self._state:
                received_each = all(self._media[key] > 0 for key in expected)
                accounted = (
                    self._media["videoDelivered"] + self._media["videoDropped"] == self._media["videoFrames"]
                    and self._media["audioDelivered"] + self._media["audioDropped"] == self._media["audioPackets"]
                )
            if received_each and accounted:
                return
            if time.monotonic() >= deadline:
                if received_each:
                    raise _StreamError("media_receipts_incomplete", "The app did not confirm all media records.")
                raise _StreamError("media_not_delivered", "The app did not receive all selected media types.")
            self._cancel.wait(_POLL)
