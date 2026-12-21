"""Private, project-local storage for frozen review frames and cards."""

from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import time

from .extension_api import Fault


_ID = re.compile(r"[a-f0-9]{32}")
_FINGERPRINT = re.compile(r"[a-f0-9]{64}")
_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_VERIFICATION_VARIANT = re.compile(r"verification-[1-9][0-9]{0,15}")
_STATES = frozenset(("draft", "pending", "working", "needsEvidence", "recheck", "confirmed"))
_PATCH_FIELDS = frozenset(("state", "history", "verification", "scenario", "baseline", "assignee",
                           "expected", "attempts", "reason", "claimId"))
_FRAME_FIELDS = frozenset(("mimeType", "width", "height", "unit", "capturedAt",
                           "consistency", "truncated"))
_INLINE_IMAGE_FIELDS = frozenset(("base64", "database64", "imagebase64", "screenshotbase64",
                                  "imagedata", "screenshotdata"))

_DATABASE = "review.sqlite3"
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_PNG = b"\x89PNG\r\n\x1a\n"
_JPEG = b"\xff\xd8\xff"
_JSON_LIMIT = 1 << 20
_ORIGINAL_LIMIT = 8 << 20
_MARKED_LIMIT = 16 << 20
_DATABASE_LIMIT = 512 << 20
_FRAME_LIMIT = 16
_FRAME_TTL = 15 * 60 * 1000
_MAX_INTEGER = (1 << 53) - 1
_SCHEMA = (
    """CREATE TABLE frames (
        id TEXT PRIMARY KEY, expires INTEGER NOT NULL, record BLOB NOT NULL,
        mime TEXT NOT NULL, digest TEXT NOT NULL, image BLOB NOT NULL
    )""",
    """CREATE TABLE cards (
        number INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
        revision INTEGER NOT NULL, state TEXT NOT NULL, record BLOB NOT NULL
    )""",
    "CREATE INDEX card_state_number ON cards (state, number DESC)",
    """CREATE TABLE images (
        card TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
        variant TEXT NOT NULL, mime TEXT NOT NULL, digest TEXT NOT NULL, image BLOB NOT NULL,
        PRIMARY KEY (card, variant)
    )""",
    """CREATE TABLE requests (
        id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, receipt BLOB
    )""",
)


def _invalid(message):
    return Fault("INVALID_ARGUMENTS", message, 2)


def _unavailable():
    return Fault("REVIEW_UNAVAILABLE", "Private review storage is unavailable.")


def _missing_frame():
    return Fault("FRAME_NOT_FOUND", "Review frame is missing or expired.")


def _missing_card():
    return Fault("REVIEW_NOT_FOUND", "Review card or evidence does not exist in this project.")


def _conflict(message):
    return Fault("REVIEW_CONFLICT", message)


def _milliseconds():
    return time.time_ns() // 1_000_000


