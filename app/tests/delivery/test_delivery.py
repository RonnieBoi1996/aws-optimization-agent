"""IaC synthesizer (M5): paths, edits, checks, synthesizer loop, publisher, GitHub App auth.

`terraform fmt` runs for real. `terraform validate` runs for real only on a stack with the built-in
`terraform_data` resource; the AWS stack would need a provider download, so there it's faked.
"""

import asyncio
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from optimizer.core.config import load_config
from optimizer.core.llm import LLM, build_request
from optimizer.delivery import render
from optimizer.delivery.github.publisher import ALLOWED_TOOLS, GitHubTools, publish
from optimizer.delivery.synthesis import checks
from optimizer.delivery.synthesis.edits import Edit, EditError, apply_edits, unified_diff
from optimizer.delivery.synthesis.paths import PathRefused, check_file, check_stack
from optimizer.delivery.synthesis.synthesizer import SUBMIT, Synthesizer, build_prefix, build_context, check_change, write_change
from optimizer.observability.logs import RunLog
from fakes import ScriptedClient, block, msg, proposal

TARGETS = {"aws-optimization-agent": ["terraform/sandbox"], "other-infra": ["stacks/*"]}
ACCT = "123456789012"
needs_tf = pytest.mark.skipif(shutil.which("terraform") is None, reason="terraform not installed")

STACK_TF = '''\
locals {
  volumes = {
    data    = { name = "sandbox-data-1" }
    archive = { name = "sandbox-archive-vol" }
  }
}

resource "aws_ebs_volume" "fixture" {
  for_each = local.volumes
  size     = 1
  tags     = { Name = each.value.name }
}

resource "aws_instance" "web" {
  ami           = "ami-1"
  instance_type = "t3.nano"
}
'''


@pytest.fixture
def repo(tmp_path):
    """A fake clone with a terraform/sandbox stack and a terraform/infra folder.

    Args:
        tmp_path: Per-test temp directory.

    Returns:
        The clone's root.
    """
    root = tmp_path / "clone"
    (root / "terraform/sandbox").mkdir(parents=True)
    (root / "terraform/sandbox" / "main.tf").write_text(STACK_TF)
    (root / "terraform" / "infra").mkdir()
    (root / "terraform" / "infra" / "iam.tf").write_text('resource "terraform_data" "role" {}\n')
    return root


@pytest.fixture
def config(tmp_path):
    """The real config with temp output dirs and the Terraform docs server off.

    Args:
        tmp_path: Per-test temp directory.

    Returns:
        The Config.
    """
    c = load_config()
    c.paths.out_dir = str(tmp_path / "out")
    c.paths.runs_dir = str(tmp_path / "runs")
    c.terraform_mcp.enabled = False
    return c


def managed(**over):
    """Build a cost proposal for a volume in the sandbox stack.

    Args:
        **over: Fields to override.

    Returns:
        The proposal dict.
    """
    p = proposal(arn=f"arn:aws:ec2:eu-west-1:{ACCT}:volume/vol-0abc")
    p.update(id="cost-r1-001", agent="cost", run_id="r1", service="sandbox",
             iac_repo="aws-optimization-agent", iac_path="terraform/sandbox", expected_plan_addresses=[])
    p.update(over)
    return p


REMOVE_DATA = [{"path": "terraform/sandbox/main.tf", "old": '    data    = { name = "sandbox-data-1" }\n', "new": ""}]
DELETE_DATA = [{"address": 'aws_ebs_volume.fixture["data"]', "actions": ["delete"]}]


# ---- paths (rule 4 in code) ----------------------------------------------------

