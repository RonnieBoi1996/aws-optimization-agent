"""The edit guard on its own: for each allowed edit an accepted example and near misses.

Refused edits exist only as text here. Nothing in this file runs Terraform.
"""

import pytest

from optimizer.delivery.synthesis.edit_guard import _read, _within, check_allowed, check_edit

STACK = "terraform/sandbox"
MAIN, IAM, S3 = (f"{STACK}/{n}.tf" for n in ("main", "iam", "s3"))

ALLOWED = {
    "resize": {"aws_instance": "instance_type", "aws_lambda_function": "memory_size"},
    "delete": ["aws_ebs_volume", "aws_instance"],
    "snapshot_before_delete": True,
    "narrow_iam": ["aws_iam_role_policy", "aws_iam_policy"],
    "s3_lifecycle_transitions": True,
}

MAIN_TF = '''\
# A small stack. This brace is only a comment: {
locals {
  volumes = {
    # Attached to nothing.
    data = { name = "data-1", case = "a" }
    # Must stay.
    archive = { name = "archive-1", case = "b" }
  }
  shared = {
    one = { name = "one" }
    two = { name = "two" }
  }
}

resource "aws_instance" "web" {
  ami           = "ami-1"
  instance_type = "t3.large"
  tags          = { Name = "web }" }
}

resource "aws_instance" "fleet" {
  for_each      = local.shared
  ami           = "ami-1"
  instance_type = "t3.large"
}

resource "aws_ebs_volume" "fixture" {
  for_each = local.volumes
  size     = 1

  tags = { Name = each.value.name }
}

# A volume on its own.
resource "aws_ebs_volume" "single" {
  size = 1
}

resource "aws_ebs_volume" "shared" {
  for_each = local.shared
  size     = 1
}

resource "aws_ebs_volume" "kept" {
  size = 1
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_lambda_function" "api" {
  function_name = "api"
  memory_size   = 128
  description   = <<-EOT
    A heredoc with a brace } and a "quote
  EOT
  # checkov:skip=CKV_AWS_50:Not needed.
}

resource "aws_lambda_function" "plain" {
  function_name = "plain"
}

resource "aws_db_instance" "db" {
  instance_class = "db.t3.large"
}

output "ids" {
  value = { for k, v in aws_ebs_volume.fixture : k => "${v.id}-{" }
}
'''

IAM_TF = '''\
resource "aws_iam_role_policy" "reader" {
  name = "access"
  role = aws_iam_role.reader.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "All"
        Effect   = "Allow"
        Action   = "s3:*"
        Resource = "*"
      },
      {
        Effect    = "Allow"
        Action    = ["sqs:Send*", "sqs:ReceiveMessage"]
        Resource  = "arn:aws:sqs:eu-west-1:*:jobs-*"
        Condition = { StringEquals = { "aws:SourceVpc" = "vpc-1" } }
      },
      {
        Effect   = "Allow"
        Action   = "logs:PutLogEvents"
        Resource = "${aws_cloudwatch_log_group.x.arn}:*"
      },
      {
        Effect   = "Deny"
        Action   = "s3:DeleteBucket"
        Resource = "*"
      }
    ]
  })
}

resource "aws_iam_policy" "from_data" {
  policy = data.aws_iam_policy_document.x.json
}
'''

S3_TF = '''\
resource "aws_s3_bucket" "logs" {
  bucket = "logs-1"
}

resource "aws_s3_bucket" "done" {
  bucket = "done-1"
}

resource "aws_s3_bucket_lifecycle_configuration" "done" {
  bucket = aws_s3_bucket.done.id
  rule {
    id     = "old"
    status = "Enabled"
    expiration { days = 30 }
  }
}
'''
FILES = {MAIN: MAIN_TF, IAM: IAM_TF, S3: S3_TF}

WEB_TYPE = '  instance_type = "t3.large"\n  tags '
DATA_ENTRY = '    data = { name = "data-1", case = "a" }\n'
SINGLE = '# A volume on its own.\nresource "aws_ebs_volume" "single" {\n  size = 1\n}\n\n'


