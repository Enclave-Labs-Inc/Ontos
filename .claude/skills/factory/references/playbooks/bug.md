# Playbook: bug

For cards labelled `bug`. You own the fix. Be scientific: every shipped line traces to a run.

1. **Reproduce first.** Turn the issue's report into the smallest executable check that shows the
   wrong behaviour: a focused regression test through the public interface. Run it and confirm it
   fails *for the reason the issue describes*, not an import error or a typo. If it passes,
   your reproduction is wrong; fix it before touching product code.
2. **Find the root cause.** Form two or three hypotheses, then eliminate them with runs, not
   reading. When state is unclear, add a temporary print or log, run it, read it, remove it.
   Ask whether the state that triggered the bug is legitimate: if not, find what produced it
   rather than guarding the symptom.
3. **Fix the pattern.** Make the smallest change at the root cause. Search for every other place
   with the same fault (`grep` for the same call or shape) and fix those in the same change, or
   name them in the handoff if they are out of the card's scope.
4. **Commit in proving order.** Commit 1: the failing test alone (`🧪 [test] ...`). Commit 2: the
   fix (`🐛 [fix] ...`). History then proves the test caught the bug.
5. **Prove it.** `factory-redgreen.sh <n>` must print `PASS`. Paste its `base_tail` (the failure)
   and the head result in the PR's Verification section.

No retries, sleeps, broad `try/except`, clamps or default values added "to be safe". Those hide
bugs. If one is truly right, the PR says what legitimate state it handles.
