"""ci/edit_guard_pr.py on real git repos, and how terraform-pr.yml uses it.

Refused edits exist only as text in throwaway repos. Nothing here runs Terraform.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

import edit_guard_pr
from edit_guard_pr import Refused, check_pr

ROOT = Path(__file__).resolve().parents[3]
PID = "cost-r1-001"
BRANCH = f"optimizer/{PID}"
MANIFEST = f".optimizer/manifests/{PID}.json"
MAIN = "terraform/sandbox/main.tf"
CONFIG = "app/config.yaml"

STACK_TF = '''\
locals {
  volumes = {
    data = { name = "data-1" }
    archive = { name = "archive-1" }
  }
}

resource "aws_ebs_volume" "fixture" {
  for_each = local.volumes
  size     = 1
}

resource "aws_instance" "web" {
  instance_type = "t3.large"
}

resource "aws_iam_role_policy" "p" {
  policy = jsonencode({
    Statement = [{ Effect = "Allow", Action = "s3:Get*", Resource = "*" }]
  })
}
'''
DATA = '    data = { name = "data-1" }\n'
SMALLER = ('"t3.large"', '"t3.small"')


def git(repo, *args):
    """Run git in a repo.

    Args:
        repo: The repo.
        *args: Arguments.

    Returns:
        Its output, stripped.
    """
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com",
                           "-c", "commit.gpgsign=false", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def pr(tmp_path):
    """A repo with a base commit, and a function that builds a PR on it and checks it.

    Args:
        tmp_path: Per-test temp directory.

    Returns:
        The function.
    """
    repo, trusted = tmp_path / "pr", tmp_path / "trusted"
    for path, text in {MAIN: STACK_TF, CONFIG: (ROOT / CONFIG).read_text(), ".github/workflows/x.yml": "on: push\n",
                       "terraform/sandbox/files/load.sh": "true\n", "terraform/infra/main.tf": "# infra\n",
                       ".optimizer/manifests/old.json": "{}\n"}.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    git(repo, "init", "-q")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    base = git(repo, "rev-parse", "HEAD")
    (trusted / "app").mkdir(parents=True)
    shutil.copy(repo / CONFIG, trusted / CONFIG)
    guard = trusted / edit_guard_pr.GUARD_PATH
    guard.parent.mkdir(parents=True)
    shutil.copy(ROOT / edit_guard_pr.GUARD_PATH, guard)

    def check(edit=None, *, address="aws_instance.web", action="update", kind="resize_down", key=None, files=None,
              manifest=None, branch=BRANCH, prepare=None, allowed=None):
        """Commit a PR and run the guard on it.

        Args:
            edit: (old, new) text for main.tf.
            address: Declared address.
            action: Declared action.
            kind: Declared change_kind.
            key: Declared for_each key.
            files: Other files to write.
            manifest: Fields to change in the manifest; False leaves it out.
            branch: The PR's branch.
            prepare: Called with the repo before the commit.
            allowed: terraform_edits on the base branch, if not the repo's own.

        Returns:
            The guard's message.
        """
        if edit:
            text = (repo / MAIN).read_text()
            assert text.count(edit[0]) == 1
            (repo / MAIN).write_text(text.replace(*edit))
        if manifest is not False:
            data = {"version": 2, "proposal_id": PID, "change_kind": kind,
                    "changes": [{"stack": "terraform/sandbox", "address": address, "actions": [action],
                                 "for_each_key": key}], **(manifest or {})}
            (repo / MANIFEST).write_text(json.dumps(data))
        for path, text in (files or {}).items():
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / path).write_text(text)
        if prepare:
            prepare(repo)
        if allowed is not None:
            config = yaml.safe_load((trusted / CONFIG).read_text())
            (trusted / CONFIG).write_text(yaml.safe_dump({**config, "terraform_edits": allowed}))
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "pr")
        return check_pr(repo, base, git(repo, "rev-parse", "HEAD"), branch, trusted)

    return check


def test_allowed_edits_pass(pr):
    assert "resize" in pr(SMALLER)


def test_removing_a_for_each_entry_passes(pr):
    assert "delete" in pr((DATA, ""), address='aws_ebs_volume.fixture["data"]', action="delete", kind="delete", key="data")


@pytest.mark.parametrize("new", [
    'file("size.txt")', '"t3.small"\n}\n\ndata "external" "x" {\n  program = ["true"]',
    '"t3.small"\n  provisioner "local-exec" {\n    command = "true"\n  }', '"t3.small"\n}\n\noutput "o" {\n  value = "x"',
], ids=["function", "data source", "provisioner", "output"])
def test_other_code_is_refused(pr, new):
    with pytest.raises(Refused, match="not an allowed edit"):
        pr(('"t3.large"', new))


def test_wider_policy_is_refused(pr):
    with pytest.raises(Refused, match="can't show"):
        pr(("s3:Get*", "s3:*"), address="aws_iam_role_policy.p", kind="narrow_permissions")


def test_second_resource_is_refused(pr):
    with pytest.raises(Refused, match="outside"):
        pr(SMALLER, prepare=lambda repo: (repo / MAIN).write_text((repo / MAIN).read_text().replace("size     = 1", "size     = 2")))


@pytest.mark.parametrize("path", [
    ".github/workflows/x.yml", ".github/workflows/new.yml", "ci/edit_guard_pr.py", "terraform/infra/main.tf",
    "terraform/sandbox/new.tf", "terraform/sandbox/files/load.sh", "terraform/sandbox/x.auto.tfvars",
    "terraform/sandbox/.terraform.lock.hcl", ".optimizer/manifests/old.json", ".optimizer/manifests/other.json", "README.md",
])
def test_other_files_are_refused(pr, path):
    with pytest.raises(Refused, match="may only modify"):
        pr(SMALLER, files={path: "# changed\n"})


def test_other_files_are_refused_even_without_a_stack_change(pr):
    with pytest.raises(Refused, match="may only modify"):
        pr(files={".github/workflows/x.yml": "on: pull_request\n"})


@pytest.mark.parametrize("prepare", [
    lambda repo: (repo / MAIN).unlink(),
    lambda repo: (repo / MAIN).rename(repo / "terraform/sandbox/renamed.tf"),
    lambda repo: ((repo / MAIN).unlink(), (repo / MAIN).symlink_to("../infra/main.tf")),
    lambda repo: (repo / MAIN).chmod(0o755),
], ids=["deleted", "renamed", "symlink", "executable"])
def test_a_tf_file_may_only_change_its_content(pr, prepare):
    with pytest.raises(Refused, match="may only modify"):
        pr(prepare=prepare)


def test_a_pr_cannot_allow_its_own_edit(pr):
    off = {"delete": ["aws_instance"]}
    with pytest.raises(Refused, match="may only modify"):
        pr(SMALLER, files={CONFIG: (ROOT / CONFIG).read_text() + "# changed\n"}, allowed=off)


def test_allowed_edits_come_from_the_base_branch(pr):
    # The PR's checkout has the full list; the trusted one has resizing off.
    with pytest.raises(Refused, match="no allowed edit"):
        pr(SMALLER, allowed={"delete": ["aws_instance"]})


def test_bad_config_on_the_base_branch_refuses(pr):
    with pytest.raises(Refused, match="unknown edit"):
        pr(SMALLER, allowed={"anything": True})


CHANGE = {"stack": "terraform/sandbox", "address": "aws_instance.web", "actions": ["update"], "for_each_key": None}


@pytest.mark.parametrize("manifest,match", [
    (False, "must add its manifest"),
    ({"version": 1}, "version must be 2"),
    ({"proposal_id": "cost-r1-002"}, "doesn't match the branch"),
    ({"change_kind": "other"}, "needs a person"),
    ({"changes": []}, "exactly one"),
    ({"changes": [CHANGE, CHANGE]}, "exactly one"),
    ({"changes": [{**CHANGE, "stack": "terraform/infra"}]}, "stack must be"),
    ({"changes": [{**CHANGE, "actions": ["update", "delete"]}]}, "this edit is: update"),
    ({"changes": [{**CHANGE, "for_each_key": "data"}]}, "for_each_key"),
    ({"changes": [{**CHANGE, "address": "module.m.aws_instance.web"}]}, "address"),
    ({"changes": [{**CHANGE, "address": 5}]}, "address"),
])
def test_manifest_must_match(pr, manifest, match):
    with pytest.raises(Refused, match=match):
        pr(SMALLER, manifest=manifest)


@pytest.mark.parametrize("branch", ["feature/x", "optimizer/other", "optimizer/", "optimizer/../x"])
def test_branch_must_name_the_proposal(pr, branch):
    with pytest.raises(Refused):
        pr(SMALLER, branch=branch)


def test_main_prints_one_safe_line(monkeypatch, capsys):
    def refuse(*args):
        """Refuse with text that looks like a workflow command.

        Args:
            *args: Ignored.

        Raises:
            Refused: Always.
        """
        raise Refused("x\n::error::y")
    monkeypatch.setattr(edit_guard_pr, "check_pr", refuse)
    assert edit_guard_pr.main(["--repo", ".", "--base", "a", "--head", "b", "--head-ref", "c"]) == 1
    assert capsys.readouterr().out.count("\n") == 1


def test_guard_runs_without_the_project_or_its_dependencies(tmp_path):
    """The guard file alone, in an isolated interpreter: standard library only."""
    alone = tmp_path / "edit_guard.py"
    shutil.copy(ROOT / edit_guard_pr.GUARD_PATH, alone)
    code = f"import runpy; assert runpy.run_path({str(alone)!r})['check_allowed']({{}})"
    subprocess.run(["/usr/bin/env", "python3", "-I", "-S", "-c", code], check=True)


# ---- the workflow ----------------------------------------------------------------------

WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/terraform-pr.yml").read_text())


def test_nothing_runs_terraform_or_reads_the_code_before_the_guard():
    jobs = WORKFLOW["jobs"]
    for job in ("validate", "tflint", "checkov", "plan", "required"):
        assert "edit-guard" in jobs[job]["needs"], job
    for name, job in jobs.items():
        runs = "\n".join(s.get("run", "") for s in job["steps"])
        if re.search(r"terraform .*\binit\b", runs):
            assert "edit-guard" in job["needs"] and "always()" not in job.get("if", ""), name


def test_guard_job_always_runs_and_only_uses_trusted_code():
    job = WORKFLOW["jobs"]["edit-guard"]
    assert "if" not in job and "needs" not in job  # a skipped job would skip plan for human PRs
    assert job["permissions"] == {"contents": "read"}
    trusted = next(s for s in job["steps"] if s.get("with", {}).get("path") == ".trusted")
    assert trusted["with"]["ref"] == "${{ github.event.pull_request.base.sha }}"
    run = job["steps"][-1]["run"]
    assert ".trusted/ci/edit_guard_pr.py" in run and ".trusted/ci/requirements-edit-guard.txt" in run
    assert all("IS_AGENT_PR" in s["if"] for s in job["steps"])


def test_ci_never_adds_a_provider():
    for name in ("terraform-pr.yml", "terraform-apply.yml"):
        text = (ROOT / ".github/workflows" / name).read_text()
        inits = re.findall(r"^\s*terraform .*\binit\b.*$", text, re.M)
        assert inits and all("-lockfile=readonly" in line for line in inits)


def test_ci_pins_the_same_pyyaml_as_the_project():
    pinned = re.search(r"pyyaml==([\d.]+) --hash=sha256:(\w+)", (ROOT / "ci/requirements-edit-guard.txt").read_text())
    lock = (ROOT / "app/uv.lock").read_text()
    assert f'name = "pyyaml"\nversion = "{pinned.group(1)}"' in lock and pinned.group(2) in lock