def run(kind, address, path, *edits, files=None, allowed=None, extra=None):
    """Apply text replacements to one file and ask the guard.

    Args:
        kind: change_kind.
        address: The declared address.
        path: File to edit.
        *edits: (old, new) pairs; each `old` must appear exactly once.
        files: The stack before the edit (defaults to FILES).
        allowed: Allowed edits (defaults to ALLOWED).
        extra: Path -> content of files added or replaced as well.

    Returns:
        The verdict.
    """
    before = dict(files or FILES)
    text = before[path]
    for old, new in edits:
        assert text.count(old) == 1, f"{old!r} appears {text.count(old)} times"
        text = text.replace(old, new)
    return check_edit(STACK, before, {**before, path: text, **(extra or {})}, kind, address, allowed or ALLOWED)


def refused(verdict, match=""):
    """Assert a refusal that gives the expected reason.

    Args:
        verdict: The guard's verdict.
        match: Text the reason must contain.
    """
    assert not verdict.ok, "accepted, but should be refused"
    assert match in verdict.reason, verdict.reason
    assert "couldn't check" not in verdict.reason, verdict.reason  # a crash in the guard


def accepted(verdict, action):
    """Assert that the edit is accepted.

    Args:
        verdict: The guard's verdict.
        action: The plan action it must report.
    """
    assert verdict.ok, verdict.reason
    assert verdict.action == action


# ---- resize ------------------------------------------------------------------------

@pytest.mark.parametrize("kind,address,old,new", [
    ("resize_down", "aws_instance.web", WEB_TYPE, '  instance_type = "t3.small"\n  tags '),
    ("resize_down", "aws_instance.web", WEB_TYPE, '  # Mostly idle.\n  instance_type = "t3.small" # was t3.large\n  tags '),
    ("resize_up", "aws_lambda_function.api", "memory_size   = 128", "memory_size   = 512"),
    ("resize_up", "aws_lambda_function.plain", '= "plain"\n', '= "plain"\n  memory_size   = 512\n'),  # was the default
])
def test_resize_accepted(kind, address, old, new):
    accepted(run(kind, address, MAIN, (old, new)), "update")


@pytest.mark.parametrize("value", [
    'file("/etc/hostname")', '"${file("x")}"', "var.size", '"t3.small" # ok\n  user_data = "x"',
    '"t3.small"\n  provisioner "local-exec" {\n    command = "true"\n  }', '["t3.small"]', '"t3 small"', "null",
    'true ? "t3.small" : "t3.nano"', '<<EOT\nt3.small\nEOT', '"t3.\\u0073mall"', '"t3.small" /* open',
])
def test_resize_needs_a_plain_value(value):
    refused(run("resize_down", "aws_instance.web", MAIN, (WEB_TYPE, f"  instance_type = {value}\n  tags ")))


def test_resize_near_misses():
    down = lambda address, *edits, **kw: run("resize_down", address, MAIN, *edits, **kw)
    small = (WEB_TYPE, WEB_TYPE.replace("large", "small"))
    refused(down("aws_instance.web", ('ami           = "ami-1"\n  instance_type = "t3.large"\n  tags',
                                      'ami           = "ami-2"\n  instance_type = "t3.large"\n  tags')), "only instance_type")
    refused(down("aws_lambda_function.api", small), "outside")                        # another resource
    refused(down("aws_instance.web", small, ("memory_size   = 128", "memory_size   = 256")), "outside")  # a second one
    refused(down("aws_instance.web", small, ("# A volume on its own.", "# Changed comment.")), "outside")
    refused(down("aws_instance.ghost", small), "defined 0 times")
    refused(down('aws_instance.web["a"]', small), "no for_each")
    fleet = ('  instance_type = "t3.large"\n}', '  instance_type = "t3.small"\n}')
    refused(down('aws_instance.fleet["one"]', fleet), "shared by every")              # would resize the siblings too
    refused(down("aws_instance.fleet", fleet), "needs its key")
    refused(down("aws_db_instance.db", ("db.t3.large", "db.t3.small")), "isn't allowed")  # off by default
    on = {**ALLOWED, "resize": {"aws_db_instance": "instance_class"}}
    accepted(down("aws_db_instance.db", ("db.t3.large", "db.t3.small"), allowed=on), "update")
    refused(down("aws_instance.web", (WEB_TYPE, "  tags ")), "may not be removed")
    refused(down("aws_instance.web", (WEB_TYPE, WEB_TYPE + " ")), "")                  # only spacing changed


