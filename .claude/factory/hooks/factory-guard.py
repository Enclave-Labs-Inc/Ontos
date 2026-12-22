#!/usr/bin/env python3
"""PreToolUse guard for factory. Reads the hook JSON on stdin; exit 2 blocks the call.

Checks:
  worktree   `git worktree add` only under <project>/.claude/worktrees/
  secrets    no reading or piping .env files, private keys or credential files
  delete     no rm / find -delete / git clean aimed outside the project, at ~ or at /
  push       no push or force-push to the base branch (main/master by default)
  merge      no `gh pr merge`, and no merge or factory/gate status through `gh api`: merges go
             through factory-merge-gate.sh
  signoff    no GitHub comment, issue or PR text carrying `[factory:signoff]`: only a human signs
             off a Non-negotiable finding. Lanes post with the human's token, so the comment
             author cannot tell them apart; this check is what keeps the marker human-only.

Commands inside `bash -c` / `sh -c` / `eval` are checked too, and git's global options
(`git -C <dir>`, `-c k=v`) are understood.

Set FACTORY_GUARD_OFF=<check>[,<check>] to switch a check off for one session.
"""
import json
import os
import re
import shlex
import sys
from pathlib import Path

SECRET_NAME = re.compile(
    r"(^|/)(\.env(\.[\w.-]+)?|\.envrc|id_(rsa|ed25519|ecdsa|dsa)|[\w.-]+\.(pem|p12|pfx|key)"
    r"|credentials(\.json)?|\.netrc|\.pgpass|service[-_]account[\w.-]*\.json)$"
)
SECRET_OK = re.compile(r"\.env\.(example|sample|template|dist)$")
PROTECTED = {"main", "master"}
SHELLS = {"bash", "sh", "zsh", "dash"}
INTERPRETERS = re.compile(r"^(python[\d.]*|node|bun|deno|ruby|perl|php)$")
GIT_OPTS_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}


def split_commands(cmd, depth=0):
    """Split a shell line into simple commands on ; && || | and newlines, then tokenize.
    `bash -c "..."` and `eval "..."` are split recursively so their commands are checked too."""
    out = []
    for part in re.split(r"(?:&&|\|\||[;|\n])", cmd):
        try:
            toks = shlex.split(part, posix=True)
        except ValueError:
            toks = part.split()
        while toks and re.match(r"^\w+=", toks[0]):  # leading VAR=value
            toks = toks[1:]
        while toks and toks[0] in ("sudo", "command", "exec", "env", "time", "nohup", "xargs"):
            toks = toks[1:]
        if toks and depth < 3:
            name = os.path.basename(toks[0])
            if name in SHELLS and "-c" in toks[1:-1]:
                out.extend(split_commands(toks[toks.index("-c") + 1], depth + 1))
                continue
            if name == "eval" and len(toks) > 1:
                out.extend(split_commands(" ".join(toks[1:]), depth + 1))
                continue
        if toks:
            out.append(toks)
    return out


def git_cmd(t, cwd):
    """For a git command, return (args after git's global options, effective cwd); else None."""
    if not t or os.path.basename(t[0]) != "git":
        return None
    i = 1
    while i < len(t) and t[i].startswith("-"):
        opt = t[i]
        if opt in GIT_OPTS_WITH_VALUE and i + 1 < len(t):
            if opt == "-C":
                cwd = str(resolve(t[i + 1], cwd))
            i += 2
        else:
            i += 1
    return t[i:], cwd


def is_secret(path):
    p = str(path)
    return bool(SECRET_NAME.search(p)) and not SECRET_OK.search(p)


def resolve(path, cwd):
    return Path(os.path.expanduser(path)) if os.path.isabs(os.path.expanduser(path)) \
        else Path(cwd) / path


def inside(path, root):
    try:
        Path(os.path.normpath(path)).relative_to(os.path.normpath(root))
        return True
    except ValueError:
        return False


def check_worktree(cmds, cwd, root):
    for t in cmds:
        g = git_cmd(t, cwd)
        if not g:
            continue
        t, wcwd = ["git", *g[0]], g[1]
        if t[:3] == ["git", "worktree", "add"]:
            args = [a for a in t[t.index("add") + 1:] if not a.startswith("-")]
            # -b/-B take a value; drop it so the first remaining arg is the path
            for flag in ("-b", "-B"):
                if flag in t:
                    v = t[t.index(flag) + 1] if t.index(flag) + 1 < len(t) else None
                    if v in args:
                        args.remove(v)
            if args and not inside(resolve(args[0], wcwd), Path(root) / ".claude" / "worktrees"):
                return f"worktrees go under {root}/.claude/worktrees/ (use factory-worktree.sh ensure <issue>)"


def check_secrets_bash(cmds):
    readers = {"cat", "less", "more", "head", "tail", "grep", "rg", "awk", "sed", "cp", "scp",
               "base64", "xxd", "strings", "source", ".", "curl", "open", "bat", "nl", "jq"}
    for t in cmds:
        if t[0] in readers:
            for a in t[1:]:
                if is_secret(a.lstrip("@<")):
                    return f"reading {a} is blocked: secrets stay out of the transcript"
        if INTERPRETERS.match(os.path.basename(t[0])):
            # inline code (-c / -e) too: python3 -c "open('.env').read()"
            for a in t[1:]:
                for word in re.findall(r"[\w./~@-]+", a):
                    if is_secret(word):
                        return f"reading {word} is blocked: secrets stay out of the transcript"
        if t[0] == "printenv" or (t[0] == "env" and len(t) == 1):
            return "dumping the environment is blocked: it can print secrets"