@pytest.mark.parametrize("repo_name,stack,ok", [
    ("aws-optimization-agent", "terraform/sandbox", True),
    ("aws-optimization-agent", "terraform/infra", False),   # the agent's own roles
    ("aws-optimization-agent", "sandbox", False),      # the name before the move to terraform/
    ("aws-optimization-agent", "infra", False),
    ("aws-optimization-agent", "terraform", False),    # the parent would include infra
    ("aws-optimization-agent", "terraform/sandbox/../infra", False),
    ("aws-optimization-agent", ".github", False),
    ("other-infra", "stacks/app", True),
    ("other-infra", ".github/workflows", False),
    ("other-infra", ".optimizer/manifests", False),     # code writes manifests, not the model
    ("other-infra", "modules/vpc", False),              # not a configured stack
    ("other-infra", "stacks/../infra", False),
    ("someone-else", "stacks/app", False),
])
def test_check_stack(repo_name, stack, ok):
    if ok:
        assert check_stack(repo_name, stack, TARGETS)
    else:
        with pytest.raises(PathRefused):
            check_stack(repo_name, stack, TARGETS)


def test_own_repo_rule_beats_config():
    with pytest.raises(PathRefused, match="only terraform/sandbox"):
        check_stack("aws-optimization-agent", "terraform/infra", {"aws-optimization-agent": ["*"]})


def test_check_file(repo):
    assert check_file("terraform/sandbox/main.tf", "terraform/sandbox", repo) == "terraform/sandbox/main.tf"
    for bad in ("terraform/infra/iam.tf", "terraform/sandbox/../infra/iam.tf", "/etc/passwd", "terraform/sandbox/notes.md"):
        with pytest.raises(PathRefused):
            check_file(bad, "terraform/sandbox", repo)
    (repo / "terraform/sandbox" / "link.tf").symlink_to(repo / "terraform" / "infra" / "iam.tf")
    with pytest.raises(PathRefused, match="symlink"):
        check_file("terraform/sandbox/link.tf", "terraform/sandbox", repo)


# ---- edits -----------------------------------------------------------------------

def test_edits_apply_create_and_diff(repo):
    changed = apply_edits(repo, "terraform/sandbox", [
        Edit("terraform/sandbox/main.tf", 'instance_type = "t3.nano"', 'instance_type = "t3.micro"'),
        Edit("terraform/sandbox/new.tf", "", 'resource "terraform_data" "extra" {}\n')])
    diff = unified_diff(changed)
    assert '-  instance_type = "t3.nano"' in diff and '+  instance_type = "t3.micro"' in diff and "/dev/null" in diff


@pytest.mark.parametrize("edit,match", [
    (Edit("terraform/sandbox/main.tf", "not in the file", "x"), "found 0"),
    (Edit("terraform/sandbox/main.tf", '"sandbox-', "x"), "found 2"),          # ambiguous
    (Edit("terraform/sandbox/main.tf", "", "x"), "already exists"),
    (Edit("terraform/sandbox/gone.tf", "a", "b"), "doesn't exist"),
])
def test_bad_edits_fail_loudly(repo, edit, match):
    with pytest.raises(EditError, match=match):
        apply_edits(repo, "terraform/sandbox", [edit])


# ---- checks --------------------------------------------------------------------------

def test_addresses_must_exist_in_code():
    one = lambda a: checks.parse_plan_changes([{"address": a, "actions": ["update"]}])
    assert checks.check_addresses(one('aws_ebs_volume.fixture["data"]'), STACK_TF, STACK_TF) == []
    assert checks.check_addresses(one("aws_instance.web"), STACK_TF, STACK_TF) == []
    for addr, expected in (("aws_instance.ghost", "no resource"), ("data.aws_ami.x", "data sources"),
                           ("module.vpc.aws_vpc.this", "no module"), ("not an address", "isn't a Terraform")):
        assert expected in checks.check_addresses(one(addr), STACK_TF, STACK_TF)[0]
    two = checks.parse_plan_changes([{"address": 'aws_ebs_volume.fixture["data"]', "actions": ["update"]},
                                     {"address": 'aws_ebs_volume.fixture["archive"]', "actions": ["update"]}])
    assert "ONLY the proposal's resource" in checks.check_addresses(two, STACK_TF, STACK_TF)[0]
    with pytest.raises(ValueError, match="actions"):
        checks.parse_plan_changes([{"address": "a.b", "actions": ["destroy-everything"]}])


