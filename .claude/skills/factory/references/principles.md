# Principles

Every lane reads this before working. In your handoff, name each principle that changed a
decision and the choice it changed (`Principles:` line). Do not list principles you did not use.

Adapted from [pstack](https://github.com/cursor/plugins/tree/main/pstack) by Lauren Tan (MIT).

## Core

- **Laziness.** The smallest change that meets the acceptance criteria ships. No abstraction,
  layer, option or helper the card did not ask for. One decision lives in one place.
- **Subtract before you add.** Delete dead code, one-caller wrappers and redundant checks that
  are in the way first, then build on the simpler base.
- **Every line traces to evidence.** Each shipped line maps to an AC or to a run that showed it
  is needed. "Might help" is a hypothesis, not a fix: it does not ship. When evidence refutes a
  hypothesis, revert what it motivated.
- **Attack the premise.** Two fixes that share one assumption both failed the same check? Stop.
  Write the assumption down as one sentence and test it directly before a third fix.

## Architecture

- **Name the data shape first.** Before logic, write down the types or structure the change
  works on. A table, enum, state machine or typed model beats scattered conditionals.
- **Guards at the boundary.** Validate input where it enters (CLI, HTTP, config, files, external
  APIs). Inside, trust the types and keep business logic in pure functions.
- **Idempotent operations.** Anything that can run twice after a crash or retry converges to the
  same end state.
- **Migrate callers, then delete.** A new internal API replaces the old one in the same change.
  No compatibility shims, no parallel old and new paths.

## Verification

- **Prove it works.** Check the real artifact: run the feature, read the actual value, inspect
  the diff. "It compiles", a passing type check, or an agent saying so is not proof.
  See `evidence.md` for the levels.
- **Fix root causes.** The root cause is the first place the system did something wrong. Ask
  whether the state that triggered the symptom is legitimate: if not, a guard, retry, clamp or
  swallowed error at the symptom hides the bug. Fix what produced the state, and every other
  place with the same fault.
- **Test behaviour, not implementation.** A test asserts what callers can observe: return values,
  raised error types, state they read back, effects on outside systems. Judge it by two edits:
  break the behaviour (the test must fail) and change only the internals (it must still pass).
  Expected values come from the requirement, never from the code under test.
- **Verifiable units.** Order commits so each one ends green and the history proves itself. For a
  bug, the failing test lands before the fix.

## Meta

- **Encode lessons in structure.** A rule written twice becomes a script, lint, type or test. Text
  is the last resort, for judgment calls only.
- **Block only on what you can show.** Hold a card only for a failing run at this head or a bug a
  user would hit. Style, naming and "risks that need a future change to matter" are not blockers.
  A problem the base already has is one line in the handoff, not a bounce. Exception: a
  reproduced break of a `CLAUDE.md` Non-negotiable always holds the card until a human signs it
  off (handoff.md), even when the base or other code already does the same.
