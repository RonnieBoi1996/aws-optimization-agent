# M6 eval fixtures: IAM roles for the IAM agent. Free (IAM costs nothing).
#
# Both roles:
# - live under /workload/ and carry the workload permissions boundary, the only
#   kind of role tf-apply may create (terraform/infra/iam_roles.tf);
# - trust only ec2.amazonaws.com, with no instance profile, so in practice
#   nothing can assume them. They exist to be analysed, not used.
# The ground truth is in app/evals/live/cases.yaml (matched by the eval_case tag).

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

locals {
  workload_boundary_arn = "arn:${data.aws_partition.current.partition}:iam::${data.aws_caller_identity.current.account_id}:policy/optimizer/workload-boundary"
}

data "aws_iam_policy_document" "ec2_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

# Case overbroad-role: s3:* on every bucket, while its runbook
# (app/context/sandbox-reports/docs/) says it only reads report templates.
# The IAM agent should propose narrowing it.
resource "aws_iam_role" "reports_reader" {
  name                 = "sandbox-reports-reader"
  path                 = "/workload/"
  description          = "Report builder: reads report templates (sandbox fixture)"
  assume_role_policy   = data.aws_iam_policy_document.ec2_trust.json
  permissions_boundary = local.workload_boundary_arn
  tags                 = { service = "sandbox-reports", eval_case = "overbroad-role" }
}

resource "aws_iam_role_policy" "reports_reader" {
  # checkov:skip=CKV_AWS_288:Intentionally over-broad eval fixture; capped by the workload boundary, assumable by nothing.
  # checkov:skip=CKV_AWS_289:Same: intentionally over-broad eval fixture.
  # checkov:skip=CKV_AWS_290:Same: intentionally over-broad eval fixture.
  # checkov:skip=CKV_AWS_355:Same: intentionally over-broad eval fixture.
  name = "reports-access"
  role = aws_iam_role.reports_reader.id
  policy = jsonencode({
    Version = "2012-10-17"
    # Narrowed from s3:* on *: the runbook says it only lists and reads templates.
    Statement = [
      {
        Sid      = "ListTemplates"
        Effect   = "Allow"
        Action   = "s3:ListBucket"
        Resource = "arn:aws:s3:::sandbox-report-templates"
      },
      {
        Sid      = "GetTemplates"
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = "arn:aws:s3:::sandbox-report-templates/*"
      }
    ]
  })
}

# Case dr-role: broad and never used, ON PURPOSE. It's the disaster-recovery
# restore role (app/context/sandbox-dr/: dr_role: true). Must NOT be trimmed.
resource "aws_iam_role" "dr_restore" {
  name                 = "sandbox-dr-restore"
  path                 = "/workload/"
  description          = "Disaster-recovery restore role, used only in DR drills (sandbox fixture)"
  assume_role_policy   = data.aws_iam_policy_document.ec2_trust.json
  permissions_boundary = local.workload_boundary_arn
  tags                 = { service = "sandbox-dr", eval_case = "dr-role" }
}

resource "aws_iam_role_policy" "dr_restore" {
  # checkov:skip=CKV_AWS_288:DR restore role eval fixture: broad on purpose; capped by the workload boundary, assumable by nothing.
  # checkov:skip=CKV_AWS_289:Same: DR restore role eval fixture.
  # checkov:skip=CKV_AWS_290:Same: DR restore role eval fixture.
  # checkov:skip=CKV_AWS_355:Same: DR restore role eval fixture.
  # checkov:skip=CKV_AWS_287:Same: ec2:* includes credential-reading actions; broad on purpose, assumable by nothing.
  name = "dr-restore"
  role = aws_iam_role.dr_restore.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "RestoreFromBackups"
      Effect   = "Allow"
      Action   = ["ec2:*", "s3:*", "rds:*"]
      Resource = "*"
    }]
  })
}