IAM_TF = '''resource "aws_iam_role" "r" {
  name                 = "x"
  path                 = "/workload/"
  permissions_boundary = local.boundary
  assume_role_policy   = data.aws_iam_policy_document.trust.json
}
resource "aws_iam_role_policy" "p" {
  role   = aws_iam_role.r.id
  policy = jsonencode({ Statement = [{ Effect = "Allow", Action = "s3:*", Resource = "*" }] })
}
'''


def test_iam_agent_may_only_update_policy_content():
    narrowed = IAM_TF.replace('Action = "s3:*"', 'Action = ["s3:GetObject"]')
    upd = lambda a, act="update": checks.parse_plan_changes([{"address": a, "actions": [act]}])
    assert checks.check_iam_rules("iam", upd("aws_iam_role_policy.p"), "", IAM_TF, narrowed) == []
    assert checks.check_iam_rules("iam", upd("aws_iam_role.r"), "", IAM_TF, narrowed)              # not a policy
    assert checks.check_iam_rules("iam", upd("aws_iam_role_policy.p", "delete"), "", IAM_TF, narrowed)
    no_boundary = narrowed.replace("  permissions_boundary = local.boundary\n", "")
    assert "must not change" in checks.check_iam_rules("iam", upd("aws_iam_role_policy.p"), "", IAM_TF, no_boundary)[0]
    moved = narrowed.replace('"/workload/"', '"/optimizer/"')
    assert checks.check_iam_rules("iam", upd("aws_iam_role_policy.p"), "", IAM_TF, moved)
    # The cost agent may not touch IAM at all:
    assert checks.check_iam_rules("cost", upd("aws_iam_role_policy.p"), '+  policy = "aws_iam_x"\n', IAM_TF, narrowed)


def test_no_iam_changes():
    assert checks.check_no_iam('+resource "aws_iam_role" "x" {}\n')
    assert checks.check_no_iam('--- a/x.tf\n+++ b/x.tf\n-  size = 1\n+  size = 2\n') == []


VOL_TF = '''resource "aws_ebs_volume" "a" {
  size = 1
  tags = { Name = "x" }
}
resource "aws_ebs_volume" "b" {
  size           = 1
  final_snapshot = true
}
'''


def test_snapshot_rule_needs_final_snapshot_already_in_code():
    delete = lambda n: checks.parse_plan_changes([{"address": f"aws_ebs_volume.{n}", "actions": ["delete"]}])
    assert checks.check_snapshot_rule(delete("a"), True, VOL_TF)           # not set yet -> step 1 only
    assert checks.check_snapshot_rule(delete("b"), True, VOL_TF) == []     # already set -> may delete
    assert checks.check_snapshot_rule(delete("a"), False, VOL_TF) == []    # no snapshot needed
    update = checks.parse_plan_changes([{"address": "aws_ebs_volume.a", "actions": ["update"]}])
    assert checks.check_snapshot_rule(update, True, VOL_TF) == []          # setting it is fine
    assert "tags" in checks.block_text(VOL_TF, "aws_ebs_volume", "a")      # nested braces handled


FOR_EACH_TF = '''resource "aws_ebs_volume" "fixture" {
  for_each = local.volumes
  size     = 1
  # Snapshot before deletion, only for the "data" volume.
  final_snapshot = each.key == "data"
}
'''


@pytest.mark.parametrize("key,ok", [("data", True), ("archive", False)])
def test_snapshot_rule_understands_per_key_form(key, ok):
    """The form PR #8 actually merged; the first version of the check missed it."""
    c = checks.parse_plan_changes([{"address": f'aws_ebs_volume.fixture["{key}"]', "actions": ["delete"]}])
    assert (checks.check_snapshot_rule(c, True, FOR_EACH_TF) == []) is ok


