#!/usr/bin/env python3
"""Regression tests for the TenX phase gate.

Each test builds real records in a temporary TenX record store and asks the gate
whether a phase entry is allowed. Exit 0 = allowed, exit 2 = denied. The store
lives next to the repository in the test's temporary directory, never in the
user's real store.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

GATE = Path(__file__).with_name("tenx-gate.sh")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "store"))

import tenx_store  # noqa: E402


def store_path(root: Path) -> Path:
    return root.parent / "store"


def gate(
    cwd: Path, tool_name: str, tool_input: dict, store: str | None = None
) -> subprocess.CompletedProcess[str]:
    payload = json.dumps({"tool_name": tool_name, "tool_input": tool_input, "cwd": str(cwd)})
    env = dict(os.environ, TENX_STORE=store if store is not None else str(store_path(cwd)))
    return subprocess.run(
        ["bash", str(GATE)], input=payload, text=True, capture_output=True, cwd=str(cwd), env=env
    )


def enter(cwd: Path, phase: str, store: str | None = None) -> subprocess.CompletedProcess[str]:
    return gate(cwd, "Skill", {"skill": f"tenx:{phase}"}, store)


def ship(cwd: Path) -> subprocess.CompletedProcess[str]:
    return gate(cwd, "Bash", {"command": "gh pr create --title x --body y"})


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def init_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--quiet", "--initial-branch=main"], cwd=root, check=True,
        capture_output=True,
    )


def open_store(root: Path) -> tenx_store.Backend:
    return tenx_store.open_store(str(root), str(store_path(root)))


class Issue:
    """One issue's records in the test store."""

    def __init__(self, root: Path, name: str) -> None:
        self.store = open_store(root)
        self.name = name

    def put(self, record: str, text: str) -> str:
        return self.store.put_record(self.name, record, text.encode("utf-8"))

    def digest(self, record: str) -> str:
        digest = self.store.record_digest(self.name, record)
        assert digest is not None, record
        return digest


def approve(issue: Issue, record: str) -> None:
    """Store a valid <record>.approval.md binding the record's current digest."""
    issue.put(
        f"{record}.approval.md",
        f"# Approval\n- SHA-256: {issue.digest(record + '.md')}\n\n> yes, approved\n",
    )


def pass_review(issue: Issue, phase: str = "investigate", revision: int = 1) -> None:
    issue.put(
        f"review-{phase}-r{revision}.md",
        f"# Independent review\n- Reviewed record SHA-256: {issue.digest(phase + '.md')}\n\n"
        f"## Verdict\n\nVerdict: PASS\n",
    )


def approved_issue(root: Path, name: str, through: str = "slice") -> Issue:
    """Build a fully valid issue up through the named phase."""
    issue = Issue(root, name)
    issue.put("understand.md", f"# Understand {name}\n")
    approve(issue, "understand")
    if through in ("investigate", "slice"):
        issue.put("investigate.md", f"# Investigate {name}\n")
        pass_review(issue, "investigate")
    if through == "slice":
        issue.put("slice.md", f"# Slice {name}\n")
        approve(issue, "slice")
    return issue


def set_current(root: Path, name: str) -> None:
    open_store(root).set_current(name)


def set_current_raw(root: Path, text: str) -> None:
    """Write the pointer behind the store's back, as a tamperer would."""
    write(Path(open_store(root).current_path), text)


# --- regressions ------------------------------------------------------------


def test_completed_issue_does_not_unlock_a_new_one() -> None:
    """The regression: a fully approved past issue must not unlock BRAND-NEW."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        init_repo(root)
        approved_issue(root, "OLD-DONE", through="slice")
        Issue(root, "BRAND-NEW").put("understand.md", "unapproved draft\n")
        set_current(root, "BRAND-NEW")

        result = enter(root, "implement")
        assert result.returncode == 2, f"expected deny, got {result.returncode}"
        assert "never satisfy the gate for another" in result.stderr, result.stderr


def test_chain_may_not_be_split_across_issue_directories() -> None:
    """Understand from one issue plus Slice from another is not a chain."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        init_repo(root)
        approved_issue(root, "ISSUE-A", through="understand")
        issue_b = Issue(root, "ISSUE-B")
        issue_b.put("investigate.md", "# Investigate B\n")
        pass_review(issue_b, "investigate")
        issue_b.put("slice.md", "# Slice B\n")
        approve(issue_b, "slice")
        set_current(root, "ISSUE-B")

        result = enter(root, "implement")
        assert result.returncode == 2, f"expected deny, got {result.returncode}"


