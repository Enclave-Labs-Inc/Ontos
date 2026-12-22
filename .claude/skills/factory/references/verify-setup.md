# /factory verify-setup

Give QA a scripted way to drive the real app, so user-facing ACs reach L5 instead of stopping at
unit tests. Adapted from pstack's `create-verification-skill`.

Output: `.claude/skills/verify-<app>/SKILL.md` and `.claude/skills/verify-<app>/features/`,
committed to the repo. It is written for an agent reading it cold, mid-task.

## 1. Interview the repo, not the user

Answer from the code; ask the user only what you cannot observe.

- **Surface.** What does a user touch: CLI, HTTP API, MCP server, web UI, library? Pick the primary one.
- **Run.** The repo's own dev command (Makefile, package scripts, README). Ports, env vars, seed data.
- **Drive.** How an agent exercises it: existing harnesses first (Playwright, test clients, curl-able
  endpoints, a CLI), generic recipes second.
- **Observe.** What evidence exists: response bodies, stdout and exit codes, files written, DB rows, logs.
- **Isolate.** Can two instances run side by side (ports, data dirs)? QA lanes run in parallel.

If the checkout does not start as-is, fix that first or report it precisely.

## 2. Write the skill

Frontmatter `name: verify-<app>` and a `description` naming the app, surface and when to use it.
Sections, each with real commands from this repo, no placeholders:

- **Launch** from an empty data dir in a worktree, on a free port, and how to tell it is ready
  (usable, not just "process up"). Include teardown.
- **Doctor**: one read-only check that the instance is the right build and worth driving.
- **Drive**: the exact commands or requests, using stable handles (routes, tool names, flags).
- **Evidence**: what to capture and where (`.factory/state/evidence/<n>/`). Exercise the real
  user path, not test-only endpoints; check side effects, not just the response.
- **Cleanup**: stop only what this run started; keep the evidence.

## 3. Seed the feature map

`features/README.md` plus one file per top user-facing feature (3 to 5 to start), each with:
`Sub-features`, `How to get to it`, `Driving it`, `Gotchas`.

## 4. Prove it before handing over

Run the skill end to end once: launch, doctor, drive one feature, capture evidence, clean up, and
confirm the evidence survived. A verify skill that never ran is a draft. Commit it on a branch and
open a PR; it lands through review like any other change.
