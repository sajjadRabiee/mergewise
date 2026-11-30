# Style pass

Style findings apply to the changed hunks plus the function that encloses each hunk. Code the change does not touch
is not reviewed for style; a style problem in it is at most one line in the summary. A repo exception recorded in
the repo's lessons file wins over this table. Tests are never a style finding unless the repo's lessons say so.

Every style finding names its rule id, so the learn step can count how often each rule is accepted or rejected.
The "comment to post" column is the voice: one sentence that names the problem and the fix, no preamble.

KISS, SOLID and design patterns are judged at the level of modules and classes, not lines. The question is whether
the shape fits the problem, never whether a pattern name appears. Follow the conventions the repo already uses
over any rule here.

| id | rule | look for | comment to post | severity |
|---|---|---|---|---|
| style:kiss-guard | no guard, branch, cast or helper that the types or an earlier step already make unnecessary | a null fallback on a non-null value, a cast to the type it already has, a check repeated from an earlier step, an early return that cannot trigger | Drop this check; `<type/step>` already guarantees it, so the branch never runs. | minor |
| style:srp | one reason to change per module or class | a service that also formats the response, a handler that also owns a query builder | Move `<responsibility>` out; this now changes for two reasons. | minor |
| style:strategy | dispatch over many kinds is a registry of handlers, not a growing if/else on a type | type-switch chains with per-branch business logic | Make each kind a handler and iterate a registry; adding a kind should not edit this function. | minor |
| style:pattern-overhead | a pattern that adds indirection without a second implementation | an interface with one implementation and no test double, a factory that calls one constructor, a base class with one child | Inline this; one implementation does not earn the extra layer. | nit |
| style:construct-once | dependencies are built once where the code already builds its other dependencies | constructing a collaborator inside a hot method, a static factory beside constructor injection, an optional parameter only a test passes | Build this where `<sibling dependency>` is built; not inside the method. | minor |
| style:reuse-existing-call | reuse an existing call as it is; a bulk call serves one id too | a new method on a shared module for this change, a single-item call next to an existing bulk one | Use `<existing call>` as it is instead of adding `<new call>`. | minor |
| style:no-wrapper | no helper class around logic one caller uses | a new `*Helper`/`*Resolver`/`*Manager` with one production caller, a function that only forwards | Drop `<wrapper>`; make it a private function of `<caller>`. | minor |
| style:no-defensive-catch | no catch around a call that already handles its own failure, and none that turns a real error into "feature off" | catch-all blocks that log and return an empty value around a callee that already does | Remove this catch; `<callee>` already handles its failure. | minor |
| style:nullable-over-flag | an absent value is said by the value, not a boolean flag next to it | `include_x` / `has_x` flags beside an optional `x` | Drop the flag; pass no value and act on its absence. | minor |
| style:typed-boundaries | typed data across module and service boundaries | untyped maps or dicts returned across a boundary and read by key elsewhere | Return a typed value here; callers should not read keys out of a map. | minor |
| style:dead-code | dead code and unused imports removed in the same change | an unused import, a function with no callers after the change, an orphaned config key | Remove this too; nothing references it after this change. | nit |
| style:description | the description says what changes and why | a description that describes an earlier version, a docstring that contradicts the diff | Update the description: it still says `<old>`. | nit |
