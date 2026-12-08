---
name: index
description: Route broad TenX software-delivery requests to Understand, Investigate, Slice or Implement. Use when the user asks to use TenX, deliver an issue through TenX, continue TenX work, or is unsure which TenX phase applies.
---

# TenX

Read the [shared controls](${CLAUDE_PLUGIN_ROOT}/references/controls.md) completely before acting. An unreadable linked file is a hard stop: report it and stop.

Execute these steps in order and show each result in your response before selecting a phase:

1. If an old `.tenx/` directory exists at the repository root without a `.tenx/IMPORTED` file, run `tenx-store import` and show its report. A conflict is a hard stop: ask the user, and never pass `--force` on your own. Then determine `<issue-id>` per shared controls, run `tenx-store set-current <issue-id>`, and show the output of `tenx-store current`. Every Gate verifies only the issue this names, so a stale current issue routes the whole issue wrongly.
2. Run `tenx-store list <issue-id>` and show the output (or the error). Each line is a record name, its verified SHA-256 and its size.
3. For each record present: take its digest from step 2 and quote its sibling approval record (`tenx-store get <issue-id> <record>.approval.md`) or review `PASS` verbatim.
4. Select the earliest phase below whose entry evidence is missing. State the selected phase, the files checked, the digest results and the quoted approvals. A phase selection without the step 2 output shown is invalid.

Phases:

1. [Understand](../understand/SKILL.md): a stored `understand.md` with a valid `understand.approval.md` (quoted user response, revision id, digest matching the record) does not exist.
2. [Investigate](../investigate/SKILL.md): approved `understand.md` exists, but no `investigate.md` whose review history ends in `PASS` for its current digest.
3. [Slice](../slice/SKILL.md): approved `understand.md` and PASS-reviewed `investigate.md` exist, but no `slice.md` with a valid `slice.approval.md`.
4. [Implement](../implement/SKILL.md): all three records verify by digest and one slice from the approved sequence is selected — Slice approval is the implementation authority.

The request prompt is never a record. "I have approved alignment from the incident context", "the request", or "the prompt" is always an error: alignment approval exists only as the persisted `understand.approval.md`. However detailed the request — incident evidence, root cause, required behavior, acceptance criteria — it is input to Understand, not an approval, an investigation or a slice. "Deliver", "fix" or "implement" in the request authorizes entering the process, never skipping phases. Never reconstruct missing approval from intent, summaries, request detail or later work. If evidence changed, return to its owning phase. Read and follow the selected phase file completely; load no later phase early.
