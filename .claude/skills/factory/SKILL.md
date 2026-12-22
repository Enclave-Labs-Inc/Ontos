---
name: factory
description: Autonomous GitHub-Project pipeline with a proof-first quality core. Cards moved to Ready come back as tested, adversarially checked, reviewed, merged PRs through Build → QA → Review lanes and a merge gate. Verbs - onboard, status, run, schedule, stop, learn, verify-setup. Use when the user says "factory", "/factory", "drain the board", "run the factory", "set up the factory", "stop the factory", or "what did the factory keep getting wrong".
---

# factory — add cards, walk away, get merged PRs with proof

| Verb | What it does |
|---|---|
| `/factory onboard` | one-time setup: board, columns, labels, config, guard hooks → `references/onboard.md` |
| `/factory status` | read-only snapshot: `bash .claude/factory/bin/factory-status.sh` |
| `/factory run` | drain the board in waves of lane subagents → `references/run.md` |
| `/factory schedule` | run unattended on this Mac: `bash .claude/factory/bin/factory-schedule.sh install [hour ...]` (also `status`, `kick`, `uninstall`); each slot runs `factory-nightly.sh` |
| `/factory stop` | stop launching, stop running lanes, release claims → `references/stop.md` |
| `/factory learn` | turn repeated bounces and blocks into Backlog cards that fix them structurally → `references/learn.md` |
| `/factory verify-setup` | generate a project verify skill so QA can drive the real app → `references/verify-setup.md` |

No verb given: ask which one.

## Board

Columns: **Backlog · Ready · Building · QA · Review · Blocked · Done**. Labels pick the builder's
playbook: `bug`, `refactor`, `feature` (default).
You curate: only cards you move to **Ready** get worked. Blocked means a lane needs you; do what
its comment asks, then move the card back to Ready.

## Quality core

A claim counts only when a run proves it. Every lane reads `references/principles.md` and
`references/evidence.md`.

| Stage | Proof |
|---|---|
| Build | playbook per label; red-green run (tests fail on base, pass at head); slop check |
| Adversaries | 2+ models try to break the PR; each finding is a command and its output |
| QA | reruns checks, red-green and every adversary finding; keeps only what reproduces; every AC to L4 |
| Review | blast radius; the one fact the change is safe because of, proven at L4 |
| Merge gate | reviewed SHA only, merged onto latest base, `setup_command` then all `verify_commands` pass, posts the `factory/gate` status |

## The cardinal rule

The session running `/factory run` is the **orchestrator, not a worker**. It:

- runs preflight, takes the orchestrator lock, launches exactly the wave `factory-plan.py` prints,
  reports one line per event;
- never builds, tests, reviews, judges or fixes product code itself, even when a lane fails;
- never edits the factory's own scripts, skills or agents mid-run;
- keeps no card state in its head: the board, issue comments, `.factory/state/` and claims are the state.

If something goes wrong mid-run, finish the wave, clean up and report `⛔ factory stopped: <what> ·
<what to do>` (see `references/run.md` → *Problems mid-run*). Never wait on a question mid-run.

## Lanes

| Column | Agent (`subagent_type`) | Ends by |
|---|---|---|
| Ready / Building | `factory-builder`, or `pstack:poteto-agent` when config sets `pstack` | moving the card to QA or Blocked |
| QA (phase 1) | `factory-adversary` × models | writing a findings file |
| QA (phase 2) | `factory-qa` | moving the card to Review, Building or Blocked |
| Review | `factory-reviewer` | moving the card to Done, Building or Blocked |

Lanes hand off in the format in `references/handoff.md`.
