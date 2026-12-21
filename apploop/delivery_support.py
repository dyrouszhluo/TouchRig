"""Private release state, administrator profiles, and immutable Git inputs."""

import fcntl
import hashlib
import json
import os
import re
import selectors
import signal
import stat
import subprocess
import tarfile
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from .process_control import signal_group
from .extension_api import Fault

ADMIN_CONFIG = Path("/private/etc/apploop/delivery.json")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
GIT = "/usr/bin/git"


def fail(code, message, status=4):
    raise Fault(code, message, status)


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def sha(value):
    return hashlib.sha256(value).hexdigest()


def file_sha(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def checked_path(value):
    if not isinstance(value, str):
        fail("DELIVERY_CONFIG", "Expected a repository-relative path.", 2)
    path = PurePosixPath(value)
    if (path.is_absolute() or not path.parts or ".." in path.parts
            or "\\" in value or any(ord(c) < 32 for c in value)
            or any(part.casefold() == ".git" for part in path.parts)):
        fail("DELIVERY_CONFIG", "Expected a safe repository-relative path.", 2)
    return path


def decode(raw, code="DELIVERY_CONFIG"):
    try:
        value = json.loads(raw)
    except (UnicodeError, ValueError):
        fail(code, "Invalid delivery JSON.")
    if not isinstance(value, dict):
        fail(code, "Expected a delivery JSON object.")
    return value


def trusted_file(value, executable=False):
    if not isinstance(value, str) or not Path(value).is_absolute():
        fail("DELIVERY_CONFIG", "Administrator files require absolute paths.", 2)
    path = Path(value)
    if ".." in path.parts:
        fail("DELIVERY_CONFIG", "Administrator files require canonical paths.", 2)
    try:
        for component in (path, *path.parents):
            info = component.lstat()
            if (stat.S_ISLNK(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022):
                fail("DELIVERY_CONFIG", "Administrator files and ancestors must be root-owned and immutable to non-root users.", 2)
        if not path.is_file() or executable and not os.access(path, os.X_OK):
            fail("DELIVERY_CONFIG", "Administrator file is missing or cannot be executed.", 2)
    except OSError:
        fail("DELIVERY_CONFIG", "Administrator file is unavailable.", 3)
    return path


def load_profile(project, name):
    if not isinstance(name, str) or not LABEL.fullmatch(name):
        fail("DELIVERY_CONFIG", "Invalid release profile name.", 2)
    try:
        admin = trusted_file(str(ADMIN_CONFIG))
        with admin.open("rb") as source:
            raw = source.read(1024 * 1024 + 1)
    except OSError:
        fail("DELIVERY_CONFIG", "Administrator release configuration is unavailable.", 3)
    if len(raw) > 1024 * 1024:
        fail("DELIVERY_CONFIG", "Administrator release configuration is too large.", 2)
    profiles = decode(raw).get("profiles")
    profile = profiles.get(name) if isinstance(profiles, dict) else None
    if not isinstance(profile, dict) or profile.get("project") != str(project.resolve()):
        fail("DELIVERY_CONFIG", "No administrator release profile for this repository.", 3)
    result = dict(profile)
    for key in ("destination", "bundleId"):
        if not isinstance(profile.get(key), str) or not LABEL.fullmatch(profile[key]):
            fail("DELIVERY_CONFIG", "Administrator destination and bundle ID are required.", 2)
    mode = profile.get("mode")
    platform = profile.get("platform")
    if mode not in ("production", "sandbox") or platform not in ("ios", "android"):
        fail("DELIVERY_CONFIG", "Administrator mode and platform are required.", 2)
    if mode == "production":
        pin = profile.get("candidatePolicySha256")
        if not isinstance(pin, str) or not DIGEST.fullmatch(pin):
            fail("DELIVERY_CONFIG", "Production delivery requires an administrator candidate policy fingerprint.", 2)
    timeout = profile.get("timeout", 1200)
    if type(timeout) is not int or not 1 <= timeout <= 3600:
        fail("DELIVERY_CONFIG", "Administrator timeout must be 1 through 3600 seconds.", 2)
    result["timeout"] = timeout
    keys = ["verifier", "distributor"]
    if mode == "sandbox":
        keys.append("signer")
    elif platform == "android":
        keys.append("gradle")
        kind = profile.get("artifactKind")
        if kind == "apk":
            tools = ("apksigner", "aapt2")
        elif kind == "aab":
            tools = ("bundletool", "java", "keytool", "jarsigner", "androidTrustStore")
        else:
            fail("DELIVERY_CONFIG", "Select an APK or AAB release output.", 2)
        result["tools"] = {key: str(trusted_file(profile.get(key), executable=key not in ("bundletool", "androidTrustStore")))
                           for key in tools}
    else:
        keys.append("xcodebuild")
    if "observer" in profile:
        keys.append("observer")
    if mode == "production" and "publishVerifier" in profile:
        keys.append("publishVerifier")
    for key in keys:
        result[key] = str(trusted_file(profile.get(key), executable=True))
    if "publishVerifier" in keys and any(
        os.path.samefile(result["publishVerifier"], result[key]) for key in ("verifier", "distributor")
    ):
        fail("DELIVERY_CONFIG", "Publish proof requires an independent administrator verifier.", 2)
    files = [result[key] for key in keys] + list(result.get("tools", {}).values())
    if mode == "production" and platform == "ios":
        sources = profile.get("provisioningFiles")
        if not isinstance(sources, list) or not sources:
            fail("DELIVERY_CONFIG", "Administrator iOS provisioning files are required.", 2)
        result["provisioningFiles"] = [str(trusted_file(source)) for source in sources]
        files.extend(result["provisioningFiles"])
    if any(Path(path).is_relative_to(project.resolve()) for path in files):
        fail("DELIVERY_CONFIG", "Administrator executables must live outside the release repository.", 2)
    result["fingerprint"] = sha(encode([result, {path: file_sha(Path(path)) for path in files}]))
    return result


def write_json(path, value):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        name = out.name
        try:
            out.write(encode(value))
            out.flush()
            os.fsync(out.fileno())
            os.replace(name, path)
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            if os.path.exists(name):
                os.unlink(name)


def read_json(path):
    return decode(path.read_bytes(), "DELIVERY_STATE")


@contextmanager
def locked(home):
    base = home / "delivery"
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    metadata = base.lstat()
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077:
        fail("DELIVERY_STATE", "Release state requires a private directory owned by the caller.", 2)
    with os.fdopen(os.open(base / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fail("DELIVERY_BUSY", "Another release operation is running. Retry after it finishes.", 3)
        yield base


def environment(private_dir):
    return {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(private_dir),
        "TMPDIR": str(private_dir), "LANG": "C", "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1",
    }


def adapter_command(profile, argv, cwd, code, *, env, limit=0):
    if profile["mode"] == "sandbox":
        # Production adapters are administrator-managed. Sandbox adapters cannot
        # open network connections even if their configuration points at one.
        argv = ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)(deny network*)", *argv]
    return command(argv, cwd, profile["timeout"], code, env=env, limit=limit)


def command(argv, cwd, timeout, code, *, env, limit=0, output=None):
    """Run an explicit command, cap captured stdout and never expose stderr."""
    proc = None
    try:
        proc = subprocess.Popen(
            argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdout=subprocess.PIPE if limit else (output if output is not None else subprocess.DEVNULL),
            start_new_session=True,
        )
        deadline = time.monotonic() + timeout
        data = bytearray()
        if limit:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise subprocess.TimeoutExpired(argv, timeout)
                    chunk = os.read(proc.stdout.fileno(), min(65536, limit + 1 - len(data)))
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > limit:
                        fail(code, "A release command exceeded its output limit.")
        status = proc.wait(timeout=max(0, deadline - time.monotonic()))
        if status:
            fail(code, "A release command returned failure.")
        return bytes(data)
    except subprocess.TimeoutExpired:
        fail(code, "A release command exceeded its time limit.")
    except OSError:
        fail(code, "A required release command could not be started.")
    finally:
        if proc is not None:
            # Adapters can leave descendants using the scratch directory.
            # Completed read-only Git queries have no work left to cancel.
            try:
                signal_group(proc, signal.SIGKILL, descendants=argv[0] != GIT)
                proc.wait()
            finally:
                if proc.stdout is not None:
                    proc.stdout.close()


def git(project, *args, output=None):
    return command([GIT, "-c", "core.fsmonitor=false", "-C", str(project), *args],
                   project, 90, "DELIVERY_GIT", env=environment(Path("/var/empty")),
                   limit=0 if output is not None else 16 * 1024 * 1024, output=output)


def clean_commit(project, commit):
    if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
        fail("DELIVERY_COMMIT", "Provide a full lowercase Git commit ID.", 2)
    root = git(project, "rev-parse", "--show-toplevel").rstrip(b"\n")
    if Path(os.fsdecode(root)).resolve() != project.resolve():
        fail("DELIVERY_COMMIT", "Select the repository root for delivery.", 2)
    if git(project, "rev-parse", "--verify", "HEAD^{commit}").strip() != commit.encode():
        fail("DELIVERY_COMMIT", "The requested commit must be the checked-out HEAD.", 2)
    if git(project, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none"):
        fail("DELIVERY_DIRTY", "Commit or remove working tree changes before delivery.", 2)
    if any(line[:1] != b"H" for line in git(project, "ls-files", "-v", "-z").split(b"\0") if line):
        fail("DELIVERY_DIRTY", "Delivery requires a complete index with no hidden file state.", 2)
    return git(project, "rev-parse", commit + "^{tree}").strip().decode("ascii")


def snapshot(project, commit, dest):
    """Extract a Git commit and verify every exported blob and its executable bit."""
    tree = {}
    for line in git(project, "ls-tree", "-rz", "--full-tree", commit).split(b"\0"):
        if not line:
            continue
        info, name = line.split(b"\t", 1)
        mode, kind, blob = info.split()
        if kind != b"blob" or mode not in (b"100644", b"100755"):
            fail("DELIVERY_SNAPSHOT", "Delivery snapshots require regular Git blobs with no symlinks or submodules.", 2)
        path = checked_path(os.fsdecode(name)).as_posix()
        tree[path] = (mode, blob.decode("ascii"))
    dest.mkdir(mode=0o700)
    with tempfile.TemporaryFile(dir=dest.parent) as archive:
        git(project, "archive", "--format=tar", commit, output=archive)
        archive.seek(0)
        total = 0
        with tarfile.open(fileobj=archive, mode="r|") as contents:
            for member in contents:
                total += member.size
                if total > 8 * 1024 ** 3:
                    fail("DELIVERY_SNAPSHOT", "The reviewed Git snapshot exceeds its size limit.", 2)
                path = checked_path(member.name)
                target = dest.joinpath(*path.parts)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                entry = tree.pop(path.as_posix(), None)
                if not member.isfile() or entry is None:
                    fail("DELIVERY_SNAPSHOT", "Unexpected entry in the Git snapshot.")
                mode, blob = entry
                digest = hashlib.new("sha1" if len(blob) == 40 else "sha256")
                digest.update(f"blob {member.size}\0".encode())
                target.parent.mkdir(parents=True, exist_ok=True)
                with contents.extractfile(member) as source, target.open("xb") as out:
                    for chunk in iter(lambda: source.read(1024 * 1024), b""):
                        digest.update(chunk)
                        out.write(chunk)
                if digest.hexdigest() != blob:
                    fail("DELIVERY_SNAPSHOT", "Git archive does not match the reviewed tree.")
                target.chmod(0o700 if mode == b"100755" else 0o600)
    if tree:
        fail("DELIVERY_SNAPSHOT", "Git archive omitted tracked files.")
