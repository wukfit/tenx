#!/usr/bin/env python3
"""Tests for the TenX record store and its CLI.

Every test uses its own temporary store and repository, so the user's real
store is never touched.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import tenx_store  # noqa: E402

CLI = HERE.parent / "bin" / "tenx-store"


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def init_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--quiet", "--initial-branch=main"], cwd=root, check=True)
    return root


def commit(root: Path) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "--quiet",
         "--allow-empty", "-m", "init"],
        cwd=root, check=True,
    )


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def expect(error: type, call) -> Exception:
    try:
        call()
    except error as exc:
        return exc
    raise AssertionError("expected %s" % error.__name__)


def cli(store: Path, cwd: Path, *args: str, stdin: bytes = b"") -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(CLI), "--store", str(store), *args],
        input=stdin, capture_output=True, cwd=str(cwd),
    )


# -- records ----------------------------------------------------------------


def test_record_round_trip_is_byte_exact() -> None:
    """Bytes that a text round trip would change must come back unchanged."""
    awkward = b"# r1\r\nno trailing newline\x00\xff\xfe caf\xc3\xa9 \t "
    with tempfile.TemporaryDirectory() as tmp:
        repo = init_repo(Path(tmp) / "repo")
        store = tenx_store.open_store(str(repo), str(Path(tmp) / "store"))
        digest = store.put_record("ISSUE-1", "understand.md", awkward)
        assert digest == tenx_store.sha256_hex(awkward)
        record = store.get_record("ISSUE-1", "understand.md")
        assert record is not None and record.data == awkward and record.digest == digest

        # Through the CLI as well: put from a file, get to stdout.
        source = Path(tmp) / "draft.md"
        source.write_bytes(awkward)
        put = cli(Path(tmp) / "store", repo, "put", "ISSUE-1", "slice.md", "--file", str(source))
        assert put.returncode == 0, put.stderr
        assert put.stdout.decode().strip() == digest
        got = cli(Path(tmp) / "store", repo, "get", "ISSUE-1", "slice.md")
        assert got.returncode == 0 and got.stdout == awkward
        listed = cli(Path(tmp) / "store", repo, "list", "ISSUE-1").stdout.decode().splitlines()
        assert listed == [
            "slice.md\t%s\t%d" % (digest, len(awkward)),
            "understand.md\t%s\t%d" % (digest, len(awkward)),
        ], listed


def test_new_revision_replaces_digest_and_keeps_old_bytes() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = init_repo(Path(tmp) / "repo")
        store = tenx_store.open_store(str(repo), str(Path(tmp) / "store"))
        first = store.put_record("I-1", "investigate.md", b"r1\n")
        second = store.put_record("I-1", "investigate.md", b"r2\n")
        assert first != second
        assert store.record_digest("I-1", "investigate.md") == second
        assert (Path(store.repo_dir) / "issues/I-1/objects" / first).read_bytes() == b"r1\n"


def test_tampered_record_fails_integrity_check() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = init_repo(Path(tmp) / "repo")
        store = tenx_store.open_store(str(repo), str(Path(tmp) / "store"))
        digest = store.put_record("I-1", "understand.md", b"original\n")
        (Path(store.repo_dir) / "issues/I-1/objects" / digest).write_bytes(b"edited\n")
        for call in (
            lambda: store.get_record("I-1", "understand.md"),
            lambda: store.list_records("I-1"),
        ):
            try:
                call()
            except tenx_store.IntegrityError:
                continue
            raise AssertionError("tampered record was accepted")
        assert cli(Path(tmp) / "store", repo, "digest", "I-1", "understand.md").returncode == 3


def test_storing_the_same_bytes_repairs_a_corrupt_copy() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = init_repo(Path(tmp) / "repo")
        store = tenx_store.open_store(str(repo), str(Path(tmp) / "store"))
        digest = store.put_record("I-1", "understand.md", b"original\n")
        (Path(store.repo_dir) / "issues/I-1/objects" / digest).write_bytes(b"edited\n")
        expect(tenx_store.IntegrityError, lambda: store.get_record("I-1", "understand.md"))
        assert store.put_record("I-1", "understand.md", b"original\n") == digest
        assert store.get_record("I-1", "understand.md").data == b"original\n"


def test_names_must_be_bare_identifiers() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = init_repo(Path(tmp) / "repo")
        store = tenx_store.open_store(str(repo), str(Path(tmp) / "store"))
        for issue, name in (("../x", "a.md"), ("I-1", "../a.md"), ("I-1", "a/b.md"), ("", "a.md"),
                            (".hidden", "a.md"), ("I-1", ""), ("I-2\n", "a.md"), ("I-1", "a.md\n")):
            try:
                store.put_record(issue, name, b"x")
            except tenx_store.InvalidName:
                continue
            raise AssertionError("accepted %r/%r" % (issue, name))
        expect(tenx_store.InvalidName, lambda: store.append_event("I-1", "tick\n"))
        expect(tenx_store.InvalidName, lambda: store.claim("I-1", "S-1\n", "a", 60))
        for bad in ("../I-1", "a/b", "", "I-1\n"):
            try:
                store.set_current(bad)
            except tenx_store.InvalidName:
                continue
            raise AssertionError("accepted current %r" % bad)


def test_missing_record_and_issue() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = init_repo(Path(tmp) / "repo")
        store = tenx_store.open_store(str(repo), str(Path(tmp) / "store"))
        assert store.get_record("I-1", "understand.md") is None
        assert store.list_records("I-1") == []
        assert not store.issue_exists("I-1")
        assert store.list_issues() == []
        assert cli(Path(tmp) / "store", repo, "get", "I-1", "understand.md").returncode == 1


# -- current issue and repository keys ---------------------------------------


def test_records_survive_worktree_deletion_and_current_is_per_worktree() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        main = init_repo(root / "main")
        commit(main)
        wt = root / "wt"
        subprocess.run(["git", "worktree", "add", "--quiet", "-b", "side", str(wt)], cwd=main, check=True)

        in_wt = tenx_store.open_store(str(wt), str(root / "store"))
        in_main = tenx_store.open_store(str(main), str(root / "store"))
        assert in_wt.location.repo_key == in_main.location.repo_key
        assert in_wt.location.worktree_key is None  # unpinned until the first write

        digest = in_wt.put_record("I-1", "understand.md", b"made in a worktree\n")
        in_wt.set_current("I-1")
        assert in_main.get_current() is None  # another worktree's pointer is its own
        in_main.set_current("I-1")
        assert in_wt.location.worktree_key != in_main.location.worktree_key

        subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=main, check=True)
        assert in_main.record_digest("I-1", "understand.md") == digest
        assert in_main.list_issues() == ["I-1"]


def test_clones_with_the_same_origin_share_records() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        a = init_repo(root / "a")
        b = init_repo(root / "b")
        subprocess.run(["git", "remote", "add", "origin", "git@github.com:Org/Repo.git"], cwd=a, check=True)
        subprocess.run(["git", "remote", "add", "origin", "https://github.com/org/repo"], cwd=b, check=True)
        store_a = tenx_store.open_store(str(a), str(root / "store"))
        store_b = tenx_store.open_store(str(b), str(root / "store"))
        assert store_a.location.repo_key == store_b.location.repo_key
        assert store_a.location.repo_identity == "git:github.com/org/repo"


def test_keys_survive_remote_changes_and_worktree_moves() -> None:
    """Pinned keys keep records and the current issue across remote and path changes."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        main = init_repo(root / "main")
        commit(main)
        git(main, "remote", "add", "origin", "git@github.com:org/repo.git")
        wt = root / "wt"
        git(main, "worktree", "add", "--quiet", "-b", "side", str(wt))
        store_root = str(root / "store")
        first = tenx_store.open_store(str(wt), store_root)
        first.put_record("I-1", "understand.md", b"r1\n")
        first.set_current("I-1")
        pinned = (first.location.repo_key, first.location.worktree_key)

        def keys(cwd: Path) -> tuple:
            store = tenx_store.open_store(str(cwd), store_root)
            assert store.get_current() == "I-1", cwd
            assert store.record_digest("I-1", "understand.md") is not None
            return store.location.repo_key, store.location.worktree_key

        git(main, "remote", "rename", "origin", "upstream")
        assert keys(wt) == pinned
        git(main, "remote", "add", "origin", "git@github.com:someone/fork.git")
        assert keys(wt) == pinned
        git(main, "remote", "set-url", "origin", "https://example.com/other.git")
        assert keys(wt) == pinned
        moved = root / "moved"
        git(main, "worktree", "move", str(wt), str(moved))
        assert keys(moved) == pinned
        renamed = root / "renamed-main"
        (root / "main").rename(renamed)
        git(renamed, "worktree", "repair", str(moved))
        assert keys(moved) == pinned

        # A worktree removed and re-added under the same name starts with no issue.
        git(renamed, "worktree", "remove", "--force", str(moved))
        git(renamed, "worktree", "add", "--quiet", "-b", "again", str(moved))
        fresh = tenx_store.open_store(str(moved), store_root)
        assert fresh.get_current() is None
        assert fresh.location.repo_key == pinned[0]


