# /factory stop

1. Stop launching new lanes.
2. Stop every running lane agent from this session (TaskStop on each `#<n> <lane>` task).
3. For each live claim (`bash .claude/factory/bin/factory-claim.sh list`):
   - post `[factory:orchestrator] STOPPED · lane <lane> was interrupted; next run resumes it`
     on the issue;
   - `bash .claude/factory/bin/factory-claim.sh release <n>`.
4. `bash .claude/factory/bin/factory-claim.sh unlock`.
5. Leave cards in their columns and keep worktrees and branches. Nothing is rolled back.
6. Report what was in flight.

**Resume** is just `/factory run`. If the earlier session died without `stop` (a crash, a usage
limit), `lock` sees its process is gone and releases its claims. Then unclaimed Building cards go back to the builder, which picks
up from the pushed branch; QA and Review cards are rechecked from the start.
