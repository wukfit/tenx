#!/usr/bin/env python3
"""TenX record store and its CLI.

One place for everything TenX keeps between sessions: phase records, approvals
and reviews (stored as exact bytes plus their SHA-256), the current issue, driver
state, subtask claims and an event log. Skills and the gate hook use only this
module or its CLI, never raw paths, so the backend can change without touching
them.

Backends implement the private ``_``-prefixed methods of ``Backend``. Validation,
digest checks and claim rules live in ``Backend`` itself, so a new backend (for
example a database) gets them for free. Only the file-system backend exists today.

Choosing a backend: ``TENX_STORE`` (or ``--store``) is either an absolute path or a
``file://`` URL. When unset, the store lives at ``$XDG_DATA_HOME/tenx/store``
(default ``~/.local/share/tenx/store``), outside every worktree.

Keys: records belong to a repository, keyed on first write by its ``origin`` remote
URL when it has one and otherwise by its shared git directory, so every worktree and
clone of one repository sees the same records and deleting a worktree loses nothing.
The current issue belongs to one worktree, so parallel sessions in different
worktrees never switch each other's issue. On first write both keys are pinned in
small anchor files inside the git directory (``tenx-store-repo-key`` in the shared
git dir, ``tenx-store-worktree-key`` in the worktree's own git dir). After that,
renaming or re-pointing a remote, moving a worktree or renaming the checkout keeps
the same keys. A worktree removed and re-added under the same name gets a new key.

CLI exit codes: 0 success; 1 not found, claim held or import conflict; 2 bad
usage or invalid name; 3 store unavailable or failed integrity check.

Python 3.9+, standard library only.
"""

from __future__ import annotations

import abc
import argparse
import contextlib
import datetime
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Optional

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None  # type: ignore[assignment]

# Always used with fullmatch: "$" alone would also accept a trailing newline.
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
DIGEST_RE = re.compile(r"[0-9a-f]{64}")
EVENT_TYPE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")

# Claim leases are bounded so expiry times stay finite and comparable.
MAX_LEASE_SECONDS = 7 * 24 * 3600

REPO_ANCHOR = "tenx-store-repo-key"
IMPORTED_MARKER = "IMPORTED"
WORKTREE_ANCHOR = "tenx-store-worktree-key"


class StoreError(Exception):
    """Base class for every store failure."""


class StoreUnavailable(StoreError):
    """The store cannot be reached or used. Callers that gate must deny."""


class IntegrityError(StoreError):
    """Stored data does not match its digest or is malformed."""


class InvalidName(StoreError, ValueError):
    """An issue, record, subtask or event name is not a bare, safe identifier."""


class UsageError(ValueError):
    """Bad input to the CLI or API, such as an out-of-range lease or unreadable file."""


