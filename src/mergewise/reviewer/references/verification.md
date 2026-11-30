# Verification gate

Every candidate from every pass goes through the six checks. Do the work for each one; never tick a box from
memory. A candidate that fails any check is dropped and listed in `refuted` with the check that failed.

`H` is the head SHA, `B` the base SHA, `R` the clone (`git -C <R>`).

### Check 1: Evidence chain

You can cite the exact `file:line` at `H` (and at `B`, or in the callee's source, when the claim involves them) that
proves the claim. Write the chain into the row: "X at a.py:12 calls Y; Y at b.py:40 returns None when Z; a.py:13
uses it without a check."

### Check 2: Reachable trigger

A concrete input or state triggers the problem, and it reaches this code: not blocked by an earlier guard, a
validation rule, a type, a database constraint, a request schema, or a caller that never passes that value. Look
for the guard. Absence of evidence after looking is evidence; not looking is not.

### Check 3: Attempted refutation

Argue the opposite. Re-read 30 or more lines around the hunk, the overrides, the subclasses, the config flag, the
framework behaviour, the other caller that makes this fine. A plausible refutation you cannot rule out kills the
candidate.

### Check 4: Not already addressed

The rest of the diff (later hunks, other files, tests), the description and the existing threads, open or resolved,
do not already handle or argue this point.

### Check 5: Line anchor

`line` is the new-file line number computed from the `+` hunk header offsets in the diff, it falls on a `+` or
context line inside a hunk, and the text there at `H` is the code the comment is about. Confirm with
`git -C <R> grep -n -e '' <H> -- <path> | sed -n '<line>p'`. A file whose diff cannot take an inline anchor gets a
file-level note (no `line`).

### Check 6: Facts verified, not recalled

A claim that depends on a library's or framework's behaviour is checked against its source (in the clone's vendored
dependencies, or the dependency's own repository if the host lets you read it). Recall is not evidence.

## Outcomes

- All six pass: a finding.
- Fact verified, intent unknown (a verified behaviour change in a "pure refactor", a missing limit that may be
  deliberate): an intent question that states the verified fact and asks only about intent.
- Anything else: dropped. No "could this be null?" questions. When in doubt, drop: a missing comment costs little,
  a wrong one costs the reviewer's credibility.

## Scales

Severity:

- `blocker`: data loss, a security hole, breaks on deploy, a wrong deploy order across repos.
- `major`: wrong behaviour on realistic inputs, or a cost that grows with data and was measured.
- `minor`: works but is wrong-ish, a maintenance trap, or a structure rule from `style.md`.
- `nit`: naming, taste, a `nit`-severity style rule.

Confidence:

- `high`: you read the code that proves it.
- `medium`: inferred from the diff; not every caller verified.
- `low`: a suspicion worth raising as a question.

## Comment style

- One or two sentences for a style finding, in the voice of `style.md`.
- Problem, trigger and `file:line` for a logic finding. Cite the line that proves a claim outside the hunk.
- No "might", "could", "possibly", "I think". If the sentence needs them, the finding is not verified.
- Questions only about intent, never about facts you could check.
- Name the problem and the fix; do not paste the code back.
