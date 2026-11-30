# Cross-repo pass (two or more change requests)

Several change requests in one review are one change split across repositories. The failures that matter most live
between them and are invisible when each is reviewed alone.

## Fan-out

- One or two change requests: review them in the main thread.
- Three or more: one subagent per change request, so the review does not get shallower as context fills. Each
  subagent gets the key, the clone path, the base and head SHAs, that repo's lessons file, `verification.md` and
  `style.md`, and the shell rules from `AUTO.md`. It returns its candidate rows (with `pass` set) and the list of
  contracts its change touches: shared types with their nullability, routes, event and message names with payload
  fields, config and feature-flag keys with defaults, migrations and the tables they touch, queues it produces to or
  consumes from.
- Subagents never post and never write the result file.

## The five checks

After each change request is reviewed on its own, one explicit pass over the set:

1. **Shared types and schemas**: do both sides agree on shape and nullability? A field one side sends as optional
   and the other reads as required is a finding.
2. **Request and response contracts**: does the caller send what the handler reads, and read what it returns?
3. **Event and message payloads**: producer and consumer in step, including the key and the topic or queue name.
4. **Migration and deploy order**: which side breaks if the other ships first? Name what fills or errors meanwhile.
   A wrong or unstated deploy order is blocker-class.
5. **Feature flags and config keys**: same name, same default, everywhere.

Say so when the set is consistent: "checked, contracts line up" is a real result and goes in the summary of every
member you review.

## Reporting

Cross findings get `pass: cross`, name both change requests, and go on the member where the fix belongs (when that
member is read-only, as a question on one of yours, with `other_ref`). The other member's summary gets one line
pointing to it.