def _valid(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def _positive(value):
    return type(value) is int and 0 < value <= _MAX_INTEGER


def _state(value):
    return type(value) is str and value in _STATES


def _json_value(value, depth=0):
    if depth > 64:
        raise ValueError
    if type(value) is dict:
        for key, item in value.items():
            if type(key) is not str or key.casefold() in _INLINE_IMAGE_FIELDS:
                raise ValueError
            _json_value(item, depth + 1)
    elif type(value) in (list, tuple):
        for item in value:
            _json_value(item, depth + 1)
    elif type(value) is str and (len(value) > _JSON_LIMIT or
                                 value.startswith(("data:image/", "iVBORw0KGgo", "/9j/"))):
        raise ValueError


def _pack(record):
    """Bound JSON metadata and keep inline image encodings out of it."""
    if type(record) is not dict:
        raise _invalid("Review metadata must be a JSON object.")
    try:
        _json_value(record)
        data = bytearray()
        encoder = json.JSONEncoder(ensure_ascii=True, allow_nan=False, separators=(",", ":"))
        for chunk in encoder.iterencode(record):
            if len(data) + len(chunk) > _JSON_LIMIT:
                raise ValueError
            data.extend(chunk.encode("ascii"))
        return bytes(data)
    except (TypeError, ValueError, RecursionError, OverflowError):
        raise _invalid("Review metadata must be bounded JSON without inline image data.") from None


def _unpack(data):
    try:
        if type(data) is not bytes or len(data) > _JSON_LIMIT:
            raise ValueError
        record = json.loads(data)
        if type(record) is not dict:
            raise ValueError
        return record
    except (ValueError, RecursionError):
        raise _unavailable() from None


def _mime(image):
    if image.startswith(_PNG):
        return "image/png"
    if image.startswith(_JPEG):
        return "image/jpeg"
    return None


def _image_meta(image, *, png_only=False):
    if type(image) is not bytes or not 0 < len(image) <= (_MARKED_LIMIT if png_only else _ORIGINAL_LIMIT):
        raise _invalid("Review image exceeds its byte limit or is missing.")
    mime = _mime(image)
    if not mime or (png_only and mime != "image/png"):
        raise _invalid("Review image has an unsupported format.")
    return mime, sha256(image).hexdigest()


def _check_image(row, *, png_only=False):
    mime, digest, image = row
    try:
        actual = _image_meta(image, png_only=png_only)
    except Fault:
        raise _unavailable() from None
    if actual != (mime, digest):
        raise _unavailable()
    return mime, image


def _trusted_directory(fd, *, private=False):
    info = os.fstat(fd)
    mode = stat.S_IMODE(info.st_mode)
    if private:
        if info.st_uid != os.geteuid() or mode != 0o700:
            raise _unavailable()
    elif info.st_uid not in (0, os.geteuid()) or (mode & 0o022 and not mode & stat.S_ISVTX):
        raise _unavailable()


def _open_directory(parent, name, *, create):
    try:
        return os.open(name, _DIRECTORY_FLAGS, dir_fd=parent)
    except FileNotFoundError:
        if not create:
            raise
    try:
        os.mkdir(name, mode=0o700, dir_fd=parent)
    except FileExistsError:
        pass
    return os.open(name, _DIRECTORY_FLAGS, dir_fd=parent)


@contextmanager
def _review_directory(home, *, create):
    if not home.is_absolute() or home.anchor != "/" or ".." in home.parts or home == Path("/"):
        raise _unavailable()
    directory = os.open(home.anchor, _DIRECTORY_FLAGS)
    try:
        _trusted_directory(directory)
        for part in (*home.parts[1:], "reviews"):
            try:
                child = _open_directory(directory, part, create=create)
            except FileNotFoundError:
                yield None
                return
            os.close(directory)
            directory = child
            _trusted_directory(directory)
        _trusted_directory(directory, private=True)
        yield directory
    finally:
        os.close(directory)


def _private_file(directory, name, *, create=False):
    if create:
        try:
            fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
        except FileExistsError:
            pass
        else:
            os.close(fd)
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600):
        raise _unavailable()
    return info


def _check_database_path(path, directory, initial):
    if (not os.path.samestat(os.stat(path.parent, follow_symlinks=False), os.fstat(directory))
            or not os.path.samestat(os.stat(path, follow_symlinks=False), initial)):
        raise _unavailable()