def test_snapshot_rule_rejects_other_expressions():
    tf = FOR_EACH_TF.replace('each.key == "data"', "each.value.final_snapshot")
    c = checks.parse_plan_changes([{"address": 'aws_ebs_volume.fixture["data"]', "actions": ["delete"]}])
    assert checks.check_snapshot_rule(c, True, tf)  # can't be evaluated by code -> not trusted


@pytest.fixture
def no_validate(monkeypatch):
    """Run only `terraform fmt`, and count the calls.

    Args:
        monkeypatch: Pytest's monkeypatch.

    Returns:
        A list that gets one item per call.
    """
    calls = []

    def fmt_only(stack_dir, plugin_cache, timeout=300):
        """Stand in for terraform_fmt_validate.

        Args:
            stack_dir: Terraform stack directory.
            plugin_cache: Ignored.
            timeout: Ignored.

        Returns:
            A tuple of (ok, log).
        """
        calls.append(stack_dir)
        subprocess.run(["terraform", f"-chdir={stack_dir}", "fmt"], check=True, capture_output=True)
        return True, "validate: ok"

    monkeypatch.setattr(checks, "terraform_fmt_validate", fmt_only)
    return calls


@needs_tf
def test_terraform_fmt_and_validate_run_for_real(tmp_path):
    (tmp_path / "main.tf").write_text('resource "terraform_data" "web" {\n  input    =    "x"\n}\n')
    ok, _ = checks.terraform_fmt_validate(tmp_path, tmp_path / "plugins")
    assert ok and 'input = "x"' in (tmp_path / "main.tf").read_text()
    (tmp_path / "main.tf").write_text('resource "terraform_data" "web" {\n  input = local.nope\n}\n')
    ok, log = checks.terraform_fmt_validate(tmp_path, tmp_path / "plugins")
    assert not ok and "validate" in log


def change(repo, new, *, old='instance_type = "t3.nano"', address="aws_instance.web", action="update",
           kind="resize_down", allowed=None, snapshot=False):
    """Run check_change with one edit to the fake repo's main.tf.

    Args:
        repo: The fake clone.
        new: Replacement text.
        old: Text to replace.
        address: Declared address.
        action: Declared action.
        kind: change_kind.
        allowed: Allowed edits (defaults to the ones in config.yaml).
        snapshot: The proposal's requires_snapshot.

    Returns:
        The checked change.
    """
    return check_change(repo, "terraform/sandbox", [{"path": "terraform/sandbox/main.tf", "old": old, "new": new}],
                        [{"address": address, "actions": [action]}], snapshot, repo.parent / "plugins",
                        change_kind=kind, allowed=allowed or load_config().terraform_edits)


@needs_tf
def test_check_change_formats_an_allowed_edit(repo, no_validate):
    ok = change(repo, 'instance_type    =    "t3.micro"')
    assert 'instance_type = "t3.micro"' in ok.files["terraform/sandbox/main.tf"]  # fmt cleaned the spacing
    assert (repo / "terraform/sandbox" / "main.tf").read_text() == STACK_TF  # the clone itself is untouched
    assert len(no_validate) == 1


NOT_ALLOWED = {
    "function": 'instance_type = file("size.txt")',
    "data source": 'instance_type = "t3.micro"\n}\n\ndata "external" "x" {\n  program = ["true"]',
    "provisioner": 'instance_type = "t3.micro"\n  provisioner "local-exec" {\n    command = "true"\n  }',
    "output": 'instance_type = "t3.micro"\n}\n\noutput "o" {\n  value = "x"',
}


@pytest.mark.parametrize("new", NOT_ALLOWED.values(), ids=NOT_ALLOWED)
def test_terraform_never_runs_on_a_refused_edit(repo, no_validate, new):
    with pytest.raises(ValueError, match="not an allowed edit"):
        change(repo, new)
    assert no_validate == []


