#!/usr/bin/env python3
"""Edit guard for agent PRs: is the change one of the Terraform edits the AI may make?

Runs before anything runs Terraform on the PR's code. It accepts a PR only if:
  - its branch is optimizer/<proposal_id>, and it adds exactly that proposal's manifest;
  - besides that it only modifies .tf files in terraform/sandbox; and
  - the guard the synthesizer uses (app/src/optimizer/delivery/synthesis/edit_guard.py) accepts
    the change, with the allowed edits (`terraform_edits`) from app/config.yaml.

This script, the guard and config.yaml all come from the folder this script is in, which in CI
is a checkout of the base branch. The PR is only read as data, from git objects: nothing of it
is imported, run or parsed as configuration. The workflow decides which PRs are agent PRs.

Needs PyYAML (requirements-edit-guard.txt); the rest is standard library.
Exit code 1 = refused.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import yaml

import scope_guard

TRUSTED_ROOT = Path(__file__).resolve().parents[1]
GUARD_PATH = "app/src/optimizer/delivery/synthesis/edit_guard.py"
CONFIG_PATH = "app/config.yaml"
STACK = "terraform/sandbox"
REGULAR_FILE = "100644"


class Refused(Exception):
    pass


def load_guard(root: Path) -> ModuleType:
    """Load the edit guard by file path, without installing the project.

    Args:
        root: The trusted checkout.

    Returns:
        The module.
    """
    spec = importlib.util.spec_from_file_location("edit_guard", root / GUARD_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["edit_guard"] = module  # dataclasses look their module up here
    spec.loader.exec_module(module)
    return module


def git(repo: Path, *args: str) -> bytes:
    """Run a git command in the PR checkout.

    Args:
        repo: The checkout.
        *args: Arguments.

    Returns:
        Its output.
    """
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True).stdout


def changed_files(repo: Path, base: str, head: str) -> list[tuple[str, str, str, str]]:
    """List every file that differs between two commits.

    Args:
        repo: The checkout.
        base: Base commit.
        head: The commit CI plans.

    Returns:
        (status, old mode, new mode, path) for each; a rename shows as a delete and an add.
    """
    fields = git(repo, "diff", "--raw", "--no-renames", "--no-ext-diff", "-z", base, head).decode("utf-8").split("\0")
    out = []
    for meta, path in zip(fields[::2], fields[1::2]):
        old_mode, new_mode, _, _, status = meta.lstrip(":").split(" ")
        out.append((status, old_mode, new_mode, path))
    return out


def stack_code(repo: Path, commit: str) -> dict[str, str]:
    """Read every file of the stack that Terraform may read as code.

    Args:
        repo: The checkout.
        commit: The commit to read.

    Returns:
        Path -> content.

    Raises:
        Refused: If one of them isn't a regular text file.
    """
    out = {}
    for line in git(repo, "ls-tree", "-r", "-z", commit, "--", f"{STACK}/").decode("utf-8").split("\0"):
        if not line:
            continue
        meta, path = line.split("\t", 1)
        if not path.endswith((".tf", ".tf.json")):
            continue
        mode, _, blob = meta.split(" ")
        if mode != REGULAR_FILE:
            raise Refused(f"`{path}` isn't a regular file")
        out[path] = git(repo, "cat-file", "blob", blob).decode("utf-8")
    return out


def check_pr(repo: Path, base: str, head: str, head_ref: str, trusted: Path = TRUSTED_ROOT) -> str:
    """Check one agent PR.

    Args:
        repo: Checkout that holds both commits.
        base: Base commit.
        head: The commit CI plans (the PR merged into the base branch).
        head_ref: The PR's branch name.
        trusted: Checkout of the base branch: the guard and config.yaml come from here.

    Returns:
        A line that describes the accepted change.

    Raises:
        Refused: If the PR isn't an allowed change.
    """
    guard = load_guard(trusted)
    config = yaml.safe_load((trusted / CONFIG_PATH).read_text(encoding="utf-8"))
    try:
        allowed = guard.check_allowed((config or {}).get("terraform_edits"))
    except ValueError as e:
        raise Refused(f"{CONFIG_PATH} on the base branch: {e}") from e

    prefix = scope_guard.AGENT_BRANCH_PREFIX
    if not head_ref.startswith(prefix):
        raise Refused(f"an agent PR must come from an {prefix}<proposal_id> branch")
    manifest_path = f"{scope_guard.MANIFEST_DIR}{head_ref.removeprefix(prefix)}.json"

    has_manifest = False
    for status, old_mode, new_mode, path in changed_files(repo, base, head):
        if path == manifest_path and status == "A" and new_mode == REGULAR_FILE:
            has_manifest = True
        elif not (path.startswith(f"{STACK}/") and path.endswith(".tf")
                  and status == "M" and old_mode == new_mode == REGULAR_FILE):
            raise Refused(f"an agent PR may only modify .tf files in {STACK}/ and add its own manifest, "
                          f"not change `{path}` ({status})")
    if not has_manifest:
        raise Refused(f"the PR must add its manifest, {manifest_path}")

    try:
        manifest = scope_guard.parse_manifest(git(repo, "show", f"{head}:{manifest_path}").decode("utf-8"), manifest_path)
    except scope_guard.ManifestError as e:
        raise Refused(f"invalid manifest: {e}") from e
    if manifest["proposal_id"] != head_ref.removeprefix(prefix):
        raise Refused("the manifest's proposal_id doesn't match the branch")
    if len(manifest["changes"]) != 1:
        raise Refused("an agent PR changes exactly one resource")
    change = manifest["changes"][0]
    if change["stack"] != STACK:
        raise Refused(f"the manifest's stack must be {STACK}")
    try:
        key = guard.split_address(change["address"])[2]
    except (ValueError, TypeError) as e:
        raise Refused(f"the manifest's address isn't usable: {e}") from e
    if key != change["for_each_key"]:
        raise Refused("the manifest's for_each_key doesn't match its address")

    verdict = guard.check_edit(STACK, stack_code(repo, base), stack_code(repo, head),
                               manifest["change_kind"], change["address"], allowed)
    if not verdict.ok:
        raise Refused(f"not an allowed edit: {verdict.reason}")
    if change["actions"] != [verdict.action]:
        raise Refused(f"the manifest declares {', '.join(change['actions'])}, but this edit is: {verdict.action}")
    return f"{verdict.edit}: `{change['address']}` ({verdict.action})"


def main(argv: list[str] | None = None) -> int:
    """Check an agent PR and print the result.

    Args:
        argv: Command-line arguments (defaults to sys.argv).

    Returns:
        Exit code: 0 if accepted, 1 if refused.
    """
    p = argparse.ArgumentParser(description="Allowed Terraform edits, for agent PRs")
    p.add_argument("--repo", required=True, type=Path, help="checkout that holds both commits")
    p.add_argument("--base", required=True)
    p.add_argument("--head", required=True, help="the commit CI plans")
    p.add_argument("--head-ref", required=True, help="PR branch name")
    args = p.parse_args(argv)
    try:
        result = check_pr(args.repo, args.base, args.head, args.head_ref)
    except (Refused, UnicodeDecodeError) as e:
        # json.dumps: the text can hold a file name from the PR, which must not start a new log
        # line (GitHub reads lines that begin with "::" as commands).
        print(f"Edit guard: refused: {json.dumps(str(e), ensure_ascii=True)}")
        return 1
    print(f"Edit guard: accepted: {result}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