def test_reads_never_write() -> None:
    """Reading, including claim show, creates nothing in the store or the git dir."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = init_repo(Path(tmp) / "repo")
        store_root = Path(tmp) / "store"
        store = tenx_store.open_store(str(repo), str(store_root))
        assert store.get_current() is None
        assert store.get_record("I-1", "a.md") is None
        assert store.get_claim("I-1", "S-1") is None
        assert store.read_events("I-1") == []
        assert store.get_driver_state("I-1") is None
        assert cli(store_root, repo, "claim", "show", "I-1", "S-1").returncode == 1
        assert not store_root.exists()
        assert not (repo / ".git" / tenx_store.REPO_ANCHOR).exists()
        assert not (repo / ".git" / tenx_store.WORKTREE_ANCHOR).exists()


def test_corrupt_current_pointer_is_an_integrity_error() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = init_repo(Path(tmp) / "repo")
        store = tenx_store.open_store(str(repo), str(Path(tmp) / "store"))
        store.set_current("I-1")
        assert store.get_current() == "I-1"
        Path(store.current_path).write_text("../I-1\n")
        try:
            store.get_current()
        except tenx_store.IntegrityError:
            return
        raise AssertionError("traversal pointer accepted")


# -- store location ------------------------------------------------------------


def test_unusable_store_locations_are_unavailable() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = init_repo(Path(tmp) / "repo")
        not_a_dir = Path(tmp) / "file"
        not_a_dir.write_text("x")
        for spec in (str(not_a_dir), "relative/path", "postgres://db/tenx"):
            try:
                tenx_store.open_store(str(repo), spec)
            except tenx_store.StoreUnavailable:
                continue
            raise AssertionError("opened %r" % spec)
        assert cli(not_a_dir, repo, "current").returncode == 3

        target = str(Path(tmp) / "via-url")
        for spec in ("file://" + target, "file:" + target, "file://localhost" + target):
            url = tenx_store.open_store(str(repo), spec)
            assert isinstance(url, tenx_store.FileBackend) and url.root == target, spec
        for spec in ("file://relative/x", "file://otherhost/abs", "file:relative"):
            expect(tenx_store.StoreUnavailable, lambda: tenx_store.open_store(str(repo), spec))


def test_env_var_selects_the_store() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = init_repo(Path(tmp) / "repo")
        env = dict(os.environ, TENX_STORE=str(Path(tmp) / "from-env"))
        result = subprocess.run(
            ["bash", str(CLI), "info"], cwd=str(repo), env=env, capture_output=True, text=True
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["backend"] == "file:" + str(Path(tmp) / "from-env")


# -- driver state ----------------------------------------------------------------


def test_driver_state_round_trip() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = init_repo(Path(tmp) / "repo")
        store = tenx_store.open_store(str(repo), str(Path(tmp) / "store"))
        assert store.get_driver_state("EPIC-1") is None
        state = {"subtasks": {"S-1": {"cycles": 2}}, "paused": False}
        store.put_driver_state("EPIC-1", state)
        assert store.get_driver_state("EPIC-1") == state

        missing = cli(Path(tmp) / "store", repo, "put", "EPIC-1", "a.md", "--file", str(Path(tmp) / "nope"))
        assert missing.returncode == 2, missing.stderr
        bad = cli(Path(tmp) / "store", repo, "state", "put", "EPIC-1", stdin=b"[1, 2]")
        assert bad.returncode == 2
        ok = cli(Path(tmp) / "store", repo, "state", "put", "EPIC-1", stdin=b'{"paused": true}')
        assert ok.returncode == 0, ok.stderr
        assert store.get_driver_state("EPIC-1") == {"paused": True}


# -- claims ----------------------------------------------------------------------


def test_claim_lease_expiry_and_release() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = init_repo(Path(tmp) / "repo")
        clock = Clock(1000.0)
        store = tenx_store.open_store(str(repo), str(Path(tmp) / "store"), clock=clock)

        first = store.claim("EPIC-1", "S-1", "driver-a", 60)
        assert (first.owner, first.expires_at) == ("driver-a", 1060.0)

        clock.now = 1030.0
        try:
            store.claim("EPIC-1", "S-1", "driver-b", 60)
        except tenx_store.ClaimHeld as held:
            assert held.claim.owner == "driver-a"
        else:
            raise AssertionError("live claim was taken by another owner")
        try:
            store.release("EPIC-1", "S-1", "driver-b")
        except tenx_store.ClaimHeld:
            pass
        else:
            raise AssertionError("another owner released a live claim")

        # The owner renews: the lease moves, the claim start does not.
        renewed = store.claim("EPIC-1", "S-1", "driver-a", 60)
        assert (renewed.claimed_at, renewed.expires_at) == (1000.0, 1090.0)

        # Expiry is exact: the claim is live up to, not including, expires_at.
        clock.now = 1089.9
        try:
            store.claim("EPIC-1", "S-1", "driver-b", 60)
        except tenx_store.ClaimHeld:
            pass
        else:
            raise AssertionError("claim taken before its lease expired")
        clock.now = 1090.0
        taken = store.claim("EPIC-1", "S-1", "driver-b", 60)
        assert (taken.owner, taken.claimed_at) == ("driver-b", 1090.0)

        assert store.release("EPIC-1", "S-1", "driver-b") is True
        assert store.get_claim("EPIC-1", "S-1") is None
        assert store.release("EPIC-1", "S-1", "driver-b") is False

        store.claim("EPIC-1", "S-2", "driver-a", 60)
        assert store.release("EPIC-1", "S-2", "operator", force=True) is True


def test_bad_leases_are_rejected() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = init_repo(Path(tmp) / "repo")
        store_root = Path(tmp) / "store"
        store = tenx_store.open_store(str(repo), str(store_root))
        for lease in (float("nan"), float("inf"), 1e300, 0, -5, tenx_store.MAX_LEASE_SECONDS + 1):
            expect(tenx_store.UsageError, lambda: store.claim("E-1", "S-1", "a", lease))
        for lease in ("nan", "inf", "1e300", "0"):
            result = cli(store_root, repo, "claim", "acquire", "E-1", "S-1", "--owner", "a", "--lease", lease)
            assert result.returncode == 2, (lease, result.stderr)
            assert b"Traceback" not in result.stderr
        assert store.get_claim("E-1", "S-1") is None
        assert store.claim("E-1", "S-1", "a", tenx_store.MAX_LEASE_SECONDS).owner == "a"


def test_corrupt_claims_fail_closed_and_force_release() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = init_repo(Path(tmp) / "repo")
        store_root = Path(tmp) / "store"
        store = tenx_store.open_store(str(repo), str(store_root))
        store.claim("E-1", "S-1", "a", 60)
        claim_file = Path(store.repo_dir) / "issues/E-1/claims/S-1.json"
        for corrupt in (b"{not json", b'{"owner": "a"}', b'{"issue": "E-1", "subtask": "S-1", '
                        b'"owner": "a", "claimed_at": 1, "expires_at": Infinity}'):
            claim_file.write_bytes(corrupt)
            expect(tenx_store.IntegrityError, lambda: store.claim("E-1", "S-1", "b", 60))
            expect(tenx_store.IntegrityError, lambda: store.release("E-1", "S-1", "b"))
            assert cli(store_root, repo, "claim", "show", "E-1", "S-1").returncode == 3
            forced = cli(store_root, repo, "claim", "release", "E-1", "S-1", "--owner", "op", "--force")
            assert forced.returncode == 0, forced.stderr
            assert store.get_claim("E-1", "S-1") is None


def test_claim_lock_serialises_concurrent_deciders() -> None:
    """With a slow decision inside the lock, only one of many racers can win.

    Without the lock every racer would read "unclaimed" during the sleep and
    all of them would win. Each thread opens its own store, so each holds its
    own lock file handle, as separate processes would.
    """
    with tempfile.TemporaryDirectory() as tmp:
        repo = init_repo(Path(tmp) / "repo")
        store_root = str(Path(tmp) / "store")
        tenx_store.open_store(str(repo), store_root).put_record("E-1", "seed.md", b"x")

        def slow_clock() -> float:
            time.sleep(0.05)
            return time.time()

        barrier = threading.Barrier(8)
        winners: list = []

        def race(n: int) -> None:
            store = tenx_store.open_store(str(repo), store_root, clock=slow_clock)
            barrier.wait()
            try:
                store.claim("E-1", "S-1", "racer-%d" % n, 300)
                winners.append(n)
            except tenx_store.ClaimHeld:
                pass

        threads = [threading.Thread(target=race, args=(n,)) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert len(winners) == 1, winners


def test_claims_are_atomic_across_processes() -> None:
    """Many processes race for one subtask; exactly one wins."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = init_repo(Path(tmp) / "repo")
        store_root = Path(tmp) / "store"
        racers = [
            subprocess.Popen(
                ["bash", str(CLI), "--store", str(store_root), "claim", "acquire", "EPIC-1", "S-1",
                 "--owner", "racer-%d" % n, "--lease", "300"],
                cwd=str(repo), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            for n in range(12)
        ]
        results = [(racer.wait(), racer.communicate()) for racer in racers]
        winners = [n for n, (code, _) in enumerate(results) if code == 0]
        losers = [n for n, (code, _) in enumerate(results) if code == 1]
        assert len(winners) == 1, results
        assert len(losers) == 11, results
        store = tenx_store.open_store(str(repo), str(store_root))
        claim = store.get_claim("EPIC-1", "S-1")
        assert claim is not None and claim.owner == "racer-%d" % winners[0]


# -- events ----------------------------------------------------------------------


def test_event_append_and_read() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = init_repo(Path(tmp) / "repo")
        clock = Clock(1796688000.0)
        store = tenx_store.open_store(str(repo), str(Path(tmp) / "store"), clock=clock)
        assert store.read_events("EPIC-1") == []

        first = store.append_event("EPIC-1", "phase.entered", {"phase": "slice"})
        clock.now += 5
        store.append_event("EPIC-1", "pr.opened", {"url": "https://example.com/pr/1"})
        store.append_event("EPIC-1", "phase.entered", {"phase": "implement"})

        events = store.read_events("EPIC-1")
        assert [e["type"] for e in events] == ["phase.entered", "pr.opened", "phase.entered"]
        assert events[0] == first
        assert events[0]["ts"] == "2026-12-08T00:00:00Z" and events[1]["ts"] == "2026-12-08T00:00:05Z"
        assert len({e["id"] for e in events}) == 3
        assert [e["data"]["phase"] for e in store.read_events("EPIC-1", "phase.entered")] == ["slice", "implement"]

        out = cli(Path(tmp) / "store", repo, "events", "append", "EPIC-1", "note", "--data", '{"n": 1}')
        assert out.returncode == 0, out.stderr
        read = cli(Path(tmp) / "store", repo, "events", "read", "EPIC-1", "--type", "note")
        lines = read.stdout.decode().splitlines()
        assert len(lines) == 1 and json.loads(lines[0])["data"] == {"n": 1}
        assert cli(Path(tmp) / "store", repo, "events", "append", "EPIC-1", "bad type").returncode == 2


def test_concurrent_event_appends_are_not_lost() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = init_repo(Path(tmp) / "repo")
        store_root = Path(tmp) / "store"
        writers = [
            subprocess.Popen(
                ["bash", str(CLI), "--store", str(store_root), "events", "append", "EPIC-1", "tick",
                 "--data", json.dumps({"n": n, "pad": "x" * 2000})],
                cwd=str(repo), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            )
            for n in range(10)
        ]
        assert all(writer.wait() == 0 for writer in writers)
        store = tenx_store.open_store(str(repo), str(store_root))
        assert sorted(e["data"]["n"] for e in store.read_events("EPIC-1")) == list(range(10))


# -- import ----------------------------------------------------------------------


def test_import_copies_legacy_records_byte_for_byte() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = init_repo(Path(tmp) / "repo")
        legacy = repo / ".tenx"
        (legacy / "I-1").mkdir(parents=True)
        record = b"# Understand\r\nexact bytes\n"
        (legacy / "I-1" / "understand.md").write_bytes(record)
        (legacy / "I-1" / "understand.approval.md").write_text(
            "- SHA-256: %s\n" % tenx_store.sha256_hex(record)
        )
        (legacy / "current").write_text("I-1\n")
        (legacy / "stray.txt").write_text("not an issue")

        result = cli(Path(tmp) / "store", repo, "import")
        assert result.returncode == 0, result.stderr
        report = json.loads(result.stdout)
        assert report["imported"] == ["I-1/understand.approval.md", "I-1/understand.md"], report
        assert report["current"] == "I-1" and report["ignored"] == ["stray.txt"]

        store = tenx_store.open_store(str(repo), str(Path(tmp) / "store"))
        assert store.get_record("I-1", "understand.md").data == record
        assert store.get_current() == "I-1"
        assert (legacy / "I-1" / "understand.md").read_bytes() == record  # source untouched
        assert (legacy / "IMPORTED").is_file() and Path(report["marked"]).resolve() == (legacy / "IMPORTED").resolve()
        assert tenx_store.legacy_records_pending(store.location.worktree_path) is None

        # Re-running is a no-op.
        again = json.loads(cli(Path(tmp) / "store", repo, "import").stdout)
        assert again["imported"] == [] and len(again["unchanged"]) == 2

        # A differing record is a conflict unless forced.
        (legacy / "I-1" / "understand.md").write_bytes(b"changed\n")
        (legacy / "IMPORTED").unlink()
        conflict = cli(Path(tmp) / "store", repo, "import")
        assert conflict.returncode == 1
        assert b"ask the user" in conflict.stderr
        assert not (legacy / "IMPORTED").exists()  # a conflicted import is not marked
        assert store.get_record("I-1", "understand.md").data == record
        forced = cli(Path(tmp) / "store", repo, "import", "--force")
        assert forced.returncode == 0
        assert store.get_record("I-1", "understand.md").data == b"changed\n"


def main() -> int:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
        print("PASS %s" % test.__name__)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