class Store:
    """Local review data rooted at an already selected project's Engine.root."""

    def __init__(self, home: Path):
        self.home = Path(home)

    @contextmanager
    def _database(self, *, write=False, create=False):
        path = self.home / "reviews" / _DATABASE
        try:
            with _review_directory(self.home, create=create) as directory:
                if directory is None:
                    yield None
                    return
                # The directory descriptor also fences database creation and
                # the filesystem checks around SQLite's path-based open.
                fcntl.flock(directory, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
                _private_file(directory, _DATABASE + "-journal")
                for suffix in ("-wal", "-shm"):
                    if _private_file(directory, _DATABASE + suffix) is not None:
                        raise _unavailable()
                initial = _private_file(directory, _DATABASE, create=create)
                if initial is None:
                    yield None
                    return
                _check_database_path(path, directory, initial)
                mode = "rw" if write else "ro"
                db = sqlite3.connect(f"{path.as_uri()}?mode={mode}", timeout=5, isolation_level=None, uri=True)
                try:
                    _check_database_path(path, directory, initial)
                    db.execute("PRAGMA temp_store=MEMORY")
                    if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                        raise _unavailable()
                    if write:
                        db.execute("PRAGMA foreign_keys=ON")
                        db.execute("PRAGMA secure_delete=ON")
                        page_size = db.execute("PRAGMA page_size").fetchone()[0]
                        db.execute(f"PRAGMA max_page_count={_DATABASE_LIMIT // page_size}")
                    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    version = db.execute("PRAGMA user_version").fetchone()[0]
                    if version == 0 and write:
                        for definition in _SCHEMA:
                            db.execute(definition)
                        db.execute("PRAGMA user_version=1")
                        version = 1
                    if version not in (0, 1):
                        raise _unavailable()
                    yield db if version == 1 else None
                    db.execute("COMMIT")
                finally:
                    db.close()
        except (OSError, sqlite3.Error):
            raise _unavailable() from None

    @staticmethod
    def _frozen(db, frame_id):
        row = None if db is None else db.execute(
            "SELECT record, mime, digest, image FROM frames WHERE id=? AND expires>?",
            (frame_id, _milliseconds()),
        ).fetchone()
        if row is None:
            raise _missing_frame()
        return _unpack(row[0]), _check_image(row[1:])

    def put_frame(self, frame, image):
        """Cache a bounded freeze for up to fifteen minutes."""
        record = _pack(frame)
        mime, digest = _image_meta(image)
        if frame.get("mimeType", mime) != mime or "frameId" in frame:
            raise _invalid("Review frame metadata does not match its image.")
        frame_id = secrets.token_hex(16)
        with self._database(write=True, create=True) as db:
            now = _milliseconds()
            db.execute("DELETE FROM frames WHERE expires<=?", (now,))
            db.execute(
                "INSERT INTO frames(id,expires,record,mime,digest,image) VALUES(?,?,?,?,?,?)",
                (frame_id, now + _FRAME_TTL, record, mime, digest, image),
            )
            db.execute(
                "DELETE FROM frames WHERE rowid IN (SELECT rowid FROM frames ORDER BY rowid DESC LIMIT -1 OFFSET ?)",
                (_FRAME_LIMIT,),
            )
        return frame_id

    def frame(self, frame_id):
        if not _valid(_ID, frame_id):
            raise _missing_frame()
        with self._database() as db:
            frame, (_, image) = self._frozen(db, frame_id)
            return frame, image

    def release(self, frame_id):
        if not _valid(_ID, frame_id):
            raise _missing_frame()
        with self._database() as db:
            if db is None or not db.execute("SELECT 1 FROM frames WHERE id=?", (frame_id,)).fetchone():
                return
        with self._database(write=True) as db:
            db.execute("DELETE FROM frames WHERE id=? OR expires<=?", (frame_id, _milliseconds()))

    def create(self, frame_id, record, marked):
        if not _valid(_ID, frame_id):
            raise _missing_frame()
        card = _unpack(_pack(record))
        if card.get("state") not in ("draft", "pending"):
            raise _invalid("A review card must start as draft or pending.")
        marked_mime, marked_digest = _image_meta(marked, png_only=True)
        with self._database(write=True) as db:
            frozen, (mime, image) = self._frozen(db, frame_id)
            frame = card.get("frame")
            if (type(frame) is not dict or frame.get("frameId") != frame_id
                    or set(frame) - (_FRAME_FIELDS | {"frameId"})
                    or any(frame[key] != frozen.get(key) for key in frame if key != "frameId")
                    or any(key not in card or key not in frozen or card[key] != frozen[key]
                           for key in ("device", "build", "context"))):
                raise _invalid("Review card metadata does not match its frozen frame.")
            card_id = secrets.token_hex(16)
            now = _milliseconds()
            original_digest = sha256(image).hexdigest()
            cursor = db.execute(
                "INSERT INTO cards(id,revision,state,record) VALUES(?,1,?,?)",
                (card_id, card["state"], b""),
            )
            card.update(cardId=card_id, number=cursor.lastrowid, createdAt=now, updatedAt=now,
                        revision=1, ref=f"touchrig://review/{card_id}",
                        originalDigest=original_digest, markedDigest=marked_digest)
            db.execute("UPDATE cards SET record=? WHERE id=?", (_pack(card), card_id))
            db.executemany("INSERT INTO images VALUES(?,?,?,?,?)", (
                (card_id, "original", mime, original_digest, image),
                (card_id, "marked", marked_mime, marked_digest, marked),
            ))
            db.execute("DELETE FROM frames WHERE id=? OR expires<=?", (frame_id, now))
        return card

    @staticmethod
    def _card(db, card_id):
        row = None if db is None else db.execute("SELECT record FROM cards WHERE id=?", (card_id,)).fetchone()
        if row is None:
            raise _missing_card()
        return _unpack(row[0])

    def get(self, card_id):
        if not _valid(_ID, card_id):
            raise _missing_card()
        with self._database() as db:
            return self._card(db, card_id)

    def image(self, card_id, variant="marked"):
        if not _valid(_ID, card_id):
            raise _missing_card()
        if variant not in ("marked", "original") and not _valid(_VERIFICATION_VARIANT, variant):
            raise _invalid("Review evidence variant is invalid.")
        with self._database() as db:
            card = self._card(db, card_id)
            row = db.execute(
                "SELECT mime,digest,image FROM images WHERE card=? AND variant=?", (card_id, variant),
            ).fetchone()
            if row is None:
                raise _missing_card()
            if variant in ("marked", "original") and row[1] != card.get(variant + "Digest"):
                raise _unavailable()
            return _check_image(row, png_only=variant != "original")

    def cards(self, states=None, limit=50, before=None, *, platform=None):
        if not _positive(limit) or limit > 100 or (before is not None and not _positive(before)):
            raise _invalid("Review list page is invalid.")
        filters, args = [], []
        if platform is not None:
            if platform not in ("ios", "android"):
                raise _invalid("Review platform is invalid.")
            filters.append("json_extract(CAST(record AS TEXT), '$.device.platform')=?")
            args.append(platform)
        if states is not None:
            if type(states) is str:
                states = (states,)
            if type(states) not in (list, tuple, set, frozenset) or len(states) > len(_STATES):
                raise _invalid("Review list states are invalid.")
            if any(not _state(state) for state in states):
                raise _invalid("Review list states are invalid.")
            if not states:
                return []
            filters.append("state IN (" + ",".join("?" for _ in states) + ")")
            args.extend(states)
        if before is not None:
            filters.append("number < ?")
            args.append(before)
        where = " WHERE " + " AND ".join(filters) if filters else ""
        with self._database() as db:
            if db is None:
                return []
            rows = db.execute(f"SELECT record FROM cards{where} ORDER BY number DESC LIMIT ?", (*args, limit))
            return [_unpack(row[0]) for row in rows]

    @staticmethod
    def _current(db, card_id, revision):
        card = Store._card(db, card_id)
        if card["revision"] != revision:
            raise _conflict("Review card revision has changed.")
        return card

    def update(self, card_id, revision, patch, *, evidence=None, consume=None):
        if not _valid(_ID, card_id):
            raise _missing_card()
        if not _positive(revision):
            raise _invalid("Review card revision is invalid.")
        changes = _unpack(_pack(patch))
        if set(changes) - _PATCH_FIELDS or ("state" in changes and not _state(changes["state"])):
            raise _invalid("Review patch changes an unsupported field or state.")
        evidence_meta = _image_meta(evidence, png_only=True) if evidence is not None else None
        with self._database(write=True) as db:
            card = self._current(db, card_id, revision)
            if consume is not None:
                if evidence_meta is None or not _valid(_ID, consume):
                    raise _invalid("A frozen verification frame and image must be saved together.")
                self._frozen(db, consume)
                db.execute("DELETE FROM frames WHERE id=?", (consume,))
            if "expected" in changes and card["state"] != "draft":
                raise _conflict("Review expectations can only be edited on a draft.")
            if changes.get("state") == "draft" and card["state"] != "draft":
                raise _conflict("Only an existing draft can remain a draft.")
            card.update(changes, revision=revision + 1, updatedAt=max(_milliseconds(), card["updatedAt"]))
            if evidence_meta is not None:
                variant = f"verification-{revision + 1}"
                verification = card.get("verification")
                if type(verification) is not dict:
                    raise _invalid("Verification evidence requires verification metadata.")
                verification.update(imageDigest=evidence_meta[1], imageVariant=variant)
                db.execute("INSERT INTO images VALUES(?,?,?,?,?)", (card_id, variant, *evidence_meta, evidence))
            db.execute("UPDATE cards SET record=?,revision=?,state=? WHERE id=?",
                       (_pack(card), card["revision"], card["state"], card_id))
        return card

    def discard(self, card_id, revision):
        if not _valid(_ID, card_id):
            raise _missing_card()
        if not _positive(revision):
            raise _invalid("Review card revision is invalid.")
        with self._database(write=True) as db:
            card = self._current(db, card_id, revision)
            if card["state"] != "draft":
                raise _conflict("Only a draft review card can be discarded.")
            db.execute("DELETE FROM cards WHERE id=?", (card_id,))

    def once(self, request_id, fingerprint, callback):
        """Claim a request durably and return the completed receipt on retry."""
        if not _valid(_REQUEST_ID, request_id) or not _valid(_FINGERPRINT, fingerprint) or not callable(callback):
            raise _invalid("Review request identity is invalid.")
        with self._database(write=True, create=True) as db:
            row = db.execute("SELECT fingerprint,receipt FROM requests WHERE id=?", (request_id,)).fetchone()
            if row is not None:
                if row[0] != fingerprint:
                    raise Fault("REQUEST_CONFLICT", "Review request ID already has different arguments.")
                if row[1] is None:
                    raise Fault("REQUEST_IN_PROGRESS", "Review request has no completed receipt.")
                return _unpack(row[1])
            db.execute("INSERT INTO requests(id,fingerprint) VALUES(?,?)", (request_id, fingerprint))
        receipt = _pack(callback())
        with self._database(write=True) as db:
            db.execute("UPDATE requests SET receipt=? WHERE id=?", (receipt, request_id))
        return _unpack(receipt)
