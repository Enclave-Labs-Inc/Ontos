#!/usr/bin/env python3
"""Board setup and config validation for factory.

  factory-setup.py init --repo OWNER/NAME --verify "CMD" [--verify "CMD" ...] [--setup "CMD"]
                        [--project N | --title "Board title"] [--owner LOGIN]
                        [--base BRANCH] [--max-parallel 3] [--reset-status]
  factory-setup.py validate [--config PATH]

init links or creates a GitHub Project, sets its Status options to the seven factory
columns, creates the bug/feature labels, and writes .claude/factory/config.json.
It never touches an existing Status field with other options unless --reset-status is
given, because replacing options clears every card's status.
"""
import argparse
import json
import pathlib
import subprocess
import sys

COLUMNS = [
    ("Backlog", "GRAY", "Not ready to work"),
    ("Ready", "BLUE", "Factory picks these up"),
    ("Building", "YELLOW", "Builder lane is working it"),
    ("QA", "ORANGE", "Tester lane is checking the PR"),
    ("Review", "PURPLE", "Reviewer lane, then merge gate"),
    ("Blocked", "RED", "Needs a human"),
    ("Done", "GREEN", "Merged"),
]
LABELS = {"bug": "d73a4a", "feature": "a2eeef", "refactor": "c5def5", "factory:merge-ready": "0e8a16"}
MODELS = ("sonnet", "opus", "haiku", "fable")
LANES = ("builder", "qa", "reviewer")
REQUIRED = {
    "repo": str, "base": str, "verify_commands": list, "max_parallel": int,
    "max_bounces": int, "merge_method": str, "project": dict,
}
PROJECT_KEYS = ("owner", "number", "id", "status_field_id", "options")


def gh(*args, parse=True):
    out = subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout
    return json.loads(out) if parse else out


def root():
    common = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                            check=True, capture_output=True, text=True).stdout.strip()
    return pathlib.Path(common).parent


def validate(cfg):
    errors = []
    for key, typ in REQUIRED.items():
        if not isinstance(cfg.get(key), typ):
            errors.append(f"{key} must be {typ.__name__}")
    if isinstance(cfg.get("verify_commands"), list):
        if not cfg["verify_commands"] or not all(isinstance(c, str) and c.strip() for c in cfg["verify_commands"]):
            errors.append("verify_commands needs at least one non-empty command")
    if cfg.get("merge_method") not in ("squash", "merge", "rebase"):
        errors.append("merge_method must be squash, merge or rebase")
    if isinstance(cfg.get("max_parallel"), int) and not 1 <= cfg["max_parallel"] <= 8:
        errors.append("max_parallel must be 1..8")
    adv = cfg.get("adversaries", [])
    if not isinstance(adv, list) or any(m not in MODELS for m in adv) or len(set(adv)) != len(adv):
        errors.append(f"adversaries must be a list of distinct models from {', '.join(MODELS)}")
    models = cfg.get("models", {})
    if not isinstance(models, dict) or any(k not in LANES or v not in MODELS for k, v in models.items()):
        errors.append(f"models maps {'/'.join(LANES)} to one of {', '.join(MODELS)}")
    if "auto_merge" in cfg and not isinstance(cfg["auto_merge"], bool):
        errors.append("auto_merge must be true or false")
    if "test_command" in cfg and not (isinstance(cfg["test_command"], str) and cfg["test_command"].strip()):
        errors.append("test_command must be a non-empty string")
    if "setup_command" in cfg and not (isinstance(cfg["setup_command"], str) and cfg["setup_command"].strip()):
        errors.append("setup_command must be a non-empty string")
    if "test_globs" in cfg and not (isinstance(cfg["test_globs"], list) and cfg["test_globs"]):
        errors.append("test_globs must be a non-empty list")
    if "pstack" in cfg:
        skill = pathlib.Path(str(cfg["pstack"]))
        if not (skill.is_absolute() and (skill / "worker.md").is_file() and (skill / "SKILL.md").is_file()):
            errors.append("pstack must be the absolute path of pstack's skills/poteto-mode folder")
    proj = cfg.get("project") or {}
    for key in PROJECT_KEYS:
        if key not in proj:
            errors.append(f"project.{key} missing")
    missing = [c for c, _, _ in COLUMNS if c not in (proj.get("options") or {})]
    if missing:
        errors.append(f"project.options missing columns: {', '.join(missing)}")
    return errors


