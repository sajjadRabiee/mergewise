---
name: mergewise
description: Review a GitLab merge request or GitHub pull request on request, with mergewise. Use when the user pastes a merge request or pull request URL or reference and asks for a review, asks "what am I asked to review", or wants to post a review they picked. Verified findings only, every one checked before it is shown; the user picks what is posted; nothing is posted without an explicit yes; the user can approve and record lessons afterwards.
---

# mergewise (interactive)

Review one change request, or a set that forms one change across repositories, the way the mergewise service does,
with the user in the loop: verified findings, the user's pick, nothing posted without their yes. All posted text is
in English unless the user says otherwise.

The references next to this file are the same ones the automatic reviewer follows: `references/verification.md`
(the gate, severities, comment style), `references/style.md`, `references/legibility.md`, `references/cross-repo.md`
and `references/learn.md`.

| | |
|---|---|
| Change-request key | `<connection>:<repo>:<number>`, e.g. `gl-1:acme/api:12`; `mergewise --json status` lists open requests with `ref` (the key) and `display_ref` |
| Fetch | `mergewise host fetch <key>` (metadata, diff refs, per-file diffs), `mergewise host threads <key>`, `mergewise host clone <key>` (prints the clone path `<R>`) |
| Post | `mergewise host post <key> <payload.json>` (the connection's write token; prints what landed) |
| Approve | `mergewise host approve <key>` |
| Memory | the mergewise data dir's `memory/` (`~/.local/share/mergewise/memory` by default, `$MERGEWISE_HOME/data/memory` when set) |
| Severity | `blocker` · `major` · `minor` · `nit` |
| Confidence | `high` · `medium` · `low` |

## 0. Memory

Before reading any diff, read `memory/profile.md` (how the user ranks and phrases), `memory/lessons/_general.md` and
`memory/lessons/<connection>/<repo-slug>.md` for every repo involved, as facts to check first.

## 1. Select

- A URL or reference: find its key in `mergewise --json status` (`queue[].display_ref` or `web_url`). Not listed (not
  a review request of a watched repo): ask the user which connection it belongs to and build the key from it.
- Several: one change across repos; `references/cross-repo.md` applies.
- Nothing: show the queue from `mergewise status` and let the user pick.

## 2. Fetch and read by SHA

`mergewise host fetch <key>`, then `mergewise host threads <key>`, then `mergewise host clone <key>`. Check that
`git -C <R> rev-parse refs/mr/<number>` equals `diff_refs.head_sha`; on a mismatch run clone once more, and if they
still disagree, stop and say so. Read code only by SHA (`git -C <R> show <H>:<path>`, `git -C <R> diff <B> <H> --
<path>`, `git -C <R> grep -n -e '<pattern>' <H> -- <dir>`). Never touch the user's own checkouts beyond reading.

Dedupe first: anything already raised in a thread, open or resolved, is dropped.

## 3. Passes

Legibility first (`references/legibility.md`), then correctness (bugs, security, data loss, broken callers; a
refactor claimed as pure gets an equivalence check), design and style (`references/style.md`, rule ids on every row),
cross-repo when there are several change requests, and a what-and-why paragraph.

## 4. Gate

Every candidate through the six checks in `references/verification.md`: a finding, an intent question, or dropped
with the failed check named. When in doubt, drop.

## 5. Report and pick

Show one table: `# | display ref | file:line | severity | confidence | pass | issue | suggested comment`, ranked by
severity, then confidence, then the profile ("Rules I always post" up, "Rules I let go" to the bottom with a note).
Below it: the dropped candidates (one line each, with the failed check) and the what-and-why paragraph.

Settle contested rows first (`confidence: low`, or a row that turns on intent): re-read the deciding code; if it
still turns on intent, ask one targeted question about that row.

Then let the user pick with `AskUserQuestion` (multiSelect, up to 16 findings per call). They may answer with edits;
their text replaces the suggested comment verbatim. Nothing picked: say so and offer a summary-only post.

## 6. Publish

Nothing is posted before two things: the head check and an explicit yes.

1. Run `mergewise host fetch <key>` again and compare `diff_refs.head_sha` with the one you read. Moved: post nothing;
   tell the user (old → new) and offer to review the new head.
2. Show the exact summary and the comments about to be posted and ask once: post this? Only a plain yes continues.
3. Write the payload with the Write tool:

```json
{"comments": [{"file": "<new path>", "line": 12, "old_line": null, "body": "<approved text, verbatim>",
  "rule": "<rule id>", "pass": "<pass>", "severity": "minor", "confidence": "high", "kind": "finding"}],
 "summary": "<what-and-why paragraph>\n\n**Verdict**: Needs changes\n\n- <one line per posted comment>"}
```

`line` is the new-file line confirmed by gate check 5; `old_line` only for a deleted line; neither for a file-level
note. The verdict line follows the highest severity posted: `blocker` → `**Verdict**: Critical issues`, any other →
`**Verdict**: Needs changes`, none → `**Verdict**: No issues found`. Never the word "Approved".

4. `mergewise host post <key> <payload.json>`. Report what it printed: posted inline, fell back to a file-level note,
   or failed. Never retry a fallback.

Offer approval once, only when nothing `blocker` or `major` was posted, and run `mergewise host approve <key>` only on
an explicit yes. With several change requests, approve each on its own.

## 7. Learn

Follow `references/learn.md`. Propose lessons from this review (a rule the user dropped as wrong or not worth it,
a convention they stated, a false alarm the gate refuted), show them as one short list with the target file, and
write only the items the user confirms, as bullets under the right heading of `memory/lessons/<connection>/<repo-slug>.md`
(create it with the four headings when missing), each ending with `(<display ref>, <YYYY-MM-DD>)`.
