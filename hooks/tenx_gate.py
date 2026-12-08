#!/usr/bin/env python3
"""TenX deterministic phase gate.

Blocks entry to Investigate/Slice/Implement unless valid, digest-bound records
exist in the TenX record store, and blocks PR/MR creation in TenX-managed
worktrees without the full approval chain. Exit 2 = deny (stderr is shown to the
model); exit 0 = allow.

Every check is per-issue: the records of one issue, the worktree's current issue,
must satisfy the whole prefix chain for the requested phase. Approvals never
combine across issues.

Records are read only through store/tenx_store.py. The gate fails closed: if the
store cannot be reached, or a record fails its digest check, the gated action is
denied.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import sys

SKILL_RE = re.compile(r"skills/(investigate|slice|implement)/SKILL\.md")
PATH_RE = re.compile(r"(\S*skills/(?:investigate|slice|implement)/SKILL\.md)")
SHIP_RE = re.compile(r"\bgh\s+pr\s+create\b|\bglab\s+mr\s+create\b")

# The reviewer's verdict must be its own line, written verbatim. An unfilled
# template placeholder ("Verdict: <PASS or FAIL>") must never satisfy this.
VERDICT_PASS_RE = re.compile(r"^[ \t]*Verdict:[ \t]*PASS[ \t]*$", re.MULTILINE)

# This hook governs the plugin it ships inside, and only that copy. The module
# lives at <plugin_root>/hooks/tenx_gate.py.
PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STORE_DIR = os.path.join(PLUGIN_ROOT, "store")

# Gated phase files mention the store CLI; that is how they are recognised.
PHASE_FILE_MARKER = "tenx-store"

NO_FABRICATION = (
    "A denial is an instruction to run the owning phase, NEVER to create or store the "
    "missing record yourself: an approval record is valid only when it quotes the user's "
    "literal approving message and embeds the approved record's current SHA-256; a review "
    "PASS is valid only as an independent reviewer's verbatim output embedding the reviewed "
    "record's SHA-256 on a line reading exactly 'Verdict: PASS'. Fabricating either is "
    "the gravest TenX control violation."
)

REQ = {
    "understand": (
        "understand.md plus understand.approval.md quoting the user's approval and "
        "embedding understand.md's current SHA-256"
    ),
    "investigate": (
        "investigate.md plus review-investigate-r<N>.md whose verdict line reads exactly "
        "'Verdict: PASS' and which embeds investigate.md's current SHA-256"
    ),
    "slice": (
        "slice.md plus slice.approval.md quoting the user's approval and embedding "
        "slice.md's current SHA-256"
    ),
}

# Which records a phase requires, in order. The phase itself is not included:
# entering Slice requires Understand and Investigate, not Slice.
CHAIN = {
    "investigate": ["understand"],
    "slice": ["understand", "investigate"],
    "implement": ["understand", "investigate", "slice"],
}


def read_text(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


def is_tenx_phase_file(path: str) -> bool:
    return os.path.isfile(path) and PHASE_FILE_MARKER in read_text(path)


def is_own_plugin_file(path: str) -> bool:
    """True when the path is one of THIS plugin's own files.

    Reading a phase file directly is how the Skill gate gets sidestepped, so
    those reads are blocked — but only for the copy this hook belongs to. A
    checkout of the TenX source somewhere else is just files on disk: editing
    the plugin is not using it, and the hook has no business policing it. That
    also removes any need to tell a development copy from an installed one,
    which is guesswork the hook kept getting wrong.
    """
    try:
        return os.path.commonpath(
            [os.path.realpath(path), os.path.realpath(PLUGIN_ROOT)]
        ) == os.path.realpath(PLUGIN_ROOT)
    except (OSError, ValueError):  # different drives, or an unresolvable path
        return False


def gated_phase_from_path(path: str) -> str | None:
    match = SKILL_RE.search(path)
    if match and is_own_plugin_file(path) and is_tenx_phase_file(path):
        return match.group(1)
    return None


def load_store_module():
    """Import this plugin's own store module. Any failure propagates: fail closed."""
    if STORE_DIR not in sys.path:
        sys.path.insert(0, STORE_DIR)
    import tenx_store  # noqa: PLC0415 - imported only when a gated action needs it

    return tenx_store


def record_text(store, issue: str, name: str) -> str:
    record = store.get_record(issue, name)
    return "" if record is None else record.data.decode("utf-8", errors="replace")


def approval_valid(store, issue: str, record: str, approval: str) -> bool:
    """The approval must embed the record's CURRENT sha256 — this binds the
    approval to exact content and forces record/approval separation."""
    digest = store.record_digest(issue, record)
    if digest is None:
        return False
    return digest in record_text(store, issue, approval)


def understand_ok(store, issue: str) -> bool:
    return approval_valid(store, issue, "understand.md", "understand.approval.md")


def investigate_ok(store, issue: str) -> bool:
    digest = store.record_digest(issue, "investigate.md")
    if digest is None:
        return False
    for info in store.list_records(issue):
        if not fnmatch.fnmatchcase(info.name, "review-investigate-*.md"):
            continue
        text = record_text(store, issue, info.name)
        if VERDICT_PASS_RE.search(text) and digest in text:
            return True
    return False


def slice_ok(store, issue: str) -> bool:
    return approval_valid(store, issue, "slice.md", "slice.approval.md")


CHECKS = {
    "understand": understand_ok,
    "investigate": investigate_ok,
    "slice": slice_ok,
}


def missing_for(store, issue: str, required: list[str]) -> list[str]:
    return [name for name in required if not CHECKS[name](store, issue)]


