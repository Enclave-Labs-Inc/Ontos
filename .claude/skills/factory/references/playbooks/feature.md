# Playbook: feature

For cards labelled `feature`, and for cards with no label. You own the design.

1. **Trace the area.** Read the code the feature touches and its callers. Note the repo's own
   patterns for this kind of code (error types, config, logging) and follow them.
2. **Name the data shape.** Before any logic, write down the types, signatures and structure the
   feature adds or changes. Prefer a table, enum or typed model over branching. Put it in the PR's
   *What changed*.
3. **Tests from the ACs.** One or more behaviour tests per acceptance criterion, expected values
   taken from the issue's wording, not from your implementation. Run them: they fail.
4. **Build the smallest thing.** Implement until the tests pass. No options, hooks, config or
   generality the card did not ask for. Guards only at boundaries.
5. **Subtract.** Before handing off, reread the diff and delete what no AC needs.
6. **Prove it.** `factory-redgreen.sh <n>` must print `PASS`. If the project has a verify skill,
   also drive the feature through it and record the L5 evidence.
