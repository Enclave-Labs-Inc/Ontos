# Playbook: refactor

For cards labelled `refactor`. You own the contract: the structure changes, behaviour does not.
If the work uncovers a real bug or a missing feature, do not fix it here: name it in the
handoff so it becomes its own card.

1. **Pin the behaviour first.** Find the tests that cover the code you will move. Where coverage
   is thin, add characterization tests through the public interface *before* moving anything, and
   commit them first. They must pass on the base branch. A type check or lint is not a pin.
2. **Name the missing structure** and the target shape (module layout, types, call graph).
   The reshape must delete branches, wrappers or invalid states, not add indirection.
3. **Subtract, then move.** Delete dead code and one-caller wrappers first. Then move in small
   steps, each keeping the pin green. Migrate every caller and delete the old API in the same
   change; no shims.
4. **Prove nothing changed.** `factory-redgreen.sh <n> --expect green` must print `PASS`.
   For larger moves, add an equivalence check: a script that runs old and new on the same
   inputs and diffs the outputs.
5. **Prove it was worth it.** State the reader-load change in the PR: lines, layers, branches or
   files removed. If the diff does not make the code easier to follow somewhere, abandon it and
   say so (BLOCKED with the reason).