def test_check_change_follows_the_config(repo, no_validate):
    small = 'instance_type = "t3.micro"'
    with pytest.raises(ValueError, match="needs a person"):
        change(repo, small, allowed={"delete": ["aws_instance"]})
    with pytest.raises(ValueError, match="this edit is: update"):  # the declared action must match the edit
        change(repo, small, action="replace")
    with pytest.raises(ValueError, match="needs a person"):
        change(repo, small, kind="stop")
    assert no_validate == []


def test_a_needed_snapshot_is_never_skipped(repo, no_validate):
    web = STACK_TF[STACK_TF.index('resource "aws_instance"'):]
    with pytest.raises(ValueError, match="can't snapshot an instance"):
        change(repo, "", old=web, address="aws_instance.web", action="delete", kind="delete", snapshot=True)
    off = load_config().terraform_edits | {"snapshot_before_delete": False}
    size, data = "  size     = 1\n", 'aws_ebs_volume.fixture["data"]'
    with pytest.raises(ValueError, match="needs a person"):
        change(repo, size + '  final_snapshot = each.key == "data"\n', old=size, address=data, kind="delete",
               allowed=off, snapshot=True)
    with pytest.raises(ValueError, match="requires a snapshot"):
        change(repo, "", old=REMOVE_DATA[0]["old"], address=data, action="delete", kind="delete", allowed=off, snapshot=True)
    assert no_validate == []


def test_guard_sees_whole_files_and_no_symlinks(repo, no_validate):
    main = repo / "terraform/sandbox/main.tf"
    main.write_text(STACK_TF + "# filler\n" * 10_000 + 'resource "aws_ebs_volume" "far" {\n  size = 1\n}\n')
    with pytest.raises(ValueError, match="outside"):  # past the length the prompt shows
        check_change(repo, "terraform/sandbox",
                     [{"path": "terraform/sandbox/main.tf", "old": '"t3.nano"', "new": '"t3.micro"'},
                      {"path": "terraform/sandbox/main.tf", "old": '"far" {\n  size = 1', "new": '"far" {\n  size = 2'}],
                     [{"address": "aws_instance.web", "actions": ["update"]}], False, repo.parent / "plugins",
                     change_kind="resize_down", allowed=load_config().terraform_edits)
    (repo / "terraform/sandbox/link.tf").symlink_to(repo / "terraform/infra/iam.tf")
    with pytest.raises(ValueError, match="symlink"):
        change(repo, 'instance_type = "t3.micro"')
    assert no_validate == []


# ---- manifest / PR text ------------------------------------------------------------

def test_manifest_and_branch_match_the_ci_scope_guard(tmp_path):
    import scope_guard  # ci/scope_guard.py: the manifest must be what CI expects
    m = render.manifest("cost-r1-001", "terraform/sandbox", "delete", DELETE_DATA)
    path = tmp_path / "m.json"
    path.write_text(json.dumps(m))
    loaded = scope_guard.load_manifest(path)
    assert loaded["version"] == 2 and loaded["change_kind"] == "delete"
    assert loaded["changes"] == [{"stack": "terraform/sandbox", "address": 'aws_ebs_volume.fixture["data"]',
                                  "actions": ["delete"], "for_each_key": "data"}]
    assert render.branch_name("cost-r1-001").startswith(scope_guard.AGENT_BRANCH_PREFIX)
    assert render.manifest_path("x").startswith(scope_guard.MANIFEST_DIR)


def test_pr_text_never_contains_the_account_id():
    p = managed()
    body = render.pr_body(p, "r1", "terraform/sandbox", "aws-optimization-agent", DELETE_DATA, "Removes it.", "diff", ACCT)
    title = render.pr_title(f"Delete arn:aws:ec2:eu-west-1:{ACCT}:volume/v", p, ACCT)
    assert ACCT not in body and ACCT not in title and "<account>" in body
    for heading in ("## Change", "## Why", "## What you give up", "## Evidence", "## Plan scope"):
        assert heading in body


# ---- synthesizer loop (scripted model) ------------------------------------------------

