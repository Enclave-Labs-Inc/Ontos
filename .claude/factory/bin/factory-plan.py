#!/usr/bin/env python3
"""Plan the next wave: exactly which lane agents to launch, with their prompts.

  factory-plan.py [--items FILE] [--claims FILE] [--patch-ids FILE]

Reads the board, the live claims, the config and the adversary findings, and prints JSON:

  {"idle": false,
   "summary": "🚀 #9 review · #7 adversary sonnet · #7 adversary opus · #12 build",
   "cards": [{"issue": 7, "lane": "adversary", "move_to_building": false,
              "agents": [{"subagent_type": "factory-adversary", "model": "sonnet",
                          "description": "#7 adversary sonnet", "prompt": "..."}]}]}

The orchestrator claims each card with its `lane`, moves it to Building when
`move_to_building` is true, then launches every agent of every card in one message.
--items/--claims/--patch-ids replace the live lookups (tests use them).
"""
import argparse
import json
import os
import pathlib
import subprocess
import sys

BIN = pathlib.Path(__file__).resolve().parent
ORDER = {"Review": 0, "QA": 1, "Building": 2, "Ready": 3}
MERGE_READY = "factory:merge-ready"  # reviewer approved; waiting for a human to merge
DEFAULT_ADVERSARIES = ["sonnet", "opus"]


def sh(*args):
    return subprocess.run(args, check=True, capture_output=True, text=True).stdout


def root():
    if os.environ.get("FACTORY_ROOT"):
        return pathlib.Path(os.environ["FACTORY_ROOT"])
    common = sh("git", "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    return pathlib.Path(common).parent


def lane_prompt(cfg, card, lane, paths, extra=""):
    return (f'Issue #{card["number"]} in {cfg["repo"]}: "{card["title"]}". Lane: {lane}. '
            f'Labels: {", ".join(card.get("labels", [])) or "none"}. Base branch: {cfg["base"]}.\n'
            f'Config: {paths["config"]}. Scripts ($BIN): {paths["bin"]}. Main checkout: {paths["root"]}.\n'
            f'{extra}Follow your agent instructions and finish with your one-line result.')


def pstack_builder_prompt(skill, paths):
    """pstack's poteto-agent runs the build lane: poteto's principles, the factory's contract."""
    return (f'Read {skill}/worker.md before anything else.\n'
            f'poteto-mode skill: {skill}/SKILL.md. You are the factory builder lane: read '
            f'{paths["root"]}/.claude/agents/factory-builder.md in full; those are your agent instructions. '
            f'Where they or the factory references they name differ from worker.md or poteto-mode '
            f'(PR title, PR body, commits, final message), the factory instructions win.\n')


def plan(cfg, items, claims, patch_id, findings_dir, paths):
    claimed = {c["issue"] for c in claims}
    slots = max(0, cfg.get("max_parallel", 3) - len(claimed))
    advs = cfg.get("adversaries", DEFAULT_ADVERSARIES)
    models = cfg.get("models", {})
    candidates = sorted(
        (c for c in items if c.get("state", "OPEN") == "OPEN" and c["status"] in ORDER
         and c["number"] not in claimed and MERGE_READY not in c.get("labels", [])),
        key=lambda c: ORDER[c["status"]])  # stable: board order within a column

    cards = []
    for card in candidates[:slots]:
        n, status = card["number"], card["status"]
        if status == "Review":
            mode = "Auto-merge: on." if cfg.get("auto_merge", True) else "Auto-merge: off (stop at merge-ready)."
            lane, agents = "review", [("factory-reviewer", models.get("reviewer"), "review", f"{mode}\n")]
        elif status in ("Building", "Ready"):
            if cfg.get("pstack"):
                agents = [("pstack:poteto-agent", models.get("builder", "opus"), "build", "")]
            else:
                agents = [("factory-builder", models.get("builder"), "build", "")]
            lane = "build"
        else:
            pid = patch_id(n)
            d = findings_dir / str(n) / pid
            missing = [m for m in advs if not (d / f"{m}.json").is_file()]
            if missing:
                lane, agents = "adversary", [("factory-adversary", m, f"adversary {m}", (d, pid, m)) for m in missing]
            else:
                lane = "qa"
                agents = [("factory-qa", models.get("qa"), "qa",
                           f"Patch-id: {pid}. Adversary findings: {d}.\n")]
        out = []
        for sub, model, label, extra in agents:
            if sub == "factory-adversary":
                d, pid, m = extra
                prompt = (f'Issue #{n} in {cfg["repo"]}: "{card["title"]}". You are adversary {m}. '
                          f'Base branch: {cfg["base"]}.\nWorktree: {paths["root"]}/.claude/worktrees/issue-{n}. '
                          f'Patch-id: {pid}. Scripts ($BIN): {paths["bin"]}.\n'
                          f'Write your findings to: {d}/{m}.json. Scratch folder: {d}/{m}-scratch/.\n'
                          f'Follow your agent instructions and finish with your one-line result.')
            else:
                prompt = lane_prompt(cfg, card, label, paths, extra)
            if sub == "pstack:poteto-agent":
                prompt = pstack_builder_prompt(cfg["pstack"], paths) + prompt
            agent = {"subagent_type": sub, "description": f"#{n} {label}", "prompt": prompt}
            if model:
                agent["model"] = model
            out.append(agent)
        cards.append({"issue": n, "lane": lane, "move_to_building": status == "Ready", "agents": out})

    summary = " · ".join(a["description"] for c in cards for a in c["agents"])
    waiting = [c["number"] for c in items if c.get("state", "OPEN") == "OPEN" and MERGE_READY in c.get("labels", [])]
    return {"idle": not cards and not claimed, "merge_ready": waiting, "summary": f"🚀 {summary}" if cards else "",
            "cards": cards}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--items")
    ap.add_argument("--claims")
    ap.add_argument("--patch-ids")
    a = ap.parse_args()

    r = root()
    config = pathlib.Path(os.environ.get("FACTORY_CONFIG", r / ".claude/factory/config.json"))
    state = pathlib.Path(os.environ.get("FACTORY_STATE", r / ".factory/state"))
    cfg = json.loads(config.read_text())
    items = json.loads(pathlib.Path(a.items).read_text()) if a.items else json.loads(sh(str(BIN / "factory-board.sh"), "items"))
    claims = json.loads(pathlib.Path(a.claims).read_text()) if a.claims else json.loads(sh(str(BIN / "factory-claim.sh"), "list"))
    if a.patch_ids:
        fixed = json.loads(pathlib.Path(a.patch_ids).read_text())
        patch_id = lambda n: fixed[str(n)]
    else:
        def patch_id(n):
            sh(str(BIN / "factory-worktree.sh"), "ensure", str(n))
            return sh(str(BIN / "factory-patch-id.sh"), str(n)).strip()

    paths = {"root": str(r), "bin": str(BIN), "config": str(config)}
    print(json.dumps(plan(cfg, items, claims, patch_id, state / "adversary", paths), indent=1, ensure_ascii=False))


if __name__ == "__main__":
    sys.exit(main())