class ClaimHeld(StoreError):
    """Another owner holds an unexpired claim on the subtask."""

    def __init__(self, claim: "Claim") -> None:
        super().__init__(
            "subtask %r of %r is claimed by %r until %s"
            % (claim.subtask, claim.issue, claim.owner, iso(claim.expires_at))
        )
        self.claim = claim


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def iso(epoch: float) -> str:
    return (
        datetime.datetime.fromtimestamp(epoch, tz=datetime.timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def validate_id(kind: str, value: str) -> str:
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise InvalidName(
            "%s must be a bare name of letters, digits, '.', '_' or '-' that starts "
            "with a letter or digit (got %r)" % (kind, value)
        )
    return value


@dataclass(frozen=True)
class Location:
    """Where a store call is made from: which repository, which worktree.

    ``worktree_key`` is None until the worktree's anchor is pinned: a worktree
    that has never written to the store has no current issue. The anchor paths
    are None outside a git repository, where keys come from the path alone.
    """

    repo_key: str
    repo_identity: str
    worktree_key: Optional[str]
    worktree_path: str
    repo_anchor: Optional[str] = None
    worktree_anchor: Optional[str] = None


def _read_anchor(path: Optional[str]) -> Optional[str]:
    if path is None:
        return None
    try:
        with open(path, encoding="ascii", errors="replace") as handle:
            value = handle.read().strip()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StoreUnavailable("cannot read store anchor %s: %s" % (path, exc)) from exc
    if not ID_RE.fullmatch(value):
        raise IntegrityError("store anchor %s does not hold a valid key" % path)
    return value


def _pin_anchor(path: str, value: str) -> str:
    """Write ``value`` to the anchor unless it exists; return what the anchor holds."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        pinned = _read_anchor(path)
        if pinned is None:
            raise StoreUnavailable("store anchor %s vanished while pinning" % path)
        return pinned
    except OSError as exc:
        raise StoreUnavailable("cannot write store anchor %s: %s" % (path, exc)) from exc
    try:
        os.write(fd, (value + "\n").encode("ascii"))
    finally:
        os.close(fd)
    return value


def pin_location(location: Location) -> Location:
    """Pin the repository and worktree keys in their anchors (first write only)."""
    repo_key, worktree_key = location.repo_key, location.worktree_key
    if location.repo_anchor is not None:
        repo_key = _pin_anchor(location.repo_anchor, repo_key)
    if location.worktree_anchor is not None:
        worktree_key = _pin_anchor(location.worktree_anchor, worktree_key or uuid.uuid4().hex[:16])
    if (repo_key, worktree_key) == (location.repo_key, location.worktree_key):
        return location
    return Location(
        repo_key, location.repo_identity, worktree_key, location.worktree_path,
        location.repo_anchor, location.worktree_anchor,
    )


@dataclass(frozen=True)
class Record:
    name: str
    data: bytes
    digest: str


@dataclass(frozen=True)
class RecordInfo:
    name: str
    digest: str
    size: int


@dataclass(frozen=True)
class Claim:
    issue: str
    subtask: str
    owner: str
    claimed_at: float
    expires_at: float

    def expired(self, now: float) -> bool:
        return now >= self.expires_at

    def to_dict(self) -> dict:
        return {
            "issue": self.issue,
            "subtask": self.subtask,
            "owner": self.owner,
            "claimed_at": self.claimed_at,
            "expires_at": self.expires_at,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "Claim":
        try:
            claim = cls(
                issue=str(data["issue"]),
                subtask=str(data["subtask"]),
                owner=str(data["owner"]),
                claimed_at=float(data["claimed_at"]),
                expires_at=float(data["expires_at"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise IntegrityError("malformed claim (%r); release it with --force" % (exc,)) from exc
        if not (math.isfinite(claim.claimed_at) and math.isfinite(claim.expires_at)):
            raise IntegrityError("claim has a non-finite time; release it with --force")
        return claim


# Returned by a claim transaction function to leave the stored claim as it is.
UNCHANGED = object()


def _check_lease(lease_seconds: Any) -> float:
    try:
        lease = float(lease_seconds)
    except (TypeError, ValueError):
        lease = float("nan")
    if not (math.isfinite(lease) and 0 < lease <= MAX_LEASE_SECONDS):
        raise UsageError(
            "lease must be a number of seconds above 0 and at most %d (got %r)"
            % (MAX_LEASE_SECONDS, lease_seconds)
        )
    return lease


def _parse_claim(raw: bytes, issue: str, subtask: str) -> "Claim":
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise IntegrityError(
            "claim %s/%s is not valid JSON; release it with --force" % (issue, subtask)
        ) from exc
    return Claim.from_dict(data)


def _claim_bytes(claim: "Claim") -> bytes:
    return (json.dumps(claim.to_dict(), sort_keys=True) + "\n").encode("utf-8")


class Backend(abc.ABC):
    """The store interface. Public methods validate; ``_`` methods do storage.

    Contract for a backend:

    - Its constructor takes ``(target, location, clock)``: the TENX_STORE value
      (or path) it serves, a ``Location``, and a clock returning epoch seconds.
      ``open_store`` builds it through ``BACKENDS[scheme]``.
    - Storage failures raise ``StoreError`` subclasses only: ``StoreUnavailable``
      when the store cannot be reached, ``IntegrityError`` for malformed data.
      Gate callers deny on any ``StoreError``.
    - It reads keys from ``self.location`` at call time; public write methods may
      replace ``self.location`` when they pin its keys.
    - ``_transact_claim`` must be atomic per (issue, subtask). It may call
      ``decide`` more than once, for example on a transaction retry, so ``decide``
      has no effects besides its return value.

    Leases use ``clock``, the caller's clock. A multi-machine backend should use
    the server's clock instead.
    """

    scheme = ""

    def __init__(self, location: Location, clock: Callable[[], float] = time.time) -> None:
        self.location = location
        self.clock = clock

    def _pin(self) -> None:
        """Pin repository and worktree keys before the first write."""
        self.location = pin_location(self.location)

    # -- records ------------------------------------------------------------

    def put_record(self, issue: str, name: str, data: bytes) -> str:
        validate_id("issue id", issue)
        validate_id("record name", name)
        if not isinstance(data, bytes):
            raise TypeError("record data must be bytes")
        digest = sha256_hex(data)
        self._pin()
        self._put_record(issue, name, data, digest)
        return digest

    def get_record(self, issue: str, name: str) -> Optional[Record]:
        validate_id("issue id", issue)
        validate_id("record name", name)
        stored = self._get_record(issue, name)
        if stored is None:
            return None
        data, digest = stored
        if not DIGEST_RE.fullmatch(digest) or sha256_hex(data) != digest:
            raise IntegrityError(
                "record %s/%s does not match its stored SHA-256; the store was changed "
                "outside tenx-store" % (issue, name)
            )
        return Record(name, data, digest)

    def record_digest(self, issue: str, name: str) -> Optional[str]:
        record = self.get_record(issue, name)
        return record.digest if record else None

    def list_records(self, issue: str) -> list:
        """Every record of the issue, each digest verified against its bytes."""
        validate_id("issue id", issue)
        infos = []
        for name in sorted(self._list_record_names(issue)):
            record = self.get_record(issue, name)
            if record is not None:
                infos.append(RecordInfo(name, record.digest, len(record.data)))
        return infos

    def list_issues(self) -> list:
        return sorted(self._list_issues())

    def issue_exists(self, issue: str) -> bool:
        validate_id("issue id", issue)
        return self._issue_exists(issue)

    # -- current issue (per worktree) ---------------------------------------

    def get_current(self) -> Optional[str]:
        if self.location.worktree_key is None:
            return None  # this worktree never wrote to the store
        raw = self._get_current()
        if raw is None:
            return None
        value = raw.strip()
        if not ID_RE.fullmatch(value):
            raise IntegrityError(
                "the current-issue pointer must hold one bare issue id, not %r" % value
            )
        return value

    def set_current(self, issue: str) -> None:
        validate_id("issue id", issue)
        self._pin()
        self._set_current(issue)

    # -- driver state --------------------------------------------------------

    def get_driver_state(self, issue: str) -> Optional[dict]:
        validate_id("issue id", issue)
        raw = self._get_driver_state(issue)
        if raw is None:
            return None
        try:
            state = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise IntegrityError("driver state for %r is not valid JSON" % issue) from exc
        if not isinstance(state, dict):
            raise IntegrityError("driver state for %r is not a JSON object" % issue)
        return state

    def put_driver_state(self, issue: str, state: dict) -> None:
        validate_id("issue id", issue)
        if not isinstance(state, dict):
            raise TypeError("driver state must be a JSON object")
        raw = (json.dumps(state, indent=2, sort_keys=True) + "\n").encode("utf-8")
        self._pin()
        self._put_driver_state(issue, raw)

    # -- claims --------------------------------------------------------------

    def claim(self, issue: str, subtask: str, owner: str, lease_seconds: float) -> Claim:
        """Claim a subtask, or renew the caller's own claim. Atomic.

        Succeeds when the subtask is unclaimed, its claim has expired, or the
        caller already holds it. Raises ClaimHeld otherwise.
        """
        validate_id("issue id", issue)
        validate_id("subtask id", subtask)
        validate_id("owner", owner)
        lease = _check_lease(lease_seconds)

        def decide(raw: Optional[bytes]):
            now = self.clock()
            held = _parse_claim(raw, issue, subtask) if raw is not None else None
            live = held is not None and not held.expired(now)
            if live and held.owner != owner:
                raise ClaimHeld(held)
            claimed_at = held.claimed_at if live else now
            claim = Claim(issue, subtask, owner, claimed_at, now + lease)
            return _claim_bytes(claim), claim

        self._pin()
        return self._transact_claim(issue, subtask, decide)

    def release(self, issue: str, subtask: str, owner: str, force: bool = False) -> bool:
        """Release a claim. Only its owner may, unless forced or expired.

        ``force`` removes any claim, even one too corrupt to read. Returns True
        when a claim was removed, False when there was none.
        """
        validate_id("issue id", issue)
        validate_id("subtask id", subtask)
        validate_id("owner", owner)

        def decide(raw: Optional[bytes]):
            if raw is None:
                return UNCHANGED, False
            if force:
                return None, True
            held = _parse_claim(raw, issue, subtask)
            if held.owner != owner and not held.expired(self.clock()):
                raise ClaimHeld(held)
            return None, True

        self._pin()
        return self._transact_claim(issue, subtask, decide)

    def get_claim(self, issue: str, subtask: str) -> Optional[Claim]:
        """The stored claim, expired or not; check ``Claim.expired``. Read-only."""
        validate_id("issue id", issue)
        validate_id("subtask id", subtask)
        raw = self._read_claim(issue, subtask)
        return _parse_claim(raw, issue, subtask) if raw is not None else None

    # -- events --------------------------------------------------------------

    def append_event(self, issue: str, event_type: str, data: Any = None) -> dict:
        validate_id("issue id", issue)
        if not isinstance(event_type, str) or not EVENT_TYPE_RE.fullmatch(event_type):
            raise InvalidName("event type must match %s (got %r)" % (EVENT_TYPE_RE.pattern, event_type))
        event = {
            "id": uuid.uuid4().hex,
            "ts": iso(self.clock()),
            "issue": issue,
            "type": event_type,
            "data": data if data is not None else {},
        }
        line = json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n"
        self._pin()
        self._append_event(issue, line.encode("utf-8"))
        return event

    def read_events(self, issue: str, event_type: Optional[str] = None) -> list:
        validate_id("issue id", issue)
        events = []
        for number, line in enumerate(self._read_event_lines(issue), start=1):
            if not line.strip():
                continue
            try:
                event = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise IntegrityError("event log of %r is corrupt at line %d" % (issue, number)) from exc
            if event_type is None or event.get("type") == event_type:
                events.append(event)
        return events

    # -- storage primitives, one set per backend ----------------------------

    @abc.abstractmethod
    def describe(self) -> str: ...

    @abc.abstractmethod
    def _put_record(self, issue: str, name: str, data: bytes, digest: str) -> None: ...

    @abc.abstractmethod
    def _get_record(self, issue: str, name: str) -> Optional[tuple]: ...

    @abc.abstractmethod
    def _list_record_names(self, issue: str) -> list: ...

    @abc.abstractmethod
    def _list_issues(self) -> list: ...

    @abc.abstractmethod
    def _issue_exists(self, issue: str) -> bool: ...

    @abc.abstractmethod
    def _get_current(self) -> Optional[str]: ...

    @abc.abstractmethod
    def _set_current(self, issue: str) -> None: ...

    @abc.abstractmethod
    def _get_driver_state(self, issue: str) -> Optional[bytes]: ...

    @abc.abstractmethod
    def _put_driver_state(self, issue: str, raw: bytes) -> None: ...

    @abc.abstractmethod
    def _transact_claim(self, issue: str, subtask: str, decide: Callable) -> Any:
        """Atomically read the claim's stored bytes (or None), call
        ``decide(raw)``, and store what it returns: bytes to write, None to
        delete, or UNCHANGED. ``decide`` returns ``(new_value, result)``; return
        ``result``. If ``decide`` raises, store nothing and let the exception
        through."""

    @abc.abstractmethod
    def _read_claim(self, issue: str, subtask: str) -> Optional[bytes]:
        """The claim's stored bytes, or None. Never writes."""

    @abc.abstractmethod
    def _append_event(self, issue: str, line: bytes) -> None: ...

    @abc.abstractmethod
    def _read_event_lines(self, issue: str) -> list: ...


class FileBackend(Backend):
    """Records under ``<root>/repos/<repo-key>/``.

    Layout::

        repos/<repo-key>/
          repo.json                          identity of the repository
          worktrees/<worktree-key>/current   bare issue id for one worktree
          worktrees/<worktree-key>/path      that worktree's path, for people
          issues/<issue-id>/
            records/<name>                   SHA-256 of the record's current bytes
            objects/<sha256>                 the exact bytes, content-addressed
            driver.json                      driver state
            claims/<subtask>.json (+ .lock)  claims, changed only under the lock
            events.jsonl (+ .lock)           append-only event log

    Content-addressed objects make each record update a single atomic rename,
    and keep every past revision for audit.
    """

    scheme = "file"

    def __init__(self, root: str, location: Location, clock: Callable[[], float] = time.time) -> None:
        super().__init__(location, clock)
        if not os.path.isabs(root):
            raise StoreUnavailable("store root must be an absolute path (got %r)" % root)
        if os.path.exists(root) and not os.path.isdir(root):
            raise StoreUnavailable("store root %s exists but is not a directory" % root)
        self.root = root

    @property
    def repo_dir(self) -> str:
        return os.path.join(self.root, "repos", self.location.repo_key)

    @property
    def worktree_dir(self) -> str:
        if self.location.worktree_key is None:
            raise StoreError("this worktree's key is not pinned yet")
        return os.path.join(self.repo_dir, "worktrees", self.location.worktree_key)

    @property
    def current_path(self) -> str:
        return os.path.join(self.worktree_dir, "current")

    def describe(self) -> str:
        return "file:%s" % self.root

    # -- helpers -------------------------------------------------------------

    @contextlib.contextmanager
    def _io(self) -> Iterator[None]:
        try:
            yield
        except StoreError:
            raise
        except OSError as exc:
            raise StoreUnavailable("file store at %s failed: %s" % (self.root, exc)) from exc

    def _issue_dir(self, issue: str) -> str:
        return os.path.join(self.repo_dir, "issues", issue)

    def _makedirs(self, path: str) -> None:
        os.makedirs(path, mode=0o700, exist_ok=True)

    def _ensure_repo(self) -> None:
        self._makedirs(self.repo_dir)
        marker = os.path.join(self.repo_dir, "repo.json")
        if not os.path.exists(marker):
            info = {"key": self.location.repo_key, "identity": self.location.repo_identity}
            self._write_atomic(marker, (json.dumps(info, indent=2) + "\n").encode("utf-8"))

    def _write_atomic(self, path: str, data: bytes) -> None:
        directory = os.path.dirname(path)
        self._makedirs(directory)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    @staticmethod
    def _read(path: str) -> Optional[bytes]:
        try:
            with open(path, "rb") as handle:
                return handle.read()
        except FileNotFoundError:
            return None

    @contextlib.contextmanager
    def _locked(self, lock_path: str) -> Iterator[None]:
        if fcntl is None:
            raise StoreUnavailable("file locking is not available on this platform")
        self._makedirs(os.path.dirname(lock_path))
        with open(lock_path, "a+b") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    # -- primitives ----------------------------------------------------------

    def _put_record(self, issue: str, name: str, data: bytes, digest: str) -> None:
        with self._io():
            self._ensure_repo()
            issue_dir = self._issue_dir(issue)
            obj = os.path.join(issue_dir, "objects", digest)
            existing = self._read(obj)
            if existing is None or sha256_hex(existing) != digest:
                self._write_atomic(obj, data)  # new content, or repair of a corrupt copy
            self._write_atomic(os.path.join(issue_dir, "records", name), (digest + "\n").encode("ascii"))

    def _get_record(self, issue: str, name: str) -> Optional[tuple]:
        with self._io():
            pointer = self._read(os.path.join(self._issue_dir(issue), "records", name))
            if pointer is None:
                return None
            digest = pointer.decode("ascii", "replace").strip()
            if not DIGEST_RE.fullmatch(digest):
                raise IntegrityError("record %s/%s has a malformed digest pointer" % (issue, name))
            data = self._read(os.path.join(self._issue_dir(issue), "objects", digest))
            if data is None:
                raise IntegrityError("record %s/%s points at missing content %s" % (issue, name, digest))
            return data, digest

    def _list_record_names(self, issue: str) -> list:
        with self._io():
            records = os.path.join(self._issue_dir(issue), "records")
            if not os.path.isdir(records):
                return []
            return [name for name in os.listdir(records) if ID_RE.fullmatch(name)]

    def _list_issues(self) -> list:
        with self._io():
            issues = os.path.join(self.repo_dir, "issues")
            if not os.path.isdir(issues):
                return []
            return [
                name
                for name in os.listdir(issues)
                if ID_RE.fullmatch(name) and os.path.isdir(os.path.join(issues, name))
            ]

    def _issue_exists(self, issue: str) -> bool:
        with self._io():
            return os.path.isdir(self._issue_dir(issue))

    def _get_current(self) -> Optional[str]:
        with self._io():
            raw = self._read(self.current_path)
            return None if raw is None else raw.decode("utf-8", "replace")

    def _set_current(self, issue: str) -> None:
        with self._io():
            self._ensure_repo()
            self._write_atomic(
                os.path.join(self.worktree_dir, "path"),
                (self.location.worktree_path + "\n").encode("utf-8"),
            )
            self._write_atomic(self.current_path, (issue + "\n").encode("utf-8"))

    def _get_driver_state(self, issue: str) -> Optional[bytes]:
        with self._io():
            return self._read(os.path.join(self._issue_dir(issue), "driver.json"))

    def _put_driver_state(self, issue: str, raw: bytes) -> None:
        with self._io():
            self._ensure_repo()
            self._write_atomic(os.path.join(self._issue_dir(issue), "driver.json"), raw)

    def _claim_path(self, issue: str, subtask: str) -> str:
        return os.path.join(self._issue_dir(issue), "claims", subtask + ".json")

    def _transact_claim(self, issue: str, subtask: str, decide: Callable) -> Any:
        with self._io():
            self._ensure_repo()
            path = self._claim_path(issue, subtask)
            with self._locked(path + ".lock"):
                new_value, result = decide(self._read(path))
                if new_value is None:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(path)
                elif new_value is not UNCHANGED:
                    self._write_atomic(path, new_value)
                return result

    def _read_claim(self, issue: str, subtask: str) -> Optional[bytes]:
        with self._io():
            # Claims are replaced atomically, so an unlocked read is consistent.
            return self._read(self._claim_path(issue, subtask))

    def _append_event(self, issue: str, line: bytes) -> None:
        with self._io():
            self._ensure_repo()
            path = os.path.join(self._issue_dir(issue), "events.jsonl")
            with self._locked(path + ".lock"):
                fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                try:
                    os.write(fd, line)
                    os.fsync(fd)
                finally:
                    os.close(fd)

    def _read_event_lines(self, issue: str) -> list:
        with self._io():
            raw = self._read(os.path.join(self._issue_dir(issue), "events.jsonl"))
            return [] if raw is None else raw.splitlines()


BACKENDS = {"file": FileBackend}


# -- locating the repository ------------------------------------------------


def _git(cwd: str, *args: str) -> Optional[str]:
    try:
        result = subprocess.run(
            ["git", "-C", cwd, *args], capture_output=True, text=True, timeout=5
        )
    except (OSError, subprocess.SubprocessError):
        return None
    out = result.stdout.strip()
    return out if result.returncode == 0 and out else None


def normalize_remote(url: str) -> str:
    """Map equivalent remote URLs (ssh, https, with or without .git) to one key."""
    url = url.strip()
    match = re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://(?:[^@/]+@)?([^/:]+)(?::\d+)?/(.*)$", url)
    if not match:
        match = re.match(r"^(?:[^@/]+@)?([^:/]+):(?!//)(.*)$", url)
    if not match:
        return "url:" + url
    host, path = match.group(1), match.group(2).strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    return ("git:%s/%s" % (host, path)).lower()


def _slug(text: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-.").lower()
    return slug[:40] or "repo"


def locate(cwd: str) -> Location:
    """Identify the repository and worktree that ``cwd`` belongs to. Never writes.

    Pinned anchors win. Before the first write, the repository key comes from the
    ``origin`` URL (else the shared git directory) and the worktree has no key.
    """
    cwd = os.path.abspath(cwd)
    toplevel = _git(cwd, "rev-parse", "--show-toplevel")
    if toplevel is None:
        worktree = os.path.realpath(cwd)
        identity = "path:" + worktree
        repo_key = "%s-%s" % (_slug(os.path.basename(worktree)), sha256_hex(identity.encode("utf-8"))[:12])
        return Location(repo_key, identity, sha256_hex(worktree.encode("utf-8"))[:16], worktree)

    worktree = os.path.realpath(toplevel)
    git_dir = _git(cwd, "rev-parse", "--absolute-git-dir")
    common = _git(cwd, "rev-parse", "--git-common-dir")
    if git_dir is None or common is None:
        raise StoreUnavailable("cannot find the git directory for %s" % cwd)
    git_dir = os.path.realpath(git_dir)
    common = os.path.realpath(os.path.join(cwd, common))
    repo_anchor = os.path.join(common, REPO_ANCHOR)
    worktree_anchor = os.path.join(git_dir, WORKTREE_ANCHOR)

    remote = _git(cwd, "config", "--get", "remote.origin.url")
    if remote:
        identity = normalize_remote(remote)
        name = identity.rstrip("/").rsplit("/", 1)[-1]
    else:
        identity = "path:" + common
        name = os.path.basename(os.path.dirname(common)) if os.path.basename(common) == ".git" else os.path.basename(common)
    repo_key = _read_anchor(repo_anchor) or "%s-%s" % (_slug(name), sha256_hex(identity.encode("utf-8"))[:12])
    worktree_key = _read_anchor(worktree_anchor)
    return Location(repo_key, identity, worktree_key, worktree, repo_anchor, worktree_anchor)


def default_root() -> str:
    base = os.environ.get("XDG_DATA_HOME")
    if not base:
        home = os.path.expanduser("~")
        if not home or home == "~":
            raise StoreUnavailable("cannot find a home directory for the default store; set TENX_STORE")
        base = os.path.join(home, ".local", "share")
    return os.path.join(base, "tenx", "store")


def parse_spec(spec: Optional[str]) -> tuple:
    """Return (scheme, target) for a TENX_STORE value."""
    if not spec:
        return "file", default_root()
    match = re.match(r"([A-Za-z][A-Za-z0-9+.-]+):", spec)  # 2+ chars: not a drive letter
    if match:
        scheme = match.group(1).lower()
        if scheme != "file":
            return scheme, spec
        parsed = urllib.parse.urlparse(spec)
        path = urllib.parse.unquote(parsed.path)
        if parsed.netloc not in ("", "localhost") or not os.path.isabs(path):
            raise StoreUnavailable(
                "TENX_STORE file URL must name an absolute local path, as file:///abs/path "
                "(got %r)" % spec
            )
        return "file", path
    path = os.path.expanduser(spec)
    if not os.path.isabs(path):
        raise StoreUnavailable("TENX_STORE must be an absolute path or a URL (got %r)" % spec)
    return "file", path


def open_store(
    cwd: Optional[str] = None,
    spec: Optional[str] = None,
    clock: Callable[[], float] = time.time,
) -> Backend:
    """Open the store for the repository containing ``cwd``.

    ``spec`` defaults to the TENX_STORE environment variable. Raises
    StoreUnavailable when no backend can serve it.
    """
    if spec is None:
        spec = os.environ.get("TENX_STORE")
    scheme, target = parse_spec(spec)
    backend = BACKENDS.get(scheme)
    if backend is None:
        raise StoreUnavailable(
            "no TenX store backend for %r; available: %s" % (scheme, ", ".join(sorted(BACKENDS)))
        )
    return backend(target, locate(cwd or os.getcwd()), clock)


# -- import from the old .tenx/ layout --------------------------------------


def import_legacy(store: Backend, source: str, force: bool = False) -> dict:
    """Copy records from an old ``.tenx/`` directory into the store, byte for byte.

    Identical records are skipped, so re-running is safe. A record whose stored
    bytes differ is a conflict and is left alone unless ``force``. Records are
    never deleted from the source. ``.tenx/current`` sets this worktree's current
    issue when it has none (or when forced). A clean import (no conflicts) writes
    ``IMPORTED_MARKER`` into the source, so the gate and the router stop asking
    for an import.
    """
    if not os.path.isdir(source):
        raise StoreError("no legacy records directory at %s" % source)
    report: dict = {"imported": [], "unchanged": [], "conflicts": [], "ignored": [], "current": None}
    for entry in sorted(os.listdir(source)):
        path = os.path.join(source, entry)
        if entry in ("current", IMPORTED_MARKER) and os.path.isfile(path):
            continue
        if not (os.path.isdir(path) and ID_RE.fullmatch(entry)):
            report["ignored"].append(entry)
            continue
        for name in sorted(os.listdir(path)):
            file_path = os.path.join(path, name)
            label = "%s/%s" % (entry, name)
            if not (os.path.isfile(file_path) and ID_RE.fullmatch(name)):
                report["ignored"].append(label)
                continue
            with open(file_path, "rb") as handle:
                data = handle.read()
            existing = store.get_record(entry, name)
            if existing is not None and existing.digest == sha256_hex(data):
                report["unchanged"].append(label)
            elif existing is not None and not force:
                report["conflicts"].append(label)
            else:
                store.put_record(entry, name, data)
                report["imported"].append(label)
    pointer = os.path.join(source, "current")
    if os.path.isfile(pointer):
        with open(pointer, encoding="utf-8", errors="replace") as handle:
            wanted = handle.read().strip()
        if ID_RE.fullmatch(wanted):
            existing = store.get_current()
            if existing is None or existing == wanted or force:
                store.set_current(wanted)
                report["current"] = wanted
            else:
                report["conflicts"].append("current (store has %r, .tenx has %r)" % (existing, wanted))
        else:
            report["ignored"].append("current")
    if not report["conflicts"]:
        marker = os.path.join(source, IMPORTED_MARKER)
        with open(marker, "w", encoding="utf-8") as handle:
            handle.write(
                "Imported into the TenX record store (%s) at %s. The store, not this "
                "directory, holds the records now.\n" % (store.describe(), iso(time.time()))
            )
        report["marked"] = marker
    return report


def legacy_records_pending(worktree_path: str) -> Optional[str]:
    """The worktree's old ``.tenx/`` directory if it has not been imported, else None."""
    legacy = os.path.join(worktree_path, ".tenx")
    if os.path.isdir(legacy) and not os.path.exists(os.path.join(legacy, IMPORTED_MARKER)):
        return legacy
    return None


# -- CLI --------------------------------------------------------------------


def _read_input(path: Optional[str]) -> bytes:
    if path is None or path == "-":
        return sys.stdin.buffer.read()
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except OSError as exc:
        raise UsageError("cannot read --file %s: %s" % (path, exc)) from exc


def _print_json(value: Any) -> None:
    sys.stdout.write(json.dumps(value, indent=2, sort_keys=True) + "\n")


def _claim_view(claim: Claim, now: float) -> dict:
    view = claim.to_dict()
    view.update(
        claimed_at_iso=iso(claim.claimed_at),
        expires_at_iso=iso(claim.expires_at),
        expired=claim.expired(now),
    )
    return view


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tenx-store",
        description="TenX record store: records, current issue, driver state, claims and events.",
        epilog="Exit codes: 0 ok; 1 not found, claim held or import conflict; 2 usage; "
        "3 store unavailable or integrity failure.",
    )
    parser.add_argument("--store", help="store location (default: $TENX_STORE, else ~/.local/share/tenx/store)")
    parser.add_argument("--cwd", help="directory inside the repository (default: the working directory)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("info", help="show the backend, repository key and worktree")
    sub.add_parser("current", help="print this worktree's current issue id")
    p = sub.add_parser("set-current", help="set this worktree's current issue id")
    p.add_argument("issue")
    sub.add_parser("issues", help="list issues with records in this repository")

    p = sub.add_parser("list", help="list an issue's records: name, SHA-256, size")
    p.add_argument("issue")
    p = sub.add_parser("put", help="store a record's exact bytes; prints its SHA-256")
    p.add_argument("issue")
    p.add_argument("name")
    p.add_argument("--file", help="read the record from this file (default: stdin)")
    p = sub.add_parser("get", help="write a record's exact bytes to stdout")
    p.add_argument("issue")
    p.add_argument("name")
    p = sub.add_parser("digest", help="print a record's verified SHA-256")
    p.add_argument("issue")
    p.add_argument("name")

    state = sub.add_parser("state", help="driver state (one JSON object per issue)")
    state_sub = state.add_subparsers(dest="state_command", required=True)
    p = state_sub.add_parser("get")
    p.add_argument("issue")
    p = state_sub.add_parser("put")
    p.add_argument("issue")
    p.add_argument("--file", help="read the JSON object from this file (default: stdin)")

    claim = sub.add_parser("claim", help="claim, release or show a subtask claim")
    claim_sub = claim.add_subparsers(dest="claim_command", required=True)
    p = claim_sub.add_parser("acquire", help="claim or renew; fails if another owner holds it")
    p.add_argument("issue")
    p.add_argument("subtask")
    p.add_argument("--owner", required=True)
    p.add_argument("--lease", type=float, required=True, help="lease length in seconds")
    p = claim_sub.add_parser("release")
    p.add_argument("issue")
    p.add_argument("subtask")
    p.add_argument("--owner", required=True)
    p.add_argument("--force", action="store_true", help="release another owner's live claim")
    p = claim_sub.add_parser("show")
    p.add_argument("issue")
    p.add_argument("subtask")

    events = sub.add_parser("events", help="append to or read an issue's event log")
    events_sub = events.add_subparsers(dest="events_command", required=True)
    p = events_sub.add_parser("append", help="append one event; prints it")
    p.add_argument("issue")
    p.add_argument("type")
    p.add_argument("--data", help="JSON value for the event's data (default: {})")
    p = events_sub.add_parser("read", help="print events as JSON lines")
    p.add_argument("issue")
    p.add_argument("--type", dest="event_type")

    p = sub.add_parser("import", help="copy records from an old .tenx/ directory")
    p.add_argument("source", nargs="?", help="default: .tenx at the worktree root")
    p.add_argument("--force", action="store_true", help="overwrite differing records and the current issue; only on the user's instruction")
    return parser


def run_cli(args: argparse.Namespace) -> int:
    store = open_store(args.cwd, args.store)
    cmd = args.command

    if cmd == "info":
        _print_json(
            {
                "backend": store.describe(),
                "repo_key": store.location.repo_key,
                "repo_identity": store.location.repo_identity,
                "worktree": store.location.worktree_path,
                "current": store.get_current(),
            }
        )
    elif cmd == "current":
        current = store.get_current()
        if current is None:
            sys.stderr.write("tenx-store: no current issue is set for this worktree\n")
            return 1
        print(current)
    elif cmd == "set-current":
        store.set_current(args.issue)
        print(args.issue)
    elif cmd == "issues":
        for issue in store.list_issues():
            print(issue)
    elif cmd == "list":
        if not store.issue_exists(args.issue):
            sys.stderr.write("tenx-store: issue %r has no records\n" % args.issue)
            return 1
        for info in store.list_records(args.issue):
            print("%s\t%s\t%d" % (info.name, info.digest, info.size))
    elif cmd == "put":
        print(store.put_record(args.issue, args.name, _read_input(args.file)))
    elif cmd in ("get", "digest"):
        record = store.get_record(args.issue, args.name)
        if record is None:
            sys.stderr.write("tenx-store: no record %s/%s\n" % (args.issue, args.name))
            return 1
        if cmd == "get":
            sys.stdout.buffer.write(record.data)
            sys.stdout.flush()
        else:
            print(record.digest)
    elif cmd == "state":
        if args.state_command == "get":
            state = store.get_driver_state(args.issue)
            if state is None:
                sys.stderr.write("tenx-store: no driver state for %r\n" % args.issue)
                return 1
            _print_json(state)
        else:
            try:
                state = json.loads(_read_input(args.file).decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                sys.stderr.write("tenx-store: driver state is not valid JSON: %s\n" % exc)
                return 2
            if not isinstance(state, dict):
                sys.stderr.write("tenx-store: driver state must be a JSON object\n")
                return 2
            store.put_driver_state(args.issue, state)
    elif cmd == "claim":
        if args.claim_command == "acquire":
            claim = store.claim(args.issue, args.subtask, args.owner, args.lease)
            _print_json(_claim_view(claim, store.clock()))
        elif args.claim_command == "release":
            if not store.release(args.issue, args.subtask, args.owner, force=args.force):
                sys.stderr.write("tenx-store: no claim on %s/%s\n" % (args.issue, args.subtask))
                return 1
        else:
            claim = store.get_claim(args.issue, args.subtask)
            if claim is None:
                sys.stderr.write("tenx-store: no claim on %s/%s\n" % (args.issue, args.subtask))
                return 1
            _print_json(_claim_view(claim, store.clock()))
    elif cmd == "events":
        if args.events_command == "append":
            try:
                data = json.loads(args.data) if args.data is not None else None
            except ValueError as exc:
                sys.stderr.write("tenx-store: --data is not valid JSON: %s\n" % exc)
                return 2
            event = store.append_event(args.issue, args.type, data)
            sys.stdout.write(json.dumps(event, sort_keys=True) + "\n")
        else:
            for event in store.read_events(args.issue, args.event_type):
                sys.stdout.write(json.dumps(event, sort_keys=True) + "\n")
    elif cmd == "import":
        source = args.source or os.path.join(store.location.worktree_path, ".tenx")
        report = import_legacy(store, source, force=args.force)
        _print_json(report)
        if report["conflicts"]:
            sys.stderr.write(
                "tenx-store: %d conflict(s) left unchanged. Stop and ask the user: --force "
                "overwrites stored records and the current issue.\n" % len(report["conflicts"])
            )
            return 1
    return 0


def main(argv: Optional[list] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return run_cli(args)
    except ClaimHeld as exc:
        sys.stderr.write("tenx-store: %s\n" % exc)
        _print_json(_claim_view(exc.claim, time.time()))
        return 1
    except (InvalidName, ValueError, TypeError) as exc:
        sys.stderr.write("tenx-store: %s\n" % exc)
        return 2
    except StoreError as exc:
        sys.stderr.write("tenx-store: %s\n" % exc)
        return 3
    except OSError as exc:  # any other I/O failure: the store is not usable
        sys.stderr.write("tenx-store: %s\n" % exc)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