# ---- delete --------------------------------------------------------------------------

def test_delete_accepted():
    delete = lambda address, *edits: run("delete", address, MAIN, *edits)
    accepted(delete("aws_ebs_volume.single", (SINGLE, "")), "delete")
    accepted(delete("aws_ebs_volume.single", (SINGLE, "# The single volume was removed: attached to nothing.\n\n")), "delete")
    accepted(delete('aws_ebs_volume.fixture["data"]', (DATA_ENTRY, "")), "delete")
    accepted(delete('aws_ebs_volume.fixture["data"]', ("    # Attached to nothing.\n" + DATA_ENTRY,
             '    # Removed. To add it back:\n    #   data = { name = "data-1" }\n')), "delete")
    # terraform fmt re-aligns the entries that stay.
    aligned = {MAIN: MAIN_TF.replace("    data = {", "    data    = {")}
    accepted(run("delete", 'aws_ebs_volume.fixture["archive"]', MAIN,
                 ('    archive = { name = "archive-1", case = "b" }\n', ""), ("data    = {", "data = {"), files=aligned), "delete")
    one_line = {MAIN: 'resource "aws_ebs_volume" "v" {\n  for_each = { a = 1, b = 2, c = 3 }\n  size = each.value\n}\n'}
    for key, left in (("a", "{ b = 2, c = 3 }"), ("b", "{ a = 1, c = 3 }"), ("c", "{ a = 1, b = 2 }")):
        accepted(run("delete", f'aws_ebs_volume.v["{key}"]', MAIN, ("{ a = 1, b = 2, c = 3 }", left), files=one_line), "delete")


@pytest.mark.parametrize("address,edits,match", [
    ('aws_ebs_volume.fixture["archive"]', [(DATA_ENTRY, "")], "exactly the entry"),              # the wrong entry
    ('aws_ebs_volume.fixture["data"]', [(DATA_ENTRY, ""), ('"archive-1"', '"other"')], "other entries"),
    ('aws_ebs_volume.fixture["data"]', [(DATA_ENTRY, ""), ("# Must stay.", "# May go.")], "comments"),
    ('aws_ebs_volume.fixture["data"]', [(DATA_ENTRY, '    new = { name = "n" }\n')], "exactly the entry"),
    ('aws_ebs_volume.fixture["data"]', [(DATA_ENTRY, ""), ("size = 1\n}\n\nresource \"aws_ebs_volume\" \"shared", "size = 2\n}\n\nresource \"aws_ebs_volume\" \"shared")], "outside"),
    ('aws_ebs_volume.fixture["ghost"]', [(DATA_ENTRY, "")], "no entry"),
    ('aws_ebs_volume.shared["one"]', [('    one = { name = "one" }\n', "")], "used in 2 places"),  # also feeds aws_instance.fleet
    ("aws_ebs_volume.single", [(SINGLE, SINGLE.replace("size = 1", "size = 2"))], ""),
    ("aws_ebs_volume.single", [(SINGLE, 'data "external" "x" {\n  program = ["true"]\n}\n')], "remove the whole"),
    ("aws_ebs_volume.single", [(SINGLE, ""), ("memory_size   = 128", "memory_size   = 256")], "outside"),
    ("aws_ebs_volume.single", [("# A volume on its own.\n", ""), (SINGLE.split("\n", 1)[1], "# Gone.\n\n"), ("  # checkov:skip=CKV_AWS_50:Not needed.\n", "")], "outside"),
    ("aws_ebs_volume.fixture", [(DATA_ENTRY, "")], "needs its key"),
    ("aws_lambda_function.plain", [('resource "aws_lambda_function" "plain" {\n  function_name = "plain"\n}\n', "")], "isn't allowed"),
    ("aws_ebs_volume.kept", [('resource "aws_ebs_volume" "kept" {\n  size = 1\n  lifecycle {\n    prevent_destroy = true\n  }\n}\n', "")], "prevent_destroy"),
])
def test_delete_near_misses(address, edits, match):
    refused(run("delete", address, MAIN, *edits), match)