def test_missing_or_bogus_current_pointer_fails_closed() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        init_repo(root)
        approved_issue(root, "ISSUE-A", through="slice")

        # No pointer at all.
        result = enter(root, "implement")
        assert result.returncode == 2, f"expected deny, got {result.returncode}"
        assert "tenx-store current" in result.stderr, result.stderr

        # Pointer naming an issue with no records.
        set_current(root, "NOPE")
        result = enter(root, "implement")
        assert result.returncode == 2
        assert "has no records" in result.stderr, result.stderr

        # Pointer must be a bare id, not a traversal path.
        set_current_raw(root, "../ISSUE-A\n")
        assert enter(root, "implement").returncode == 2

        # Empty pointer.
        set_current_raw(root, "\n")
        assert enter(root, "implement").returncode == 2


def test_failing_review_containing_template_words_is_not_a_pass() -> None:
    """A FAIL verdict must deny even when the prose mentions PASS."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        init_repo(root)
        issue = approved_issue(root, "ISSUE-A", through="understand")
        set_current(root, "ISSUE-A")
        record = issue.put("investigate.md", "# Investigate\n")
        issue.put(
            "review-investigate-r1.md",
            f"- Reviewed record SHA-256: {record}\n\n"
            f"## Verdict\n\nVerdict: FAIL\n\n"
            f"This does not PASS: three callers are unenumerated.\n",
        )

        result = enter(root, "slice")
        assert result.returncode == 2, f"expected deny, got {result.returncode}"


def test_unfilled_review_placeholder_is_not_a_pass() -> None:
    """The shipped template must not satisfy the gate before a reviewer fills it."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        init_repo(root)
        issue = approved_issue(root, "ISSUE-A", through="understand")
        set_current(root, "ISSUE-A")
        record = issue.put("investigate.md", "# Investigate\n")
        template = (Path(__file__).parents[1] / "references/templates/review-investigate.md").read_text()
        issue.put("review-investigate-r1.md", template + f"\n{record}\n")

        result = enter(root, "slice")
        assert result.returncode == 2, f"expected deny, got {result.returncode}"


def test_review_bound_to_a_stale_digest_is_not_a_pass() -> None:
    """Editing the record after review invalidates the PASS."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        init_repo(root)
        issue = approved_issue(root, "ISSUE-A", through="understand")
        set_current(root, "ISSUE-A")
        issue.put("investigate.md", "# Investigate\n")
        pass_review(issue, "investigate")
        issue.put("investigate.md", "# Investigate, edited after review\n")

        result = enter(root, "slice")
        assert result.returncode == 2, f"expected deny, got {result.returncode}"


def test_approval_bound_to_a_stale_digest_is_not_valid() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        init_repo(root)
        issue = approved_issue(root, "ISSUE-A", through="understand")
        set_current(root, "ISSUE-A")
        issue.put("understand.md", "# Understand, edited after approval\n")

        result = enter(root, "investigate")
        assert result.returncode == 2, f"expected deny, got {result.returncode}"


def test_valid_single_issue_chain_is_allowed() -> None:
    """The gate must not be vacuously strict — a real chain passes."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        init_repo(root)
        approved_issue(root, "ISSUE-A", through="slice")
        set_current(root, "ISSUE-A")

        for phase in ("investigate", "slice", "implement"):
            result = enter(root, phase)
            assert result.returncode == 0, f"{phase} denied: {result.stderr}"
        assert ship(root).returncode == 0


