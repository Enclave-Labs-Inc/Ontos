# /factory run

`BIN=.claude/factory/bin`. You are the orchestrator: follow the cardinal rule in `SKILL.md`.
Scripts decide what runs; you launch it and report.

## 1. Start (once)

```bash
bash $BIN/factory-preflight.sh
bash $BIN/factory-claim.sh lock
```

- Any ❌ from preflight → show the lines and stop. Do not fix the user's environment unasked.
- `lock` exits 1 when another run is live → report it and stop.
- `lock` prints the claims a dead earlier run left behind (already released). For each, comment
  `[factory:orchestrator] RESUMED · the <lane> lane was interrupted by a stopped run; picking it up again`
  on the issue.

## 2. Plan a wave

```bash
python3 $BIN/factory-plan.py
```

It prints `{idle, summary, cards: [{issue, lane, move_to_building, agents: [...]}]}`. It already
applies the priorities (Review, then QA, then Building, then Ready), the `max_parallel` slots, the
claims, and the QA phases (adversaries for this patch-id first, then the QA judge).

- `idle: true` → go to step 5.
- `cards: []` with `idle: false` → claims are still held by agents of this run; that should not
  happen between waves. Report it and go to step 5.

## 3. Launch exactly the plan

For each card, in order:

```bash
bash $BIN/factory-claim.sh take <issue> <lane> || continue
bash $BIN/factory-board.sh move <issue> Building        # only when move_to_building is true
```

Then launch **every agent of every claimed card in one message**: one Agent call per entry, with
its `subagent_type`, `description`, `prompt` copied verbatim, and `model` when the entry has one.
Do not add, drop, reword or reorder agents. Do not use `run_in_background`; the wave ends when
all of them return.

Print the plan's `summary` line.

## 4. After the wave

1. Release every card you claimed: `bash $BIN/factory-claim.sh release <issue>`.
2. Print each agent's one-line result: ✅ MERGED/PASS/READY · 🔁 FAIL/CHANGES/REBASE · ⏳ WAITING ·
   🙋 BLOCKED · 🗡️ adversary.
3. A lane that died (no one-line result, or an adversary reporting a refused write) is retried by
   the next plan automatically. If the same card's agents die in two waves of this run, move the
   card to Blocked with a `[factory:orchestrator] BLOCKED` comment quoting the error.

Go back to step 2. Evidence is on the issue, the PR and the findings files; do not read lane work.

## 5. Finish

```bash
bash $BIN/factory-claim.sh unlock
bash $BIN/factory-status.sh
```

Report `🏁 factory idle · merged #7 #9 · merge-ready #14 (PR #20, waiting for you) · blocked #12 (needs you: <why>) · <n> left in Backlog`.
The plan's `merge_ready` list names the cards waiting for a human merge.
If anything bounced or blocked, suggest `/factory learn`.

## Problems mid-run

Never ask a question and wait: a headless run has nobody to answer, and an interactive user may be
away. On a problem you cannot route through the steps above (a script error, a permission refusal,
the board unreadable), stop launching, let the current wave finish, release claims, unlock, and
end with one line: `⛔ factory stopped: <what happened> · <what the user should do>`.

## Never

- Plan a wave yourself, launch an agent the plan did not list, or skip one it did.
- Do a lane's work, rerun an adversary finding, or judge a PR.
- Merge outside `factory-merge-gate.sh` (the guard hook blocks `gh pr merge`).
- Edit files under `.claude/factory/`, `.claude/agents/` or `.claude/skills/factory/` during a run.