def status_field(owner, number):
    fields = gh("project", "field-list", str(number), "--owner", owner, "--format", "json")["fields"]
    return next(f for f in fields if f["name"] == "Status")


def init(a):
    owner = a.owner or a.repo.split("/")[0]
    if a.project:
        number = a.project
        pid = gh("project", "view", str(number), "--owner", owner, "--format", "json")["id"]
    else:
        made = gh("project", "create", "--owner", owner, "--title", a.title, "--format", "json")
        number, pid = made["number"], made["id"]
        print(f"✅ created board #{number}: {a.title}")
    subprocess.run(["gh", "project", "link", str(number), "--owner", owner, "--repo", a.repo],
                   capture_output=True)

    field = status_field(owner, number)
    have = [o["name"] for o in field.get("options", [])]
    want = [c for c, _, _ in COLUMNS]
    if have != want:
        if have and not a.project_is_new and not a.reset_status:
            sys.exit(f"⛔ Status options are {have}; rerun with --reset-status to replace them "
                     "(this clears every card's status)")
        opts = [{"name": n, "color": c, "description": d} for n, c, d in COLUMNS]
        body = {
            "query": "mutation($f:ID!,$o:[ProjectV2SingleSelectFieldOptionInput!]){"
                     "updateProjectV2Field(input:{fieldId:$f,singleSelectOptions:$o}){projectV2Field{"
                     "... on ProjectV2SingleSelectField{id}}}}",
            "variables": {"f": field["id"], "o": opts},
        }
        subprocess.run(["gh", "api", "graphql", "--input", "-"], input=json.dumps(body),
                       check=True, capture_output=True, text=True)
        field = status_field(owner, number)
        print("✅ Status columns: " + " · ".join(want))

    existing = {l["name"] for l in gh("label", "list", "--repo", a.repo, "--json", "name", "--limit", "200")}
    for name, color in LABELS.items():
        if name not in existing:
            gh("label", "create", name, "--repo", a.repo, "--color", color, parse=False)
            print(f"✅ label {name}")

    cfg = {
        "repo": a.repo,
        "base": a.base,
        "project": {
            "owner": owner, "number": number, "id": pid, "status_field_id": field["id"],
            "options": {o["name"]: o["id"] for o in field["options"]},
        },
        "verify_commands": a.verify,
        "max_parallel": a.max_parallel,
        "max_bounces": 2,
        "merge_method": "squash",
        "adversaries": ["sonnet", "opus"],
    }
    if a.setup:
        cfg["setup_command"] = a.setup
    if a.pstack:
        cfg["pstack"] = a.pstack
    errors = validate(cfg)
    if errors:
        sys.exit("⛔ " + "; ".join(errors))
    path = root() / ".claude/factory/config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, indent=2) + "\n")
    print(f"✅ wrote {path}")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("init")
    i.add_argument("--repo", required=True)
    i.add_argument("--owner")
    g = i.add_mutually_exclusive_group(required=True)
    g.add_argument("--project", type=int)
    g.add_argument("--title")
    i.add_argument("--base", default="main")
    i.add_argument("--verify", action="append", required=True)
    i.add_argument("--setup", help="command that prepares a fresh worktree, e.g. 'npm ci'")
    i.add_argument("--max-parallel", type=int, default=3)
    i.add_argument("--pstack", help="pstack's skills/poteto-mode folder; the build lane then runs as pstack:poteto-agent")
    i.add_argument("--reset-status", action="store_true")
    v = sub.add_parser("validate")
    v.add_argument("--config")
    a = p.parse_args()

    if a.cmd == "init":
        a.project_is_new = a.project is None
        init(a)
        return
    path = pathlib.Path(a.config) if a.config else root() / ".claude/factory/config.json"
    try:
        cfg = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        sys.exit(f"⛔ {path}: {e}")
    errors = validate(cfg)
    if errors:
        print("\n".join(f"❌ {e}" for e in errors))
        sys.exit(1)
    print(f"✅ {path} is valid")


if __name__ == "__main__":
    main()