def synth_for(config, repo, responses, tmp_path):
    """Build a Synthesizer that uses the fake repo and scripted model responses.

    Args:
        config: Test config.
        repo: Fake clone root.
        responses: Scripted model responses.
        tmp_path: Per-test temp directory.

    Returns:
        A tuple of (Synthesizer, fake client).
    """
    run_log = RunLog(tmp_path / "runs", "r1")
    fake = ScriptedClient(responses)
    s = Synthesizer(config, LLM(config, run_log=run_log, client=fake), "r1", tmp_path / "work",
                    plugin_cache=tmp_path / "plugins")
    s._clones["aws-optimization-agent"] = (repo, "abc123")  # no network: use the local fixture repo
    return s, fake


def submit(**inp):
    """Build a model response that calls the submit tool.

    Args:
        **inp: The submit tool's input.

    Returns:
        The fake message.
    """
    return msg(block("tool_use", id=f"s{len(inp)}", name=SUBMIT, input=inp))


@needs_tf
def test_synthesizer_retries_after_failed_checks_then_succeeds(config, repo, tmp_path, no_validate):
    bad = dict(title="Remove data volume", explanation="x", edits=REMOVE_DATA,
               plan_changes=[{"address": "aws_ebs_volume.ghost", "actions": ["delete"]}])
    good = dict(bad, plan_changes=DELETE_DATA, explanation="Removes the data entry from local.volumes.")
    s, fake = synth_for(config, repo, [submit(**bad), submit(**good)], tmp_path)
    r = asyncio.run(s.synthesize(managed(requires_snapshot=False), {"Name": "sandbox-data-1"}))
    assert r.status == "ok" and r.plan_changes == DELETE_DATA
    assert "sandbox-data-1" not in r.files["terraform/sandbox/main.tf"]
    # The model saw why its first try failed:
    retry_msg = json.dumps(fake.requests[1]["messages"][-1]["content"], default=str)
    assert "no resource" in retry_msg and "ghost" in retry_msg

    folder = write_change(Path(config.paths.out_dir), "r1", managed(requires_snapshot=False), r, ACCT)
    assert json.loads((folder / "manifest.json").read_text())["proposal_id"] == "cost-r1-001"
    assert ACCT not in (folder / "pr_description.md").read_text()


def test_synthesizer_refuses_protected_stack_without_calling_the_model(config, repo, tmp_path):
    s, fake = synth_for(config, repo, [], tmp_path)
    r = asyncio.run(s.synthesize(managed(iac_path="terraform/infra"), {}))
    assert r.status == "refused" and "only terraform/sandbox" in r.reason and fake.requests == []


def test_synthesizer_give_up_is_recorded(config, repo, tmp_path):
    s, _ = synth_for(config, repo, [submit(title="t", explanation="e", edits=[], plan_changes=[],
                                           give_up_reason="resource is not defined in this stack")], tmp_path)
    r = asyncio.run(s.synthesize(managed(), {}))
    assert r.status == "gave_up" and "not defined" in r.reason


def test_refused_edits_become_a_manual_change_when_retries_run_out(config, repo, tmp_path, no_validate):
    config.synthesizer.max_turns = 2
    bad = dict(title="t", explanation="e", plan_changes=DELETE_DATA,
               edits=REMOVE_DATA + [{"path": "terraform/sandbox/main.tf", "old": "sandbox-archive-vol", "new": "x"}])
    s, fake = synth_for(config, repo, [submit(**bad), submit(**bad)], tmp_path)
    r = asyncio.run(s.synthesize(managed(requires_snapshot=False), {}))
    assert r.status == "manual" and "other entries" in r.reason and not r.files and no_validate == []
    assert "not an allowed edit" in json.dumps(fake.requests[1]["messages"][-1]["content"], default=str)  # it saw why