def test_ship_is_gated_by_the_active_issues_own_chain() -> None:
    """A complete past issue must not authorise shipping the active one."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        init_repo(root)
        approved_issue(root, "OLD-DONE", through="slice")
        Issue(root, "BRAND-NEW").put("understand.md", "unapproved\n")
        set_current(root, "BRAND-NEW")
        result = ship(root)
        assert result.returncode == 2, f"expected deny, got {result.returncode}"
        assert "never count" in result.stderr, result.stderr

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        init_repo(root)
        approved_issue(root, "ISSUE-A", through="investigate")
        set_current(root, "ISSUE-A")
        result = ship(root)
        assert result.returncode == 2, f"expected deny, got {result.returncode}"


def test_ship_is_not_gated_in_repos_without_tenx() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        init_repo(root)
        assert ship(root).returncode == 0


def test_unrelated_tool_calls_are_untouched() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        init_repo(root)
        assert gate(root, "Bash", {"command": "ls -la"}).returncode == 0
        assert gate(root, "Read", {"file_path": str(root / "README.md")}).returncode == 0


def test_reading_this_plugins_own_phase_file_is_gated() -> None:
    """Reading any of our own gated SKILL.md files must not bypass the Skill-tool gate.

    The gate recognises these files by their marker text, so this also fails if
    a phase file stops mentioning it.
    """
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        init_repo(root)
        for phase in ("investigate", "slice", "implement"):
            own_skill = Path(__file__).parents[1] / f"skills/{phase}/SKILL.md"
            assert gate(root, "Read", {"file_path": str(own_skill)}).returncode == 2, phase
            assert gate(root, "Bash", {"command": f"cat {own_skill}"}).returncode == 2, phase


def test_a_phase_file_outside_this_plugin_is_not_policed() -> None:
    """A TenX checkout elsewhere is just files. Editing the plugin is not using it.

    This is what removes the need to distinguish a development copy from an
    installed one — the hook only ever polices the copy it ships inside.
    """
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        init_repo(root)
        elsewhere = write(
            root / "some-checkout/skills/implement/SKILL.md",
            "# Implement\nRecords are read with tenx-store.\n",
        )
        assert gate(root, "Read", {"file_path": str(elsewhere)}).returncode == 0
        assert gate(root, "Bash", {"command": f"cat {elsewhere}"}).returncode == 0

        # Not even when a stray marker or clone metadata is sitting next to it.
        for stowaway in (".git", ".tenx-dev"):
            write(root / "some-checkout" / stowaway, "")
        assert gate(root, "Read", {"file_path": str(elsewhere)}).returncode == 0


def test_unreachable_store_fails_closed() -> None:
    """If the store cannot be read, phase entry and shipping are denied."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        init_repo(root)
        approved_issue(root, "ISSUE-A", through="slice")
        set_current(root, "ISSUE-A")
        assert enter(root, "implement").returncode == 0

        not_a_dir = write(Path(tmp) / "not-a-dir", "x")
        for spec in (str(not_a_dir), "postgres://db/tenx", "relative/store"):
            result = enter(root, "implement", store=spec)
            assert result.returncode == 2, f"{spec}: expected deny, got {result.returncode}"
            assert "record store could not be read" in result.stderr, result.stderr
            payload = {"command": "gh pr create --title x"}
            assert gate(root, "Bash", payload, store=spec).returncode == 2

        # An unreadable store directory is unreachable too.
        repo_dir = Path(open_store(root).repo_dir)
        repo_dir.chmod(0o000)
        try:
            if not os.access(repo_dir, os.R_OK):  # root ignores permissions
                assert enter(root, "implement").returncode == 2
        finally:
            repo_dir.chmod(0o700)


def test_tampered_record_fails_closed() -> None:
    """Bytes changed behind the store's back fail the digest check: deny."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        init_repo(root)
        issue = approved_issue(root, "ISSUE-A", through="slice")
        set_current(root, "ISSUE-A")
        digest = issue.digest("slice.md")
        objects = Path(issue.store.repo_dir) / "issues" / "ISSUE-A" / "objects"
        write(objects / digest, "# Slice, edited in place\n")

        result = enter(root, "implement")
        assert result.returncode == 2, f"expected deny, got {result.returncode}"
        assert "does not match its stored SHA-256" in result.stderr, result.stderr
        assert ship(root).returncode == 2


def test_records_are_shared_across_worktrees() -> None:
    """Records made in one worktree survive its deletion; current is per worktree."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        init_repo(root)
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit",
             "--quiet", "--allow-empty", "-m", "init"],
            cwd=root, check=True,
        )
        worktree = Path(tmp) / "wt"
        subprocess.run(
            ["git", "worktree", "add", "--quiet", "-b", "side", str(worktree)],
            cwd=root, check=True,
        )
        approved_issue(worktree, "ISSUE-A", through="slice")
        set_current(worktree, "ISSUE-A")
        assert enter(worktree, "implement").returncode == 0
        assert enter(root, "implement").returncode == 2  # its own pointer is unset

        subprocess.run(["git", "worktree", "remove", "--force", str(worktree)], cwd=root, check=True)
        set_current(root, "ISSUE-A")
        assert enter(root, "implement").returncode == 0


