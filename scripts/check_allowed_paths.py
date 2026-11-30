#!/usr/bin/env python3
"""Validate both sides of a committed change against the branch's trusted policy."""

import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

import yaml

EXTERNAL = re.compile(r"ext/[a-zA-Z0-9-]+/wp-[0-9]+-[a-z0-9-]+")


class Change(NamedTuple):
    path: str
    old_mode: str
    new_mode: str


def git(*args):
    return subprocess.check_output(["git", *args])


def load_ownership(path="ownership.yaml", trusted_ref=None):
    """Read YAML from a file, or exclusively from the named Git object."""
    data = git("show", f"{trusted_ref}:ownership.yaml") if trusted_ref else Path(path).read_bytes()
    return yaml.safe_load(data)


def matches(path, rule):
    return path.startswith(rule) if rule.endswith("/") else path == rule


def resolve_policy(path, ownership):
    """Return the longest matching directory prefix or exact file policy."""
    candidates = [(len(rule), policy) for policy, rules in ownership["path_policies"].items()
                  for rule in rules if matches(path, rule)]
    return max(candidates, default=(0, ownership["default_policy"]))[1]


def validate_changes(changes, ownership, branch, actor=None, issue_allowed_paths=None):
    """Return violations for an iterable of Change(path, old_mode, new_mode)."""
    errors = []
    lane = ownership["worktrees"].get(branch)
    external = EXTERNAL.fullmatch(branch)
    if lane is None and not external and branch not in ("main", "staging"):
        errors.append(f"unknown or invalid branch {branch!r}")
    for path, old, new in changes:
        if {"120000", "160000"}.intersection((old, new)):
            errors.append(f"{path!r}: symlink or submodule ({old} -> {new})")
        if any(part in ("", ".", "..") for part in path.split("/")):
            errors.append(f"{path!r}: invalid repository path")
        if lane is not None and (not any(matches(path, r) for r in lane["owned_paths"])
                                 or any(matches(path, r) for r in lane.get("excluded_paths", []))):
            errors.append(f"{path!r}: outside {branch} ownership")
        if external:
            if (any(matches(path, r) for r in ownership["always_blocked_for_external"])
                    or resolve_policy(path, ownership) != "external-open"):
                errors.append(f"{path!r}: blocked for external workers")
            if issue_allowed_paths is not None and not any(matches(path, r) for r in issue_allowed_paths):
                errors.append(f"{path!r}: outside issue allowed_paths")
        if (actor or "").lower() == "claude" and any(
            fnmatch.fnmatchcase(path, rule) for rule in ownership["claude_banned_globs"]
        ):
            errors.append(f"{path!r}: banned for Claude")
    return errors


def read_changes(base, head):
    refs = [git("rev-parse", "--verify", "--end-of-options", ref + "^{tree}").decode().strip()
            for ref in (base, head)]
    def fields(fmt):
        raw = git("diff", "--no-renames", "--no-ext-diff", "--no-relative", "--ignore-submodules=none",
                  "-z", fmt, *refs, "--")
        return raw.split(b"\0")[:-1]

    names, raw = fields("--name-status"), fields("--raw")
    if len(names) != len(raw) or len(raw) % 2:
        raise ValueError("inconsistent Git diff records")
    changes = []
    for i in range(0, len(raw), 2):
        old, new, _, _, status = raw[i].split()
        if not old.startswith(b":") or [status, raw[i + 1]] != names[i:i + 2]:
            raise ValueError("inconsistent Git diff modes or names")
        changes.append(Change(os.fsdecode(raw[i + 1]), old[1:].decode(), new.decode()))
    return changes


def issue_paths(file):
    text = Path(file).read_text()
    value = yaml.safe_load(text)
    if isinstance(value, dict):
        value = value["allowed_paths"]
    elif isinstance(value, str):
        value = [s.strip() for s in text.splitlines() if s.strip() and not s.lstrip().startswith("#")]
    if not isinstance(value, list) or not all(isinstance(s, str) and s for s in value):
        raise ValueError("expected a list of allowed paths")
    return value


def verified_issue_paths(issue, owner, worker):
    """Read the scope only from the owner-authored, assigned work-package body."""
    if ("pull_request" in issue or issue.get("state") != "open"
            or issue["user"]["login"].casefold() != owner.casefold()
            or "lane:external" not in {label["name"] for label in issue["labels"]}
            or worker.casefold() not in {a["login"].casefold() for a in issue["assignees"]}):
        raise ValueError("external issue must be open, owner-authored, labeled lane:external and assigned")
    scopes = []
    for block in re.findall(r"^```(?:yaml|yml)[ \t]*\n(.*?)^```[ \t]*$", (issue["body"] or "").replace("\r\n", "\n"),
                            flags=re.MULTILINE | re.DOTALL):
        if re.search(r"^allowed_paths:", block, re.MULTILINE):
            scopes.append(yaml.safe_load(block)["allowed_paths"])
    if len(scopes) != 1 or not isinstance(scopes[0], list) or not scopes[0]:
        raise ValueError("expected one YAML allowed_paths list in the work package")
    if not all(isinstance(p, str) and p for p in scopes[0]):
        raise ValueError("invalid work-package paths")
    return scopes[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--branch")
    parser.add_argument("--actor")
    parser.add_argument("--trusted-ref")
    parser.add_argument("--ownership-file", default="ownership.yaml")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--issue-allowed-paths-file")
    group.add_argument("--issue-allowed-paths")
    group.add_argument("--github-issue-file", help="trusted GitHub API issue response for an external PR")
    parser.add_argument("--issue-owner")
    args = parser.parse_args()
    base = args.base
    if not base:
        have_staging = subprocess.run(["git", "show-ref", "--verify", "--quiet",
                                       "refs/remotes/origin/staging"]).returncode == 0
        base = "origin/staging" if have_staging else "HEAD~1"
    branch = args.branch or git("branch", "--show-current").decode().strip()
    allowed = None
    if args.github_issue_file:
        if not args.issue_owner or not EXTERNAL.fullmatch(branch):
            parser.error("GitHub issue checks require an external work-package branch and --issue-owner")
        issue = json.loads(Path(args.github_issue_file).read_bytes())
        allowed = verified_issue_paths(issue, args.issue_owner, branch.split("/")[1])
    elif args.issue_allowed_paths_file:
        allowed = issue_paths(args.issue_allowed_paths_file)
    elif args.issue_allowed_paths is not None:
        allowed = [p.strip() for p in args.issue_allowed_paths.split(",") if p.strip()]
    policy = load_ownership(args.ownership_file, args.trusted_ref)
    changes = read_changes(base, args.head)
    errors = validate_changes(changes, policy, branch, args.actor, allowed)
    for error in errors:
        print(error, file=sys.stderr)
    if not errors:
        print(f"{branch}: {len(changes)} changed paths passed")
    return int(bool(errors))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, yaml.YAMLError, subprocess.CalledProcessError) as exc:
        sys.exit(f"ownership check failed: {exc}")
