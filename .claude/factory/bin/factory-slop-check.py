#!/usr/bin/env python3
"""Flag slop a diff adds: debug leftovers, suppressions, swallowed errors, skipped or
weakened tests, commented-out code, new TODOs.

  factory-slop-check.py [--base REF] [--repo PATH] [--strict]

Reads `git diff <merge-base>..HEAD` in REPO (default: cwd; REF default origin/main) and
prints a JSON list of findings: {file, line, rule, text}. Only lines the diff adds count,
plus assertions it deletes from test files. --strict exits 1 when anything is found.

Each rule is high precision on purpose: a finding is something the author must remove or
justify in the PR, not a style opinion.
"""
import argparse
import json
import re
import subprocess
import sys

TEST_FILE = re.compile(r"(^|/)(tests?/|__tests__/)|(_test|\.test|\.spec)\.\w+$|(^|/)test_[^/]+$")
CODE_EXT = re.compile(r"\.(py|js|jsx|ts|tsx|mjs|cjs|go|rs|rb|java|kt|swift|c|cc|cpp|h|cs|php|sh)$")

RULES = [
    ("debug-leftover", re.compile(r"\bbreakpoint\(\)|\bpdb\.set_trace\(|\bdebugger;|\bbinding\.pry\b|\bdbg!\(")),
    ("console-log", re.compile(r"\bconsole\.(log|debug)\(")),
    ("new-todo", re.compile(r"(#|//|/\*)\s*(TODO|FIXME|XXX|HACK)\b")),
    ("suppression", re.compile(r"#\s*type:\s*ignore|#\s*noqa|@ts-ignore|@ts-nocheck|eslint-disable|#\s*pragma:\s*no cover|#\[allow\(")),
    ("skipped-test", re.compile(r"@pytest\.mark\.(skip|xfail)\b|@unittest\.skip|\b(it|describe|test)\.(skip|only)\(|\bx(it|describe)\(|\bt\.Skip\(")),
    ("bare-except", re.compile(r"^\s*except\s*:")),
]
COMMENTED_CODE = re.compile(
    r"^\s*(#|//)\s*(def |class |return\b|import |from \S+ import|if .*:$|for .*:$|const |let |var |function |\w+\s*=\s*\S|\w+(\.\w+)*\(.*\)\s*;?$)")
SWALLOW_HEAD = re.compile(r"^\s*except(\s+[\w.]+(\s+as\s+\w+)?|\s*\([^)]*\)(\s+as\s+\w+)?)?\s*:\s*$|catch\s*\([^)]*\)\s*\{\s*$")
SWALLOW_BODY = re.compile(r"^\s*(pass|\.\.\.|continue|\}\s*)\s*$")
ASSERT = re.compile(r"\bassert\b|\bexpect\(|\bassert\w*\(|\bself\.assert\w+\(")


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True).stdout


def parse(diff):
    """Yield (file, new_line_no, sign, text) for each + or - line."""
    file, new_no = None, 0
    for raw in diff.splitlines():
        if raw.startswith("+++ "):
            file = raw[6:] if raw.startswith("+++ b/") else None
        elif raw.startswith("@@"):
            m = re.search(r"\+(\d+)", raw)
            new_no = int(m.group(1)) if m else 0
        elif file and raw.startswith("+") and not raw.startswith("+++"):
            yield file, new_no, "+", raw[1:]
            new_no += 1
        elif file and raw.startswith("-") and not raw.startswith("---"):
            yield file, new_no, "-", raw[1:]
        elif file and raw.startswith(" "):
            new_no += 1


def check(diff):
    findings, added_asserts, removed_asserts = [], {}, {}
    prev = {}
    for file, line, sign, text in parse(diff):
        is_test = bool(TEST_FILE.search(file))
        if sign == "-":
            if is_test and ASSERT.search(text):
                removed_asserts[file] = removed_asserts.get(file, 0) + 1
            continue
        if is_test and ASSERT.search(text):
            added_asserts[file] = added_asserts.get(file, 0) + 1
        if not CODE_EXT.search(file):
            continue
        for rule, rx in RULES:
            if rule == "console-log" and is_test:
                continue
            if rx.search(text):
                findings.append({"file": file, "line": line, "rule": rule, "text": text.strip()})
        if COMMENTED_CODE.search(text):
            findings.append({"file": file, "line": line, "rule": "commented-out-code", "text": text.strip()})
        p = prev.get(file)
        if p and p[0] == line - 1 and SWALLOW_HEAD.search(p[1]) and SWALLOW_BODY.search(text):
            findings.append({"file": file, "line": p[0], "rule": "swallowed-error",
                             "text": f"{p[1].strip()} {text.strip()}"})
        prev[file] = (line, text)
    for file, n in removed_asserts.items():
        if n > added_asserts.get(file, 0):
            findings.append({"file": file, "line": 0, "rule": "weakened-test",
                             "text": f"removes {n} assertion line(s), adds {added_asserts.get(file, 0)}"})
    return findings


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", default="origin/main")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--strict", action="store_true")
    a = ap.parse_args()
    mb = git(a.repo, "merge-base", "HEAD", a.base).strip()
    findings = check(git(a.repo, "diff", "-U0", mb, "HEAD"))
    print(json.dumps(findings, indent=1))
    return 1 if a.strict and findings else 0


if __name__ == "__main__":
    sys.exit(main())
