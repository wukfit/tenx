# TenX

Evidence-gated software delivery from stakeholder alignment through reviewed pull request.

TenX is a Claude Code plugin (also usable from the Codex plugin manifest). It splits delivery
into four phases and refuses to let an agent skip one. Each phase stores a record, and each
gate checks that record's digest against a persisted approval or an independent review. Intent,
confidence and a detailed prompt never count as approval.

## Install

Add the marketplace, then install the plugin:

```bash
/plugin marketplace add wukfit/tenx
```

```bash
/plugin install tenx@wukfit
```

Then start work with the router skill:

```
Use TenX to deliver this issue.
```

## The four phases

| Phase | Skill | Produces | Passes when |
| --- | --- | --- | --- |
| Understand | `tenx:understand` | `understand.md` | The user explicitly approves the presented record |
| Investigate | `tenx:investigate` | `investigate.md` | An independent reviewer returns `Verdict: PASS` |
| Slice | `tenx:slice` | `slice.md` | The user explicitly approves the slice sequence |
| Implement | `tenx:implement` | `implement-<slice>.md`, a PR | One approved slice ships green |

`tenx:index` is the router. It sets the worktree's current issue, lists the issue's records with
their verified digests, and selects the earliest phase whose entry evidence is missing.

Approving Understand also authorises tracker writes for the issue. Approving the slice sequence
also authorises implementing those slices in order, one green PR at a time, with no further
per-slice approval.

## Records

Records live in the TenX record store, outside the repository, and are read and written only
through the `tenx-store` CLI (`bin/tenx-store`). `<issue-id>` is the tracker ticket id when one
exists, otherwise a kebab-case slug of the problem statement. Each issue holds:

```
understand.md
understand.approval.md     # quoted user approval + revision id + record digest
investigate.md
review-investigate-r1.md   # independent reviewer output, verbatim
slice.md
slice.approval.md
implement-<slice>.md
```

An approval record holds three things: the user's quoted approving response, the record's
revision id (`r1`, `r2`, …), and the record's SHA-256 at approval. A record is "approved" only
while its current digest still matches. Changing an approved record creates a new revision and
invalidates the approval.

Templates for every record, approval and review are in `references/templates/`.

### The record store

The store keeps each record's exact bytes with its SHA-256, the current issue, driver state,
subtask claims and an event log. Records are keyed by repository (its `origin` URL, or its git
directory when it has no remote), so every worktree and clone of a repository shares them and
deleting a worktree loses nothing. The current issue is kept per worktree, so parallel sessions
never switch each other's issue. On first write, both keys are pinned in small files inside the
git directory (`tenx-store-repo-key`, `tenx-store-worktree-key`), so renaming a remote, moving a
worktree or renaming the checkout keeps them.

```bash
bin/tenx-store set-current PROJ-123
```

```bash
bin/tenx-store put PROJ-123 understand.md --file /tmp/understand.md
```

```bash
bin/tenx-store list PROJ-123
```

Other commands: `get`, `digest`, `current`, `issues`, `state get|put` (driver state as JSON),
`claim acquire|release|show` (atomic subtask claims with an owner and a lease), `events
append|read` (JSONL event log), `info` and `import`. Run `bin/tenx-store --help` for details.

The store's location comes from `TENX_STORE`: an absolute path or a `file://` URL. It defaults to
`~/.local/share/tenx/store` (or `$XDG_DATA_HOME/tenx/store`). Set it in Claude Code's `env`
settings so the hook and the skills see the same store. Only the file-system backend exists
today; `store/tenx_store.py` defines the backend interface a database backend would implement.

Repositories with records in the old `.tenx/<issue-id>/` layout import them once, byte for byte,
so existing approvals stay valid. A clean import writes `.tenx/IMPORTED`, after which the gate
and the router stop asking for it. A conflict changes nothing; `--force` overwrites stored
records and is for the user to choose:

```bash
bin/tenx-store import
```

## The gate hook

`hooks/tenx_gate.py` (via `hooks/tenx-gate.sh`) is a `PreToolUse` hook. It deterministically
blocks:

- reading `skills/{investigate,slice,implement}/SKILL.md` without the full prefix chain of valid
  records for the active issue;
- `gh pr create` / `glab mr create` in a TenX-managed repo without that chain.

The hook reads records only through the store. The whole chain must be satisfied by the records
of one issue, the worktree's current issue. Approvals never combine across issues. The hook fails
closed: if `python3` is missing, the verifier cannot run, the store cannot be read, or a record
fails its digest check, the call is denied. A denial is an instruction to run the owning phase,
never to store the missing record yourself.

## Standalone skills

These work independently of the phase chain:

- `tenx:commit-changes` — conventional-commit messages for the working tree.
- `tenx:ship-changes` — branch, commit, push and open a PR/MR on the project's forge.
- `tenx:pr-review-responder` — fetch PR review comments, fix or explain, reply per thread.
- `tenx:quality-gate` — pre-PR review: mechanical scans plus delegated bucket agents (`tenx:quality-bucket-reviewer`, pinned to sonnet at medium effort).

## Layout

```
.claude-plugin/   Claude Code plugin + marketplace manifests
.codex-plugin/    Codex plugin manifest
bin/              tenx-store CLI
hooks/            phase gate and its tests
store/            record store module and its tests
references/       controls, definitions, review protocol, record templates
skills/           one directory per skill
```

`references/controls.md` holds the rules every phase applies. `references/definitions.md` and
`references/review-protocol.md` are loaded on demand, not upfront.

## Tests

```bash
python3 hooks/test_tenx_gate.py && python3 store/test_tenx_store.py
```

```bash
python3 skills/quality-gate/scripts/test_quality_scan.py && python3 skills/quality-gate/scripts/test_enumerations.py
```

The hook, the store and the quality-gate scripts require Python 3.9 or newer, standard library only.
