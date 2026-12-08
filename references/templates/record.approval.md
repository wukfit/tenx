# Approval — <record name> (r<N>)

- Record: <issue-id>/<record name> in the TenX record store
- Revision: r<N>
- SHA-256: <the record's digest at approval, from `tenx-store digest <issue-id> <record name>`>
- Approving message (user, verbatim):

> <the user's approving reply, pasted exactly>

Stored as `<record>.approval.md` (e.g. `understand.approval.md`) with `tenx-store put`, only after the user's approving message exists. Never authored on the user's behalf — that is fabrication.
