# Evidence

A claim is worth the proof behind it. Every lane labels its key claims with a level and gets
each one as far down the list as is cheap.

| Level | Meaning | Counts as proof? |
|---|---|---|
| L1 | You said so. | No |
| L2 | You pointed at a real `file:line` or library source. | No, only context |
| L3 | You walked the failure step by step and showed it cannot happen. | Only when L4 is impossible; say why |
| L4 | You ran it: a test or script calling the real code that fails loudly if you are wrong. | Yes |
| L5 | You drove the running app the way a user would (project verify skill). | Yes, the best |

**The bar.** Every acceptance criterion reaches L4 before a card leaves QA. Where the project has
a verify skill (`.claude/skills/verify-*`), user-facing ACs reach L5. The reviewer's one safety
fact reaches L4.

## What a proof looks like

```
Claim: truncate_words raises ValueError for n <= 0            (L4)
Command: python3 -m pytest -q tests/test_textkit.py -k nonpositive
Output: 2 passed in 0.03s
```

The exact command and the output it printed. A reader must be able to rerun it.

## Not proof

- A test you did not run at this head.
- A test whose expected value was computed by the code under test.
- A test that also passes on the base branch, when it claims to cover a change (red-green says so).
- A mocked call standing in for the behaviour the AC names.
- "Inconclusive", a timeout, or a run on a different surface than the AC describes.

When a check fails, suspect the way you observed before you suspect the system.
