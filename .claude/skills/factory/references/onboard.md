# /factory onboard

Ask only what you cannot find out yourself. Offer a recommended answer for each question.

1. **Tools.** `gh`, `jq`, `git`, `python3` present. `gh auth status` shows the `project` scope;
   if not, ask the user to run `! gh auth refresh -s project,read:project`.
2. **Repo.** `gh repo view --json nameWithOwner,defaultBranchRef`. Base = default branch.
3. **Board.** Ask: create a new board (recommended, title `<repo> factory`) or use an existing
   project number. An existing board whose Status options differ needs `--reset-status`,
   which clears every card's status: say that plainly before using it.
4. **verify_commands.** Read the repo's CLAUDE.md / CONTRIBUTING.md / CI workflows / Makefile /
   pyproject / package.json and propose the commands CI runs (lint, type check, tests), fast
   and offline-safe. If CI installs or builds before them (`npm ci`, `uv sync`, `go mod download`,
   a codegen step), propose that as `setup_command`.
   Prove them where the factory runs them, in a **fresh** worktree, not this checkout (it has
   deps a fresh one lacks):
   ```bash
   git worktree add --detach .claude/worktrees/onboard-check origin/<base>
   cd .claude/worktrees/onboard-check && <setup_command> && <each verify_command>
   git worktree remove --force .claude/worktrees/onboard-check
   ```
   The gate cannot merge anything if they fail there, so a failing command must be fixed or
   dropped before continuing.
5. **Write it.**
   ```bash
   python3 .claude/factory/bin/factory-setup.py init --repo <owner/name> --base <base> \
     --title "<title>" | --project <N> \
     --verify "<cmd>" [--verify "<cmd>" ...] [--setup "<cmd>"] --max-parallel 3
   ```
6. **Branch protection (recommended).** The merge gate posts a `factory/gate` commit status after
   every verify_command passes. Ask: require it on `<base>`, so GitHub refuses any merge that
   skipped the gate. It is the hard stop; the guard hook only catches what it recognises. It
   changes the repo's settings, so do it only on a yes, and say that an existing rule is
   replaced:
   ```bash
   gh api -X PUT repos/<owner/name>/branches/<base>/protection --input - <<'JSON'
   {"required_status_checks":{"strict":false,"contexts":["factory/gate"]},
    "enforce_admins":false,"required_pull_request_reviews":null,"restrictions":null}
   JSON
   ```
   On a repo that already has a rule, add `factory/gate` to its required checks in the repo
   settings instead. A private repo on GitHub Free cannot use branch protection (the call
   returns 403): say so plainly, note that the guard hook is then the only stop, and continue.
7. **Ignore run state.** Make sure `.gitignore` has `.factory/state/` and `.claude/worktrees/`.
8. **Check.** `bash .claude/factory/bin/factory-preflight.sh` and `factory-status.sh`.

Finish with: how to add a card (`gh issue create` with Problem / Acceptance criteria, then
`factory-board.sh add <n> Ready`) and `/factory run`.

## Ticket shape that works

```
## Problem
What is wrong or missing, for whom.

## Acceptance criteria
- [ ] Observable, testable statement 1
- [ ] Observable, testable statement 2

## Context
Files, links, constraints. Anything the builder must not change.
```

Cards without testable acceptance criteria get sent to Blocked by the builder.
