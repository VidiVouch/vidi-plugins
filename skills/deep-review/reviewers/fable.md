# Claude Fable 5.2 review

Direct `vidi-skills:fable-reviewer` agent using the full model ID in the packaged
agent definition (`claude-fable-5-2[1m]`). It is the lane that stays Claude Fable 5.2 when the
launching profile remaps the `fable` alias, as the CCS codex profile does; the
alias-driven `claude-bugs` and `claude-conventions` lanes follow the remap.

## Launch prompt

Read the diff and relevant surrounding code in the supplied review root. Apply
the common scope and output contract in the workflow prompt. Check changed
behavior for incorrect results, broken caller contracts, error handling,
resource ownership, security regressions, and documented project conventions.
Read applicable project rules and REVIEW.md; respect documented exclusions.
Include input-dependent bugs when a concrete reachable input demonstrates them.
Do not report taste preferences or pre-existing defects unrelated to the change.

Ground each finding in a file/line range and a failure scenario. Check nearby
guards and callers before asserting the defect. Return the shared structured
object, including an empty findings array when the completed review is clean.
Use degraded=true when the scope cannot be inspected or the review cannot finish.
Never substitute another model or fall back to the `fable` alias.
