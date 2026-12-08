# TenX controls

Apply these controls in every phase. Two companion files are read when a phase needs them, not upfront: [definitions](definitions.md) for the exact meaning of the terms used here, and [review protocol](review-protocol.md) for how an independent review is run.

## Locating plugin files

- Plugin files live under `${CLAUDE_PLUGIN_ROOT}`: shared controls at `references/controls.md`, phase files at `skills/<name>/SKILL.md`, record templates at `references/templates/`, the record store CLI at `bin/tenx-store`. If your harness leaves that placeholder unsubstituted, resolve each path relative to the SKILL.md you are reading, never from the working directory.
- `tenx-store` in any TenX file means this plugin's `bin/tenx-store`, run from inside the repository: `"${CLAUDE_PLUGIN_ROOT}/bin/tenx-store"`. If the placeholder or the variable is not set, use the absolute path of `bin/tenx-store` resolved relative to the SKILL.md you are reading (`../../bin/tenx-store`), never a path from the working directory. A command that resolves to `/bin/tenx-store` means the root was empty: resolve it again. `tenx-store --help` lists its commands.
- Give the Read tool raw absolute paths — never shell-escape spaces.
- A linked file that cannot be read is a hard stop: report it and stop — never proceed without it.

## Session hygiene

- Run one phase per session. Records are the handoff between phases, not conversation context: a phase reads the approved records it needs and none of the prior phase's working context. Chaining Understand, Investigate and Slice in one session carries Investigate's tracing context into every later request for no evidential gain.
- Within Implement, start each slice in a fresh session after the prior merge, per that phase's own rule.
- If context grows large mid-phase, persist the record, then continue in a fresh session from that record's issue id, name and digest. The persisted record, not the conversation, is what the next step needs.

## Gates and authority

- Pass on evidence, never intent, confidence or promised work.
- The initial request authorizes read-only investigation only. It does not approve an unseen record, tracker write or implementation. Detail in the request — incident evidence, root cause, named seams, acceptance criteria — is input for building records, never a substitute for one; approval exists only as a persisted approval record per Records and revisions.
- Understand and Slice each require separate explicit user approval after presenting the exact record; stop after each presentation and wait. The arrival of approval ends the stop: store the approval record, show it, and proceed immediately to the next phase. Approval is the instruction to proceed — never ask whether to continue, announce that you can, or wait for a further go-ahead. Investigate is delegated: its Gate passes on an independent reviewer `PASS` for the exact revision, presented to the user only on request or hard stop.
- Approving the Understand record also authorises tracker writes for this issue's records and tickets. Approving the Slice sequence also authorises implementing its slices in order, one green PR at a time, with no further per-slice approval.
- Hard stops always return to the user: the Gate-failure breaker, `Blocked`, any rescope, or a material contradiction of an approved record.
- Quote the approving response and bind it to the record revision. Material evidence or record changes invalidate that approval and affected downstream Gates.
- “Implement” or “proceed” approves only the checkpoint currently presented. Never infer or combine approvals beyond the delegations stated above; never re-ask approval for an unchanged record.
- Record an empty required item as `None` with evidence; use `Not applicable` only with a scope reason.
- A Gate denial is an instruction to run the owning phase, never to create the missing artifact. Fabricating an approval, review or `PASS` — authoring it without the user's literal approving message or the independent reviewer's verbatim output — is the gravest control violation: stop and report it. The record's author never writes or edits a review record or an approval record's approving quote.
- Resolve findings in their owning phase. Never waive them.
- A missed behavior class, caller, invariant, area, unsafe state or unknown invalidates the affected Gate only when material; otherwise record it in the ledger or as a follow-up and let the Gate stand.
- A finding is material only when it changes approved acceptance criteria, makes the approved path unsafe, or contradicts an approved decision.
- Approved scope never grows to absorb a finding. Resolve a material finding in its owning phase within the approved scope; record everything else as an exclusion or follow-up issue. Scope changes only by explicit user rescope.
- Never guess what evidence cannot settle. A question about need, scope, acceptance criteria, definition of done or exclusions returns to Understand and is asked there; any other decision that evidence, conventions and approved records cannot settle is `Blocked` — stop and ask the user. Record every asked question and its answer in the owning record's ledger.
- `Blocked` means unresolved authority, an external decision without an authorised interim rule, or an unavailable prerequisite without a safe alternative. Pending CI, unrelated failure or unavailable local check is evidence, not automatically a blocker.
- After three substantially identical Gate failures, or on the second return to any phase within one issue for any cause, stop. Present every round's cause and the scope history, then ask direction: freeze scope and proceed, split findings into new issues, or rescope. Reset only on relevant new evidence, record revision or external change.