def check_secrets_file(path):
    if path and is_secret(path):
        return f"{path} looks like a secret file; it stays out of the transcript"


def check_delete(cmds, cwd, root):
    home = os.path.expanduser("~")
    for t in cmds:
        targets = []
        if t[0] == "rm":
            targets = [a for a in t[1:] if not a.startswith("-")]
        elif t[0] == "find" and "-delete" in t:
            targets = [a for a in t[1:] if not a.startswith("-")][:1] or ["."]
        g = git_cmd(t, cwd)
        is_clean = bool(g) and g[0][:1] == ["clean"]
        if is_clean:
            targets = [g[1]]
        for a in targets:
            if a.startswith("$"):
                return f"refusing to delete {a}: spell the path out so it can be checked"
            p = os.path.normpath(resolve(a, cwd))
            if p in ("/", home) or (p == os.path.normpath(root) and not is_clean):
                return f"refusing to delete {p}"
            if not inside(p, root):
                return f"refusing to delete {p}: outside the project {root}"


def current_branch(cwd):
    head = None
    for d in [Path(cwd), *Path(cwd).parents]:
        g = d / ".git"
        if g.is_dir():
            head = g / "HEAD"
        elif g.is_file():
            m = re.match(r"gitdir: (.+)", g.read_text().strip())
            head = Path(m.group(1)) / "HEAD" if m else None
        if head:
            break
    try:
        ref = head.read_text().strip()
        return ref.rsplit("/", 1)[-1] if ref.startswith("ref:") else None
    except (OSError, AttributeError):
        return None


def check_push(cmds, cwd, base):
    protected = PROTECTED | {base}
    for t in cmds:
        g = git_cmd(t, cwd)
        if not g or g[0][:1] != ["push"]:
            continue
        args, pcwd = [a for a in g[0][1:] if not a.startswith("-")], g[1]
        refspecs = args[1:]
        if not refspecs:
            branch = current_branch(pcwd)
            if branch in protected:
                return f"pushing {branch} directly is blocked: open a PR and let the merge gate land it"
        for r in refspecs:
            dst = r.split(":")[-1].lstrip("+").replace("refs/heads/", "")
            if dst in ("HEAD", "@"):
                dst = current_branch(pcwd)
            if dst in protected:
                return f"pushing to {dst} is blocked: open a PR and let the merge gate land it"


def check_merge(cmds):
    hint = "merge with .claude/factory/bin/factory-merge-gate.sh <pr> --expect-head <sha>"
    for t in cmds:
        if t[:3] == ["gh", "pr", "merge"]:
            return hint
        if t[:2] == ["gh", "api"]:
            text = " ".join(t[2:])
            if re.search(r"/pulls/\d+/merge\b|/merges\b|mergePullRequest|enablePullRequestAutoMerge", text):
                return hint
            if re.search(r"/statuses/|/check-runs", text) and "factory/gate" in text:
                return "only factory-merge-gate.sh posts the factory/gate status"


SIGNOFF = "[factory:signoff]"
BODY_FILE_FLAGS = {"--body-file", "-F", "--input"}


def check_signoff(raw, cmds, cwd):
    refusal = f"only a human writes {SIGNOFF}; put the finding in a BLOCKED comment instead"
    gh = [t for t in cmds if t and os.path.basename(t[0]) == "gh"]
    if not gh:
        return None
    # The raw text covers inline bodies, heredocs and pipes into `--body-file -`.
    if SIGNOFF in raw:
        return refusal
    for t in gh:
        for i, a in enumerate(t):
            flag, _, inline = a.partition("=")
            if flag not in BODY_FILE_FLAGS or not (inline or i + 1 < len(t)):
                continue
            ref = inline or t[i + 1]
            # -F key=@file (gh api) points at a file too
            path = ref.split("=@", 1)[1] if "=@" in ref else ref.lstrip("@")
            try:
                if SIGNOFF in resolve(path, cwd).read_text(errors="replace"):
                    return refusal
            except OSError:
                pass
    return None


def evaluate(event, root, base="main", off=()):
    tool = event.get("tool_name", "")
    ti = event.get("tool_input") or {}
    cwd = event.get("cwd") or root
    if tool == "Bash":
        cmds = split_commands(ti.get("command", ""))
        checks = [
            ("worktree", lambda: check_worktree(cmds, cwd, root)),
            ("secrets", lambda: check_secrets_bash(cmds)),
            ("delete", lambda: check_delete(cmds, cwd, root)),
            ("push", lambda: check_push(cmds, cwd, base)),
            ("merge", lambda: check_merge(cmds)),
            ("signoff", lambda: check_signoff(ti.get("command", ""), cmds, cwd)),
        ]
    elif tool in ("Read", "Edit", "Write", "NotebookEdit"):
        checks = [("secrets", lambda: check_secrets_file(ti.get("file_path") or ti.get("notebook_path")))]
    else:
        return None
    for name, fn in checks:
        if name in off:
            continue
        msg = fn()
        if msg:
            return f"[factory-guard:{name}] {msg}"
    return None


def main():
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    root = os.environ.get("CLAUDE_PROJECT_DIR") or event.get("cwd") or os.getcwd()
    base = "main"
    cfg = Path(root) / ".claude/factory/config.json"
    if cfg.is_file():
        try:
            base = json.loads(cfg.read_text()).get("base", "main")
        except json.JSONDecodeError:
            pass
    off = {x.strip() for x in os.environ.get("FACTORY_GUARD_OFF", "").split(",") if x.strip()}
    msg = evaluate(event, root, base, off)
    if msg:
        print(msg, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