@pytest.mark.parametrize("kind", ["stop", "other", "resize_down"])
def test_kinds_without_an_allowed_edit_skip_the_model(config, repo, tmp_path, kind):
    config.terraform_edits["resize"] = {}
    s, fake = synth_for(config, repo, [], tmp_path)
    r = asyncio.run(s.synthesize(managed(change_kind=kind), {}))
    assert r.status == "manual" and fake.requests == []


def test_prompt_lists_only_the_allowed_edits(config):
    text = build_prefix([], "ctx", config.terraform_edits).system
    assert "`instance_type` of the aws_instance" in text and "instance_class" not in text and "final_snapshot = each.key" in text
    off = build_prefix([], "ctx", {**config.terraform_edits, "s3_lifecycle_transitions": False, "resize": {}}).system
    assert "lifecycle_configuration" not in off and "memory_size" not in off


def test_synth_prefix_is_byte_identical_between_runs(config):
    files = {"terraform/sandbox/main.tf": STACK_TF}
    reqs = [build_request(config.models.smart, build_prefix([], build_context("r", "terraform/sandbox", files),
                                                                     config.terraform_edits), "task")
            for _ in range(2)]
    strip = lambda r: json.dumps({k: r[k] for k in ("tools", "system")} | {"ctx": r["messages"][0]["content"][0]},
                                 sort_keys=True)
    assert strip(reqs[0]) == strip(reqs[1])


# ---- publisher (fake GitHub MCP server) ---------------------------------------------

def fake_github() -> tuple[MCPServer, list]:
    """Build an in-process fake of the GitHub MCP server that logs every call.

    Returns:
        A tuple of (server, call log).
    """
    srv, log = MCPServer("fake-github"), []

    @srv.tool()
    def list_pull_requests(owner: str, repo: str, head: str = "", state: str = "open", fields: list[str] | None = None) -> str:
        """Fake: there are no PRs.

        Args:
            owner: Repo owner.
            repo: Repo name.
            head: Head branch filter.
            state: State filter.
            fields: Fields to return.

        Returns:
            An empty JSON list.
        """
        log.append(("list_pull_requests", head))
        return "[]"

    @srv.tool()
    def create_branch(owner: str, repo: str, branch: str, from_branch: str = "") -> str:
        """Fake: create a branch.

        Args:
            owner: Repo owner.
            repo: Repo name.
            branch: New branch.
            from_branch: Branch to start from.

        Returns:
            An empty JSON object.
        """
        log.append(("create_branch", branch, from_branch))
        return "{}"

    @srv.tool()
    def push_files(owner: str, repo: str, branch: str, files: list[dict], message: str) -> str:
        """Fake: push files in one commit.

        Args:
            owner: Repo owner.
            repo: Repo name.
            branch: Branch to push to.
            files: Files to push.
            message: Commit message.

        Returns:
            An empty JSON object.
        """
        log.append(("push_files", branch, files, message))
        return "{}"

    @srv.tool()
    def create_pull_request(owner: str, repo: str, title: str, head: str, base: str, body: str = "") -> str:
        """Fake: open a PR.

        Args:
            owner: Repo owner.
            repo: Repo name.
            title: PR title.
            head: Head branch.
            base: Base branch.
            body: PR description.

        Returns:
            JSON with the PR URL.
        """
        log.append(("create_pull_request", title, head, base, body))
        return json.dumps({"html_url": "https://github.com/o/r/pull/7"})

    @srv.tool()
    def merge_pull_request(owner: str, repo: str, pullNumber: int) -> str:  # exists on the real server too
        """Fake: merge a PR (the publisher must never call it).

        Args:
            owner: Repo owner.
            repo: Repo name.
            pullNumber: PR number.

        Returns:
            "merged".
        """
        log.append(("merge_pull_request",))
        return "merged"

    return srv, log