def test_delete_keeps_comments_that_are_not_its_own():
    code = '# File header.\n\n# About a.\nresource "aws_ebs_volume" "a" {\n  size = 1\n} # a ends\n# About b.\nresource "aws_ebs_volume" "b" {\n  size = 1\n}\n'
    go = lambda left: run("delete", "aws_ebs_volume.a", MAIN, (code[:code.index('resource "aws_ebs_volume" "b"')], left), files={MAIN: code})
    accepted(go("# File header.\n\n# About b.\n"), "delete")
    accepted(go("# File header.\n\n# a was removed.\n# About b.\n"), "delete")
    refused(go("# About b.\n"), "comments")
    refused(go("# File header.\n\n"), "comments")
    refused(go("# File header, edited.\n\n# About b.\n"), "comments")


@pytest.mark.parametrize("use", ['"${local.volumes["archive"].name}"', '"${length(local . volumes)}"', "local[\"volumes\"]"])
def test_delete_refused_when_the_map_is_used_elsewhere(use):
    files = {**FILES, S3: S3_TF + f"output \"o\" {{\n  value = {use}\n}}\n"}
    refused(run("delete", 'aws_ebs_volume.fixture["data"]', MAIN, (DATA_ENTRY, ""), files=files), "local")


# ---- snapshot before delete ---------------------------------------------------------------

FIXTURE_SIZE = "for_each = local.volumes\n  size     = 1\n"


def snap(address, value, old=FIXTURE_SIZE, **kw):
    """Add final_snapshot after some text and ask the guard.

    Args:
        address: The declared address.
        value: The value to set.
        old: Text to add it after.
        **kw: Passed to run.

    Returns:
        The verdict.
    """
    return run("delete", address, MAIN, (old, f"{old}  final_snapshot = {value}\n"), **kw)


def test_snapshot():
    data, single = 'aws_ebs_volume.fixture["data"]', '"single" {\n  size = 1\n'
    accepted(snap(data, 'each.key == "data" # before it is deleted'), "update")
    accepted(snap("aws_ebs_volume.single", "true", single), "update")
    refused(snap(data, "true"), "must be exactly")             # would also change the other volumes
    refused(snap(data, 'each.key == "archive"'), "must be exactly")
    refused(snap(data, "each.value.snap"), "must be exactly")
    refused(snap(data, 'each.key == "data" || true'), "must be exactly")
    refused(snap("aws_ebs_volume.single", "false", single), "must be exactly")
    refused(snap("aws_ebs_volume.single", 'each.key == "data"', single), "must be exactly")
    refused(snap("aws_ebs_volume.single", "true\n  snapshot_id = \"snap-1\"", single), "only final_snapshot")
    refused(snap(data, 'each.key == "data"', allowed={**ALLOWED, "snapshot_before_delete": False}), "isn't allowed")
    # Already on for another volume: don't switch that one off.
    other = {MAIN: MAIN_TF.replace(FIXTURE_SIZE, FIXTURE_SIZE + '  final_snapshot = each.key == "archive"\n')}
    refused(run("delete", data, MAIN, ('each.key == "archive"', 'each.key == "data"'), files=other), "already set")


# ---- IAM --------------------------------------------------------------------------------------

STATEMENTS = IAM_TF[IAM_TF.index("    Statement = ["):IAM_TF.index("  })\n")]
DENY = '{ Effect = "Deny", Action = "s3:DeleteBucket", Resource = "*" }'


def allow(action='"s3:GetObject"', resource='"arn:aws:s3:::templates/*"', more=""):
    """One Allow statement as HCL.

    Args:
        action: Action expression.
        resource: Resource expression.
        more: Extra attributes, starting with a comma.

    Returns:
        The statement.
    """
    return f'{{ Effect = "Allow", Action = {action}, Resource = {resource}{more} }}'


