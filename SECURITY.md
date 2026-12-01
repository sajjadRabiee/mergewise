# Security

mergewise handles tokens for your code hosts and runs an AI reviewer on code other people wrote. Its design assumes
the change request text may try to steer the reviewer.

## Model

- **Two tokens per connection.** The read token goes to the sandboxed reviewer, through its environment only. The
  write token stays in the service and is used only to post a checked result, approve on your request, or undo.
  A read token that the host reports as able to write is refused.
- **The reviewer is contained, not just instructed.** Claude Code's sandbox limits it to its work directory, the code
  host's network address and the prompt pack; credential paths are unreadable; it cannot post.
- **Results are untrusted.** Before posting, the service checks that every payload targets a change request you
  review, at the head the review started at, with no token-like string in it, and that no hand review landed
  meanwhile. Text learned from replies is quoted and made inert before it becomes a lesson.
- **Local API.** `127.0.0.1` only, `Host` header checked, bearer token from a 0600 file, CORS only for configured
  origins, and no endpoint returns a token.

## Reporting a vulnerability

Report security issues through GitHub's **private vulnerability reporting**: on the repository's **Security** tab,
choose **Report a vulnerability**. Please do not open a public issue. Include what you did, what happened, and the
version (`mergewise --version`), and leave out real tokens, private repo names and change-request content. You will
get an answer within a week.
