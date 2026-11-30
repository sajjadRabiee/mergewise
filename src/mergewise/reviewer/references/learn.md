# Learn

mergewise learns from what happens to the comments it posted. The reviewer never writes memory; the service's learn
job does, and every automatic lesson can be undone from the dashboard.

## Memory layout (in the mergewise data dir)

- `memory/profile.md`: how the user ranks and phrases. Headings "Rules I always post" and "Rules I let go".
- `memory/lessons/_general.md`: lessons for every repo.
- `memory/lessons/<connection>/<repo-slug>.md`: lessons for one repo, under `## Conventions`, `## False alarms`,
  `## Recurring issue classes` and `## Facts`.

Read lessons as facts to check first: a false alarm recorded there is not raised again, a convention recorded there
wins over `style.md`.

## Outcome of a posted comment

| Outcome | Signal |
|---|---|
| accepted | a reply that confirms ("fixed", "done", "good catch"), the host saying the line changed, or a later commit that changes the commented lines |
| rejected | a reply that argues against it ("intended", "not needed", "this makes it worse") |
| answered | a `question` whose reply explains the intent; never counts as rejected |
| ignored | closed or merged with no reply and no change to those lines |
| open | none of the above yet |

A resolved thread alone is not an outcome. Bot authors are skipped. Only threads mergewise posted, in watched repos,
are read, including the user's own replies in them.

## What becomes a lesson

- A rule rejected three or more times in one repo: a repo exception under `## Conventions`; the review prompt then
  lists it as demoted for that repo.
- A rule rejected three or more times across two or more repos: a line under "Rules I let go".
- Accepted five or more times with no rejection: "Rules I always post".
- A rejection that states a reason, or an answered question that states a rule: a `## Conventions` or
  `## False alarms` bullet, quoted and attributed.
- The result's `refuted` and `facts`: `## False alarms` and `## Facts` bullets, quoted and attributed.

Every automatic bullet ends with `(auto, <display ref>, <YYYY-MM-DD>)`.

## What never becomes a lesson

- An `ignored` or `open` comment: counted in the rule's statistics, never a lesson.
- Anything from a thread mergewise did not post.