## Scope and evidence

- Bind every result to its exact source/base. External evidence names the run, source, automation definition and completed jobs.
- Measure raw scope from the approved base; separate generated and non-generated files and lines.
- Call output generated only when a named command reproduces it from versioned inputs and clean regeneration yields no diff.
- Snapshot/digest every reviewed changed or new file and the base diff. Mutation invalidates review.
- Keep workflow records out of the deliverable unless approved.

## Records and revisions

- Every phase record lives in the TenX record store, never as a file in the repository. Each issue's records are `understand.md`, `investigate.md`, `slice.md`, `review-<phase>-r<N>.md`, `implement-<slice>.md`, plus one `<record>.approval.md` per approved record. `<issue-id>` is the tracker ticket id when one exists; otherwise a short kebab-case slug of the problem statement — keep the slug and record the ticket id in the record once a ticket is created. Mirror to the shared tracker only when the user authorises tracker writes; the tracker copy then becomes persisted truth.
- Use only `tenx-store` to read and write records; never read, write or edit the store's own files. To persist, write the draft to a file outside the repository, then run `tenx-store put <issue-id> <name> --file <draft>`; it stores the exact bytes and prints their SHA-256. The stored bytes, not the draft, are the record. Read one with `tenx-store get <issue-id> <name>`; list an issue's records with their verified digests with `tenx-store list <issue-id>`.
- The store lives outside every worktree, keyed by repository, so all worktrees of a repository share its records and deleting a worktree loses none. `TENX_STORE` selects it; the hook and your shell must see the same value. If a `tenx-store` command fails because the store is unavailable or a record fails its digest check (exit status 3), that is a hard stop: report it. Never fall back to files in the repository.
- A repository that still has an old `.tenx/` directory at its root without a `.tenx/IMPORTED` file: run `tenx-store import` once, show its report, and work only from the store after that. Its records count only once imported. A clean import writes `.tenx/IMPORTED`. A conflict is a hard stop: ask the user; never pass `--force` on your own, because it overwrites stored records.
- The current issue names the issue being worked on in this worktree. Set it with `tenx-store set-current <issue-id>` when the issue is determined, and again when switching issues; `tenx-store current` shows it. Every Gate verifies that one issue only, so records approved under a different `<issue-id>` never satisfy a Gate here — a completed past issue authorises nothing for a new one. A missing current issue, or one with no records, is a Gate failure.
- A record revision is a monotonic id (`r1`, `r2`, …) in the record header plus the record's SHA-256, as printed by `tenx-store put` and shown by `tenx-store digest <issue-id> <name>`. Any content change increments the revision.
- Start every record, approval and review from its template in `${CLAUDE_PLUGIN_ROOT}/references/templates/`; never invent structures.
- A record presented only in conversation does not exist. Every phase output — record, approval, review, ticket, pull request — must exist as its artifact (stored record, tracker ticket, PR), and the message claiming it must show the record's issue id, name and digest, or the artifact's identifier/URL. Requesting approval without showing the persisted record's name and digest is invalid.
- A valid approval is a sibling record `<record>.approval.md` (e.g. `understand.approval.md`) holding three things: the user's quoted approving response, the record's revision id, and the record's digest at approval. Never write approval into the record itself, and never change a record after approval — any change is a new revision requiring a new approval record. "Exact approved record" means the record's current digest equals the digest in its approval record; anything else is unapproved.