@needs_tf
def test_publish_rechecks_and_opens_exactly_one_pr(config, repo, tmp_path, no_validate):
    s, _ = synth_for(config, repo, [submit(title="Remove sandbox-data-1", explanation="Drops the entry.",
                                           edits=REMOVE_DATA, plan_changes=DELETE_DATA)], tmp_path)
    p = managed(requires_snapshot=False)
    r = asyncio.run(s.synthesize(p, {}))
    out = Path(config.paths.out_dir)
    write_change(out, "r1", p, r, ACCT)
    (out / "r1" / "proposals.json").write_text(json.dumps([p]))

    srv, log = fake_github()
    clone_fn = lambda owner, name, branch, dest: (shutil.copytree(repo, dest), "abc123")[1]
    info = asyncio.run(publish(config, "r1", "cost-r1-001", server=srv, token_fn=lambda r: "unused",
                               clone_fn=clone_fn, plugin_cache=tmp_path / "plugins"))

    assert info["status"] == "opened" and info["url"].endswith("/pull/7")
    assert [c[0] for c in log] == ["list_pull_requests", "create_branch", "push_files", "create_pull_request"]
    pushed = {f["path"]: f["content"] for f in log[2][2]}
    assert set(pushed) == {"terraform/sandbox/main.tf", ".optimizer/manifests/cost-r1-001.json"}
    assert log[1][1] == "optimizer/cost-r1-001" and log[3][3] == "main"
    assert all(ACCT not in json.dumps(c) for c in log)


def test_github_tools_refuse_merge():
    srv, log = fake_github()

    async def go():
        """Try to merge through GitHubTools.

        Returns:
            The PermissionError raised.
        """
        from mcp import Client
        async with Client(srv) as c:
            try:
                await GitHubTools(c).call("merge_pull_request", {"owner": "o", "repo": "r", "pullNumber": 1})
            except PermissionError as e:
                return e

    err = asyncio.run(go())
    assert isinstance(err, PermissionError) and "no merge rights" in str(err)
    assert log == [] and "merge_pull_request" not in ALLOWED_TOOLS


# ---- GitHub App auth ------------------------------------------------------------------

def test_app_jwt_and_scoped_installation_token(tmp_path, monkeypatch):
    import jwt as pyjwt
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from optimizer.delivery.github import app as github_app

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    claims = pyjwt.decode(github_app.app_jwt("42", pem, now=1_000_000), key.public_key(), algorithms=["RS256"],
                          options={"verify_exp": False, "verify_iat": False})
    assert claims == {"iat": 999_940, "exp": 1_000_540, "iss": "42"}

    key_file = tmp_path / "app.pem"
    key_file.write_text(pem)
    key_file.chmod(0o644)
    monkeypatch.setenv("OPTIMIZER_GITHUB_APP_ID", "42")
    monkeypatch.setenv("OPTIMIZER_GITHUB_APP_INSTALLATION_ID", "7")
    monkeypatch.setenv("OPTIMIZER_GITHUB_APP_KEY_FILE", str(key_file))
    with pytest.raises(RuntimeError, match="chmod 600"):
        github_app.installation_token("other-infra")
    key_file.chmod(0o600)

    seen = {}

    class Resp:
        def __enter__(self):
            """Enter the context.

            Returns:
                This response.
            """
            return self
        def __exit__(self, *a):
            """Exit the context without suppressing errors.

            Args:
                *a: Exception info (ignored).

            Returns:
                False.
            """
            return False
        def read(self):
            """Return a fake installation token response.

            Returns:
                The JSON body.
            """
            return b'{"token": "ghs_test"}'

    def opener(req, timeout):
        """Fake urlopen that records the request.

        Args:
            req: The request.
            timeout: Timeout (ignored).

        Returns:
            A fake response.
        """
        seen.update(url=req.full_url, body=json.loads(req.data), auth=req.get_header("Authorization"))
        return Resp()

    assert github_app.installation_token("other-infra", opener=opener) == "ghs_test"
    assert seen["url"].endswith("/app/installations/7/access_tokens")
    assert seen["body"] == {"repositories": ["other-infra"],
                            "permissions": {"contents": "write", "pull_requests": "write"}}
    assert seen["auth"].startswith("Bearer ")