def narrow(*statements, deny=DENY, **kw):
    """Replace the policy's statements and ask the guard.

    Args:
        *statements: The new statements, as HCL.
        deny: The statement that keeps the Deny ("" drops it).
        **kw: Passed to run.

    Returns:
        The verdict.
    """
    body = ",\n".join([*statements, *([deny] if deny else [])])
    return run("narrow_permissions", "aws_iam_role_policy.reader", IAM, (STATEMENTS, f"    Statement = [\n{body}\n]\n"), **kw)


VPC = ', Condition = { StringEquals = { "aws:SourceVpc" = "vpc-1" } }'
JOBS = '"arn:aws:sqs:eu-west-1:*:jobs-a"'


@pytest.mark.parametrize("statement", [
    allow(),
    allow('["s3:GetObject", "s3:ListBucket"]', '["arn:aws:s3:::templates", "arn:aws:s3:::templates/*"]'),
    allow('"S3:Get*"', '"*"'),
    allow(more=', Sid = "Read", Condition = { Bool = { "aws:SecureTransport" = "true" } }'),  # a new condition narrows
    allow('"sqs:SendMessage"', JOBS, VPC),
    allow('"logs:PutLogEvents"', '"${aws_cloudwatch_log_group.x.arn}:*"'),                      # unchanged statement
])
def test_narrower_policy_accepted(statement):
    accepted(narrow("# Only what it uses.\n" + statement), "update")


@pytest.mark.parametrize("statement,match", [
    (allow('"iam:PassRole"', '"*"'), "can't show"),                                    # a new action
    (allow('"*"', '"*"'), "can't show"),
    (allow('["s3:GetObject", "ec2:RunInstances"]', '"*"'), "can't show"),
    (allow('"sqs:SendMessage"', '"*"', VPC), "can't show"),                            # a wider resource
    (allow('"sqs:SendMessage"', '"arn:aws:sqs:*:*:jobs-a"', VPC), "can't show"),
    (allow('"sqs:*"', JOBS, VPC), "can't show"),
    (allow('"sqs:SendMessage"', JOBS), "can't show"),                                  # the condition is gone
    (allow('"sqs:SendMessage"', JOBS, VPC.replace('"vpc-1"', '["vpc-1", "vpc-2"]')), "can't show"),
    (allow('"sqs:SendMessage"', JOBS, VPC.replace("StringEquals", "StringLike")), "can't show"),
    (allow('"logs:PutLogEvents"', '"arn:aws:logs:eu-west-1:1:log-group:x:*"'), "can't show"),  # old one is a reference
    (allow(more=', Principal = "*"'), "Principal"),
    (allow(more=', NotAction = "s3:Put*"'), "NotAction"),
    (allow(more=', NotResource = "*"'), "NotResource"),
    (allow('"${file("x")}"'), "plain literal"),
    (allow('file("x")'), "plain literal"),
    (allow('[for a in ["s3:GetObject"] : a]'), "plain literal"),
    (allow('["s3:GetObject"], Effect = "Allow"'), "twice"),
    (allow(more=', effect = "Allow"'), "case"),
    ('{ Effect = "Allow", Resource = "*" }', "needs Action"),
    ('{ Effect = "Maybe", Action = "s3:GetObject", Resource = "*" }', "Effect"),
    ("local.statement", "statements"),
    (allow('"s3:Get Object"'), "malformed"), (allow(resource='"templates/*"'), "malformed"), (allow(more=', Sid = "a b"'), "malformed"),
])
def test_wider_or_unprovable_policy_refused(statement, match):
    refused(narrow(statement), match)