def legacy_hint(store) -> str:
    """Point at an old .tenx/ directory that has not been imported yet."""
    legacy = load_store_module().legacy_records_pending(store.location.worktree_path)
    if legacy:
        return (
            " Old-style records exist at %s; they count only once imported with "
            "`tenx-store import`." % legacy
        )
    return ""


def active_issue(store) -> tuple[str | None, str | None]:
    """Resolve the issue this worktree is working on.

    The gate verifies ONE issue: the worktree's current issue in the store.
    Without that pointer there is no way to tell an approved past issue from the
    unapproved new one, so a completed issue would silently unlock every later
    phase. Returns (issue, error_message).
    """
    issue = store.get_current()
    if issue is None:
        return None, (
            "no current issue is set for this worktree (`tenx-store current` is empty). "
            "The gate verifies the records of exactly one issue; without the pointer, a "
            "previously completed issue would unlock this phase. Route via tenx:index, which "
            "determines <issue-id> and sets it with `tenx-store set-current`.%s"
            % legacy_hint(store)
        )
    if not store.issue_exists(issue):
        return None, (
            "the current issue %r has no records in the store (%s)"
            % (issue, store.describe())
        )
    return issue, None


def deny(message: str) -> None:
    sys.stderr.write(message + " " + NO_FABRICATION)
    sys.exit(2)


def parse_request(data: dict) -> tuple[str | None, bool]:
    """Return (gated_phase, is_ship_attempt) for this tool call."""
    tool = data.get("tool_name") or ""
    tool_input = data.get("tool_input") or {}
    cwd = data.get("cwd") or os.getcwd()
    phase: str | None = None
    ship = False

    if tool == "Skill":
        skill = (tool_input.get("skill") or "").strip()
        if skill in ("tenx:investigate", "tenx:slice", "tenx:implement"):
            phase = skill.split(":", 1)[1]
    elif tool == "Read":
        phase = gated_phase_from_path(tool_input.get("file_path") or "")
    elif tool == "Bash":
        command = tool_input.get("command") or ""
        match = PATH_RE.search(command)
        if match:
            path = match.group(1).strip("'\"")
            if not os.path.isabs(path):
                path = os.path.join(cwd, path)
            phase = gated_phase_from_path(path)
        if SHIP_RE.search(command):
            ship = True
    return phase, ship


def run(data: dict) -> int:
    phase, ship = parse_request(data)
    if phase is None and not ship:
        return 0

    cwd = data.get("cwd") or os.getcwd()
    tenx_store = load_store_module()
    try:
        return check(tenx_store.open_store(cwd), phase, ship)
    except tenx_store.StoreError as exc:
        deny(
            "TenX gate (deterministic hook): the TenX record store could not be read (%s), so "
            "the records for this %s could not be verified. Fix the store (see `tenx-store "
            "info`, and TENX_STORE) and retry; never work around the gate."
            % (exc, "PR/MR creation" if phase is None else "phase entry")
        )
    return 2  # unreachable: deny exits


def check(store, phase: str | None, ship: bool) -> int:
    where = "%s, worktree %s" % (store.describe(), store.location.worktree_path)

    if ship:
        # Only gate shipping in worktrees where TenX is engaged: a current issue is
        # set, or old-style .tenx/ records sit in the worktree.
        engaged = store.get_current() is not None or bool(legacy_hint(store))
        if engaged:
            issue, error = active_issue(store)
            if issue is None:
                deny(
                    "TenX ship gate (deterministic hook): this worktree is TenX-managed but %s. "
                    "If this PR is intentionally outside TenX, ask the user to confirm before "
                    "shipping." % error
                )
            missing = missing_for(store, issue, ["understand", "investigate", "slice"])
            if missing:
                deny(
                    "TenX ship gate (deterministic hook): PR/MR creation for %s requires the "
                    "full valid approval chain in that issue's own records (%s). Missing or "
                    "invalid: %s. Approvals recorded under a different issue never count. "
                    "Complete the owning phases first. If this PR is intentionally outside "
                    "TenX, ask the user to confirm before shipping."
                    % (issue, where, "; ".join(REQ[name] for name in missing))
                )
        if phase is None:
            return 0

    issue, error = active_issue(store)
    if issue is None:
        deny(
            "TenX gate (deterministic hook): cannot enter %s — %s. Records exist only in the "
            "TenX record store (%s), read and written with `tenx-store`. Request detail is "
            "never a record and never an approval. With no valid records the phase is "
            "Understand." % (phase, error, where)
        )
    missing = missing_for(store, issue, CHAIN[phase])
    if missing:
        deny(
            "TenX gate (deterministic hook): cannot enter %s for %s — missing or invalid: %s. "
            "Records for one issue never satisfy the gate for another. Request detail is never "
            "a record and never an approval. Route via tenx:index; with no valid records the "
            "phase is Understand."
            % (phase, issue, "; ".join(REQ[name] for name in missing))
        )
    return 0


def main(argv: list[str]) -> int:
    try:
        data = json.loads(argv[1]) if len(argv) > 1 else json.load(sys.stdin)
    except Exception as exc:  # fail closed: an unreadable payload is not a pass
        sys.stderr.write(
            "TenX gate: could not parse the hook payload (%s). Refusing to allow an "
            "unverified phase entry. %s" % (exc, NO_FABRICATION)
        )
        return 2
    try:
        return run(data)
    except SystemExit:
        raise
    except Exception as exc:  # fail closed: an internal error is not a pass
        sys.stderr.write(
            "TenX gate: internal error while verifying records (%r). Refusing to allow an "
            "unverified phase entry. %s" % (exc, NO_FABRICATION)
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