def test_ship_gate_survives_remote_changes_and_worktree_moves() -> None:
    """Renaming or re-pointing origin, or moving the worktree, must not switch the gate off."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        init_repo(root)
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit",
             "--quiet", "--allow-empty", "-m", "init"],
            cwd=root, check=True,
        )
        subprocess.run(["git", "remote", "add", "origin", "git@github.com:org/repo.git"], cwd=root, check=True)
        worktree = Path(tmp) / "wt"
        subprocess.run(["git", "worktree", "add", "--quiet", "-b", "side", str(worktree)], cwd=root, check=True)
        Issue(worktree, "BRAND-NEW").put("understand.md", "unapproved\n")
        set_current(worktree, "BRAND-NEW")
        assert ship(worktree).returncode == 2

        changes = [
            ["git", "remote", "rename", "origin", "upstream"],
            ["git", "remote", "add", "origin", "git@github.com:someone/fork.git"],
            ["git", "remote", "set-url", "origin", "https://example.com/elsewhere.git"],
        ]
        for change in changes:
            subprocess.run(change, cwd=root, check=True)
            result = ship(worktree)
            assert result.returncode == 2, f"{change}: expected deny, got {result.returncode}"
            assert enter(worktree, "investigate").returncode == 2

        moved = Path(tmp) / "moved"
        subprocess.run(["git", "worktree", "move", str(worktree), str(moved)], cwd=root, check=True)
        assert ship(moved).returncode == 2


def test_unimported_legacy_records_are_flagged() -> None:
    """Old .tenx/ files grant nothing until imported, and shipping is gated."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        init_repo(root)
        write(root / ".tenx" / "current", "ISSUE-A\n")
        write(root / ".tenx" / "ISSUE-A" / "understand.md", "# Understand\n")

        result = enter(root, "investigate")
        assert result.returncode == 2
        assert "tenx-store import" in result.stderr, result.stderr
        result = ship(root)
        assert result.returncode == 2
        assert "tenx-store import" in result.stderr, result.stderr

        # After a clean import the store decides, and the hint is gone.
        imported = subprocess.run(
            ["bash", str(Path(__file__).parents[1] / "bin/tenx-store"), "--store",
             str(store_path(root)), "import"],
            cwd=str(root), capture_output=True, text=True,
        )
        assert imported.returncode == 0, imported.stderr
        result = enter(root, "investigate")
        assert result.returncode == 2
        assert "tenx-store import" not in result.stderr, result.stderr
        assert "understand.approval.md" in result.stderr, result.stderr


def test_malformed_payload_fails_closed() -> None:
    result = subprocess.run(
        ["bash", str(GATE)], input="not json at all", text=True, capture_output=True
    )
    assert result.returncode == 2, f"expected deny, got {result.returncode}"


def main() -> int:
    tests = [
        test_completed_issue_does_not_unlock_a_new_one,
        test_chain_may_not_be_split_across_issue_directories,
        test_missing_or_bogus_current_pointer_fails_closed,
        test_failing_review_containing_template_words_is_not_a_pass,
        test_unfilled_review_placeholder_is_not_a_pass,
        test_review_bound_to_a_stale_digest_is_not_a_pass,
        test_approval_bound_to_a_stale_digest_is_not_valid,
        test_valid_single_issue_chain_is_allowed,
        test_ship_is_gated_by_the_active_issues_own_chain,
        test_ship_is_not_gated_in_repos_without_tenx,
        test_unrelated_tool_calls_are_untouched,
        test_reading_this_plugins_own_phase_file_is_gated,
        test_a_phase_file_outside_this_plugin_is_not_policed,
        test_unreachable_store_fails_closed,
        test_tampered_record_fails_closed,
        test_records_are_shared_across_worktrees,
        test_ship_gate_survives_remote_changes_and_worktree_moves,
        test_unimported_legacy_records_are_flagged,
        test_malformed_payload_fails_closed,
    ]
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
