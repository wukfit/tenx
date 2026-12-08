---
name: slice
description: Turn an exact approved TenX investigation into user-approved cohesive, reviewable, independently mergeable and deployable slices. Use after Investigate approval or when implementation scope grows semantically.
---

# Slice

Read the [shared controls](${CLAUDE_PLUGIN_ROOT}/references/controls.md) completely before acting, unless you have already read them in full in this session — they do not change mid-session. An unreadable linked file is a hard stop: report it and stop. Require the exact approved Understand record and the PASS-reviewed Investigate record: verify both with `tenx-store` per shared controls and quote the approval and `PASS` verbatim in your phase-entry statement; missing, mismatched or unquotable returns to the owning phase. Request detail is never a record.

## Goal — CRITICAL

Agree reviewable, mergeable and deployable deliverables.

## Work

1. Propose the smallest safe slices. Prefer interface contracts across ownership boundaries and inert additive seams before activation.
2. For each slice record outcome/criteria, repository/system, expected modules/files, generated/non-generated estimates and command, verification, exclusions, safe intermediate state and re-entry.
3. Classify every dependency separately as development, merge, deployment or activation. Require evidence for each; do not infer one from another. Never stack pull requests: every slice branches from and targets the default branch, and a slice depending on another slice's code is blocked from implementation until that slice is merged. An inert contract or stub is independent unless evidence proves otherwise.
4. Keep one cohesive outcome or seam with its tests. Eight non-generated files or 400 changed non-generated lines are warnings, not limits or targets. Never split implementation from tests, create test-only bookkeeping slices or reshape code to hit counts.
5. For a larger slice, explain why it is the smallest coherent unit and compare reasonable splits. Judge semantic breadth, coupling, repetition and reviewability; mechanical refactors may legitimately touch many files.
6. Persist the sequence from its template with `tenx-store put <issue-id> slice.md --file <draft>` and show its name and digest. Independently review decomposition, coupling, size, dependency classes, order, deployment states and independent merge/deploy safety, following the [review protocol](${CLAUDE_PLUGIN_ROOT}/references/review-protocol.md); persist the reviewer's verbatim output with `tenx-store put` as `review-slice-r<N>.md`.
7. Present the sequence, then stop and request its separate explicit approval. On approval (tracker writes were granted with the Understand approval), store `slice.approval.md` with `tenx-store put`, then create/link the parent and one child ticket per slice in the shared tracker (in the owning project or repository), including outcome, criteria, dependencies, safety, expected scope, verification and exclusions — and show the created ticket identifiers or URLs in your message. If no tracker tool is available, that is `Blocked`: ask the user. Approval without the tickets shown is an unfinished phase.

## Evidence

Approved sequence revision/location and quoted approval; raw/generated estimates; dependency classification; full review history, resolutions and matching `PASS`.

## Gate — CRITICAL

Pass only when the user approves the exact independently passed sequence and every slice is cohesive, reviewable and independently mergeable/deployable under its recorded prerequisites.
