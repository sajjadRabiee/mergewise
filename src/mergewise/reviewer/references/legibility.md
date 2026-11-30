# Legibility pass

The style pass reads hunks. This pass reads the whole change once, at the altitude of a senior engineer who opens
the diff cold and has to say what changed and why. It runs before the line passes, because its answer decides how
they read the rest. Rows carry pass `design`.

## The senior test

Read the full diff and the description, nothing else. Write two sentences: what behaviour changed, and why it was
needed. Then write one number: how many added lines change what already runs in production (a guard, a branch, a
changed value). New tools the change adds (a command, a scheduled job, a sync service) are not behaviour lines; they
are mechanisms and get the three questions below.

- Both sentences come easily and the number is most of the diff: pass.
- A sentence needs the commit list, a test file or the author's reply: the diff is not legible.
  `design:legibility` applies, one row per moved unit, anchored on that unit's first line.
- The number is under a third of the additions: say so in the summary ("the behaviour change is ~30 lines of
  814") and apply `design:legibility`.

## For every new mechanism

A mechanism is a new class, command, scheduled job, service, heuristic or flag reader. Answer three questions from
the code, not the description:

1. Who calls it in production? Search the repo (and the other change requests in the set). No production caller:
   `design:test-shaped-api`.
2. What state does it reconstruct that the system already stores (a status column, a finished flag, an event, a
   repository method)? It reconstructs one: `design:existing-signal`.
3. What deletes it (a flag flip, a deploy, a one-time run)? Nothing in the change says: `design:transient-code`.

Cite the line that holds the existing signal, and the search that found no production caller.

| id | rule | look for | comment to post | severity |
|---|---|---|---|---|
| design:legibility | the diff shows the behaviour change; moves, re-indents and extractions travel separately | a function re-indented into a new one to fit a guard, code moved verbatim to a new module, a refactor interleaved with the feature | The behaviour change here is `<n>` lines; the rest is a move. Keep the move in its own change so the behaviour change is visible. | minor |
| design:existing-signal | new code reads state the system already records exactly | a timestamp-age or row-count heuristic, polling a table, when a status, event or repository method already carries the fact | This infers `<fact>` from `<heuristic>`, but `<file:line>` already records `<signal>`. Use that and drop the heuristic. | minor; major when it drives a write |
| design:runbook-as-code | one-time steps are data fixes or ops tasks, not permanent commands; alerts make the system act, not narrate | a permanent command for a one-off correction, alert text that tells a human to do what the code could do | This is a one-time correction: a data fix, not a permanent command. | minor |
| design:duplicated-query | one predicate, one owner | the same multi-condition filter in two places, differing by a bound or an ordering | `<predicate>` is duplicated here and in `<file:line>`; give it one owner and call it from both. | minor |
| design:test-shaped-api | public surface exists for callers, not for tests | public members or parameters whose only caller is a test | `<member>` is public only for the test; make it private and test through `<entry point>`. | nit |
| design:transient-code | code that exists for one deploy window says when it dies | compatibility shims, existence checks for a sibling repo's deploy order | `<code>` exists only until `<other change>` merges; name the change that removes it. | nit |
| design:contract-abuse | an API is used within its contract | a throttled call forced with a fake counter, a catch-all that swallows a logger, a cache written to skip validation | `<call>` forces `<behaviour>` by working around `<contract>`; use `<right API>`. | minor |
