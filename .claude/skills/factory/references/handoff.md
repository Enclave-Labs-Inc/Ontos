# Handoff format

Lanes talk to each other only through the GitHub issue, the PR, the board and the adversary
findings files. Nothing lives in a session. Every lane except the adversary ends with exactly
one comment on the **issue** in this shape:

```
[factory:<lane>] <VERDICT> · PR #<pr> @ <short-sha>
Did: <one line>
✅ <what is done or proven, one per line, each with its level (L4/L5)>
❌ <what is not done or failed; omit if none>
Evidence: <commands run and their result>
Principles: <principle → the choice it changed; omit if none applied>
Next: <column it moved to, and what that lane should look at>
```

At most 10 lines, plus an optional fenced log excerpt of at most 20 lines.

| Lane | Verdicts | Moves the card to |
|---|---|---|
| build | `READY` · `BLOCKED` | QA · Blocked |
| qa | `PASS` · `FAIL` · `BLOCKED` | Review · Building · Blocked |
| review | `MERGED` · `APPROVED` · `CHANGES` · `REBASE` · `WAITING` · `BLOCKED` | Done · stays in Review with label `factory:merge-ready` · Building · Building · stays in Review · Blocked |

## Bounces

A bounce is a `[factory:qa] FAIL` or `[factory:review] CHANGES` comment. `REBASE` (the merge gate
found a conflict with a newer base, exit 4) and `WAITING` (required CI still running at the gate, exit 9) are not bounces: nothing was wrong with the work. Count them on the issue
before moving a card back to Building. When the count reaches `max_bounces` (config, default 2),
move the card to **Blocked** instead.

A FAIL or CHANGES lists only problems shown by a run at this head (a failing command, a
reproduced bug) or a doc line the PR made wrong. Each one names the command, what it printed and
what "fixed" looks like. Anything else goes under `Notes:` and does not bounce.

## Non-negotiable findings need a human

The repo's `CLAUDE.md` section **Non-negotiables** lists the rules no lane may trade away (here:
provenance, audit-first, permission-aware traversal including never leaking that a forbidden node
exists, bitemporal writes, sovereignty). A reproduced finding that breaks one of them can never be
dropped by a lane, whatever the reason: a documented Tradeoff, an AC that seems to require it,
existing code that already does the same, or an earlier lane's decision.

- The PR did not mean it → normal FAIL or CHANGES.
- The PR means it (its Tradeoffs accept it, or an AC requires it) → BLOCKED with
  `Why: non-negotiable <name>: <finding title>`, the repro command and output, and
  `To unblock:` comment `[factory:signoff] <finding title> · <why it is acceptable>` on the issue,
  or change the issue or PR so it no longer happens; then move the card back to <QA|Review>.

A `[factory:signoff]` comment on the issue covers the finding it names and nothing else.
Lanes never write `[factory:signoff]`; the guard hook blocks it.

## BLOCKED comment

```
[factory:<lane>] BLOCKED · 🙋 needs you
Why: <one line: the decision or access only a human can give>
Tried: <what the lane attempted>
To unblock: <the exact thing to do, then move the card back to Ready>
```

## PR body

The builder writes it, at most 40 lines; later lanes comment and never rewrite it. Drop an empty
section rather than writing "n/a".

```
Closes #<issue>

## Why
<the problem and who hits it, from the issue>

## What changed
<the data shape, then the change; why it is the smallest safe one>

## Scope
<what this deliberately does not do>

## Tradeoffs
<what was considered and not done, and why>

## Blast radius
<what else this touches: callers, data, config; how you checked>

## Verification
<red-green result, AC → test table with levels, commands run>
```

## Adversary findings file

Each adversary writes `.factory/state/adversary/<n>/<patch-id>/<model>.json`:

```json
{"model": "sonnet", "head": "<sha>", "findings": [
  {"title": "truncate_words(' ', 1) returns '…'",
   "command": "python3 -c 'import textkit; print(repr(textkit.truncate_words(\" \", 1)))'",
   "output": "'…'",
   "expected": "'' (AC 3: text with n or fewer words is returned with no ellipsis)",
   "breaks": "AC 3"}]}
```

A finding that breaks one of the repo's `CLAUDE.md` Non-negotiables also carries
`"non_negotiable": "<its name>"` (for example `"permission-aware traversal"`).

`findings: []` is a valid, complete result.

## Commits

`<emoji> [type] scope: subject` · ✨ feat · 🐛 fix · ♻️ refactor · 🧪 test · 📝 docs · 🔧 chore