def test_iam_near_misses():
    refused(narrow(allow(), deny=""), "Deny")
    refused(narrow(allow(), deny=DENY.replace("DeleteBucket", "DeleteObject")), "Deny")
    policy = lambda *edits, address="aws_iam_role_policy.reader": run("narrow_permissions", address, IAM, *edits)
    get = ('Action   = "s3:*"', 'Action   = "s3:GetObject"')
    accepted(policy(get), "update")
    refused(policy(get, ('name = "access"', 'name = "other"')), "only policy")
    refused(policy(get, ("aws_iam_role.reader.id", "aws_iam_role.admin.id")), "only policy")
    refused(policy(get, ('"2012-10-17"', '"2008-10-17"')), "only the policy's Statement")
    refused(policy(('Sid      = "All"', 'Sid      = "Renamed"')), "don't change")
    refused(policy(("jsonencode({", 'file("x") == "" ? "" : jsonencode({')), "jsonencode")
    refused(policy(("data.aws_iam_policy_document.x.json", 'jsonencode({ Statement = [] })'),
                   address="aws_iam_policy.from_data"), "current policy")
    refused(narrow(allow(), allowed={**ALLOWED, "narrow_iam": ["aws_iam_policy"]}), "isn't allowed")
    trust = {IAM: 'resource "aws_iam_role" "r" {\n  path = "/workload/"\n}\n'}
    refused(run("narrow_permissions", "aws_iam_role.r", IAM, ("/workload/", "/x/"), files=trust), "isn't allowed")


@pytest.mark.parametrize("new,old,ok", [
    ("abc", "a*", True), ("a*", "a*", True), ("a*", "abc", False), ("*", "a*", False), ("a*b", "a*", True), ("a", "a*", True),
    ("a?", "a*", True), ("a*", "a?", False), ("a?", "a?", True), ("ab", "a?", True), ("a?", "ab", False), ("", "*", True),
    ("a*c", "a*b*c", False), ("aXbYc", "a*b*c", True), ("a**", "a*", True), ("", "", True), ("a", "", False),
])
def test_pattern_containment(new, old, ok):
    assert _within(new, old) is ok


# ---- S3 lifecycle --------------------------------------------------------------------------------

RULE = '''  rule {
    id     = "to-ia"
    status = "Enabled"
    filter {}
    transition {
      days          = 30
      storage_class = "STANDARD_IA"
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
'''
ABORT = RULE[RULE.index("    abort"):RULE.rindex("  }")]
CLEANUP = f'  rule {{\n    id     = "cleanup"\n    status = "Enabled"\n    filter {{}}\n{ABORT}  }}\n'
PREFIX = RULE.replace("filter {}", 'filter {\n      prefix = "old/"\n    }')


def lifecycle(bucket="aws_s3_bucket.logs.id", rule=RULE, name="logs", rtype="aws_s3_bucket_lifecycle_configuration", **kw):
    """Add a lifecycle configuration after the first bucket and ask the guard.

    Args:
        bucket: The bucket expression.
        rule: The rule blocks.
        name: Name of the new resource.
        rtype: Type of the new resource.
        **kw: Passed to run.

    Returns:
        The verdict.
    """
    anchor = '  bucket = "logs-1"\n}\n'
    new = f'{anchor}\n# Rarely read.\nresource "{rtype}" "{name}" {{\n  bucket = {bucket}\n{rule}}}\n'
    return run("storage_class", "aws_s3_bucket_lifecycle_configuration.logs", S3, (anchor, new), **kw)


def test_lifecycle_accepted():
    accepted(lifecycle(), "create")
    accepted(lifecycle("aws_s3_bucket.logs.bucket"), "create")
    accepted(lifecycle(rule=PREFIX.replace(ABORT, "") + CLEANUP), "create")  # a prefix needs a second rule for the cleanup
    accepted(lifecycle(rule=CLEANUP + PREFIX.replace(ABORT, "")), "create")
    at_end = S3_TF + f'\nresource "aws_s3_bucket_lifecycle_configuration" "logs" {{\n  bucket = aws_s3_bucket.logs.id\n{RULE}}}\n'
    accepted(check_edit(STACK, FILES, {**FILES, S3: at_end}, "storage_class",
                        "aws_s3_bucket_lifecycle_configuration.logs", ALLOWED), "create")


@pytest.mark.parametrize("kw,match", [
    (dict(rule=RULE.replace("    filter {}", "    expiration {\n      days = 90\n    }")), "expiration"),
    (dict(rule=RULE.replace("    filter {}", "    noncurrent_version_expiration {\n      noncurrent_days = 1\n    }")), "expiration"),
    (dict(rule='  rule {\n    id     = "x"\n    status = "Enabled"\n  }\n'), "at least one transition"),
    (dict(rule=""), "no rule"),
    (dict(rule=RULE.replace(ABORT, "")), "must have abort_incomplete"),       # checkov would fail it in CI
    (dict(rule=PREFIX), "must have abort_incomplete"),
    (dict(rule=CLEANUP), "at least one transition"),
    (dict(rule=RULE.replace("initiation = 7", "initiation = 6")), "at least 7"),
    (dict(rule=RULE.replace("initiation = 7", "initiation = var.days")), "days_after_initiation"),
    (dict(rule=RULE.replace("initiation = 7", "initiation = 7\n      days = 1")), "days isn't allowed"),
    (dict(rule=RULE + CLEANUP.replace(ABORT, "    expiration {\n      days = 90\n    }\n")), "expiration"),
    (dict(rule=RULE.replace("days          = 30", "days          = var.days")), "days"),
    (dict(rule=RULE.replace('"STANDARD_IA"', '"FREE"')), "storage_class"),
    (dict(rule=RULE + '  provisioner "local-exec" {\n    command = "true"\n  }\n'), "provisioner"),
    (dict(rule=RULE + "  depends_on = [aws_s3_bucket.done]\n"), "depends_on"),
    (dict(bucket='"logs-1"'), "must refer"),
    (dict(bucket="aws_s3_bucket.logs.arn"), "must refer"),
    (dict(bucket="aws_s3_bucket.ghost.id"), "defined 0 times"),
    (dict(bucket='aws_s3_bucket.logs["a"].id'), "no for_each"),
    (dict(bucket="aws_s3_bucket.done.id"), "different bucket"),   # it already has a configuration
    (dict(name="other"), "exactly one block"),
    (dict(rtype="aws_s3_bucket_policy"), "exactly one block"),
    (dict(allowed={**ALLOWED, "s3_lifecycle_transitions": False}), "no allowed edit"),
])
def test_lifecycle_near_misses(kw, match):
    refused(lifecycle(**kw), match)


# ---- anything else --------------------------------------------------------------------------------

@pytest.mark.parametrize("added", [
    'data "external" "x" {\n  program = ["true"]\n}\n', 'output "o" {\n  value = "x"\n}\n', 'module "m" {\n  source = "./m"\n}\n',
    'provider "aws" {\n  region = "eu-west-1"\n}\n', 'resource "terraform_data" "x" {\n  provisioner "local-exec" {\n    command = "true"\n  }\n}\n',
    'terraform {\n}\n', 'variable "v" {}\n',
])
@pytest.mark.parametrize("kind,address,edit", [
    ("delete", 'aws_ebs_volume.fixture["data"]', (DATA_ENTRY, "")),
    ("delete", "aws_ebs_volume.single", (SINGLE, "")),
    ("resize_down", "aws_instance.web", (WEB_TYPE, WEB_TYPE.replace("large", "small"))),
])
def test_new_blocks_are_refused_next_to_an_allowed_edit(added, kind, address, edit):
    refused(run(kind, address, MAIN, edit, ('output "ids"', added + 'output "ids"')), "")
    refused(run(kind, address, MAIN, (edit[0], edit[1] + added)), "")


def test_files_may_not_be_added_removed_or_edited_together():
    edit = (DATA_ENTRY, "")
    go = lambda **kw: run("delete", 'aws_ebs_volume.fixture["data"]', MAIN, edit, **kw)
    refused(go(extra={f"{STACK}/new.tf": "# nothing\n"}), "added or removed")
    refused(go(extra={IAM: IAM_TF + "\n"}), "2 files")
    without = {MAIN: MAIN_TF.replace(*edit)}
    refused(check_edit(STACK, FILES, without, "delete", 'aws_ebs_volume.fixture["data"]', ALLOWED), "added or removed")
    for odd in ("override.tf", "x_override.tf", "x.tf.json"):
        refused(go(files={**FILES, f"{STACK}/{odd}": ""}), "override")
    nested = {**FILES, f"{STACK}/mod/main.tf": MAIN_TF}
    refused(run("delete", 'aws_ebs_volume.fixture["data"]', f"{STACK}/mod/main.tf", edit, files=nested), "isn't directly in")
    refused(check_edit(STACK, FILES, FILES, "delete", "aws_ebs_volume.single", ALLOWED), "changes nothing")


@pytest.mark.parametrize("line", ["# checkov:skip=CKV_AWS_8:fine", "# tflint-ignore: all", "/* tfsec:ignore:x */"])
def test_edits_may_not_silence_a_scanner(line):
    refused(run("resize_down", "aws_instance.web", MAIN, (WEB_TYPE, f"  {line}\n" + WEB_TYPE.replace("large", "small"))), "scanner")


def test_kinds_and_addresses_without_an_edit():
    for kind in ("stop", "other", None, "destroy"):
        refused(run(kind, "aws_ebs_volume.single", MAIN, (SINGLE, "")), "needs a person")
    for address in ("module.x.aws_ebs_volume.single", "aws_ebs_volume.fixture[0]", "data.aws_ami.x", "", "single"):
        refused(run("delete", address, MAIN, (SINGLE, "")), "isn't a resource address")


@pytest.mark.parametrize("junk", [
    '"open', "<<EOT\nopen\n", "/* open", '"${open"', "a = 1", "x {", "}", "x 'y' {}", "x {\r\n}", "x {}\u202e", "x {\n  a = (1]\n}",
    "x {\n  a =\n}", "x {\n  a = 1\n  a = 2\n}", 'x {\n  a = "$$${b}"\n}', "x {} y {}",
])
def test_code_the_guard_cannot_read_is_refused(junk):
    files = {**FILES, S3: S3_TF + junk}
    refused(run("delete", "aws_ebs_volume.single", MAIN, (SINGLE, ""), files=files), "")
    refused(run("delete", "aws_ebs_volume.single", MAIN, (SINGLE, junk + "\n")), "")


def test_strings_heredocs_and_comments_can_hide_braces():
    f = _read("x.tf", 'a "b" {\n  c = "}${ { d = "}" }.d }"\n  e = <<EOT\n}\n  ${"}"} EOT x\n  EOT\n  /* } */ f = 1 # }\n}\ng {}\n')
    assert [b.type for b in f.items] == ["a", "g"]
    assert [a.name for a in f.items[0].items] == ["c", "e", "f"]


def test_deep_nesting_is_refused_not_a_crash():
    deep = "x {\n  a = " + '"${' * 5000 + "1" + '}"' * 5000 + "\n}\n"
    v = run("delete", "aws_ebs_volume.single", MAIN, (SINGLE, ""), files={**FILES, S3: deep})
    assert not v.ok


# ---- the config section ------------------------------------------------------------------------------

@pytest.mark.parametrize("section,match", [
    (None, "terraform_edits is missing"), ([], "terraform_edits is missing"),
    ({"rename": True}, "unknown edit rename"),
    ({"resize": {"aws_instance": "user_data"}}, "unknown attribute 'user_data'"),
    ({"resize": {"aws_lb": "name"}}, "unknown resource type 'aws_lb'"),
    ({"delete": ["aws_db_instance"]}, "unknown resource type 'aws_db_instance'"),
    ({"delete": "aws_instance"}, "must be a list"), ({"narrow_iam": ["aws_iam_role"]}, "unknown resource type"),
    ({"snapshot_before_delete": "yes"}, "true or false"),
])
def test_bad_section_is_an_error(section, match):
    with pytest.raises(ValueError, match=match):
        check_allowed(section)


def test_an_omitted_edit_is_off():
    assert check_allowed({}) == {"resize": {}, "delete": [], "narrow_iam": [], "snapshot_before_delete": False,
                                 "s3_lifecycle_transitions": False}
    refused(run("delete", "aws_ebs_volume.single", MAIN, (SINGLE, ""), allowed={**ALLOWED, "delete": []}), "isn't allowed")
    refused(run("resize_down", "aws_instance.web", MAIN, (WEB_TYPE, WEB_TYPE.replace("large", "small")),
                allowed={"delete": ["aws_instance"]}), "no allowed edit")
