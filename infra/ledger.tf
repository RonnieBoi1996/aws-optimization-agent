# Decision ledger: what has already been decided, so agents don't re-propose it (rule R0).
#
# One JSON object, compiled by code (`optimizer ledger sync`) from your gate answers
# and the agent PRs' outcomes. No model writes it and nobody types it.
#
#   - optimizer-ledger-writer: the ONLY identity that can write the object. Only your
#     SSO admin role can assume it (same trust as view-only). Used by `ledger sync`,
#     which runs on its own after runs, never inside the agent processes.
#   - optimizer-agent-read: may read exactly this one object (iam_roles.tf and
#     iam_boundaries.tf carve it out of the data-plane deny). Every other object
#     read stays denied.
# The worst a bad ledger can do is HIDE proposals: R0 only ever drops.

locals {
  ledger_bucket_name = "optimizer-ledger-${local.account_id}-${var.region}"
  ledger_object_key  = "ledger/ledger.json"
  ledger_object_arn  = "arn:${local.partition}:s3:::${local.ledger_bucket_name}/${local.ledger_object_key}"
  ledger_writer_arn  = "${local.iam_arn_prefix}:role${local.protected_path}optimizer-ledger-writer"
}

resource "aws_s3_bucket" "ledger" {
  # checkov:skip=CKV_AWS_18:Access logging would need another bucket; CloudTrail records who wrote the object.
  # checkov:skip=CKV_AWS_144:Cross-region replication isn't needed; versioning covers bad writes.
  # checkov:skip=CKV_AWS_145:SSE-S3, so the agent role never needs kms:Decrypt.
  # checkov:skip=CKV2_AWS_62:No consumer for S3 event notifications.
  bucket = local.ledger_bucket_name
}

resource "aws_s3_bucket_versioning" "ledger" {
  bucket = aws_s3_bucket.ledger.id
  versioning_configuration {
    status = "Enabled" # a bad sync can be rolled back to the previous version
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "ledger" {
  bucket = aws_s3_bucket.ledger.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_public_access_block" "ledger" {
  bucket                  = aws_s3_bucket.ledger.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "ledger" {
  bucket = aws_s3_bucket.ledger.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "ledger" {
  bucket = aws_s3_bucket.ledger.id
  rule {
    id     = "expire-old-ledger-versions"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = 90
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
}

data "aws_iam_policy_document" "ledger_bucket" {
  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.ledger.arn, "${aws_s3_bucket.ledger.arn}/*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }

  # Belt and braces: even an admin-level policy elsewhere can't write objects here.
  # Only the ledger writer can. (Terraform never writes objects, only bucket settings.)
  statement {
    sid       = "OnlyTheLedgerWriterWritesObjects"
    effect    = "Deny"
    actions   = ["s3:PutObject", "s3:DeleteObject", "s3:DeleteObjectVersion", "s3:PutObjectAcl"]
    resources = ["${aws_s3_bucket.ledger.arn}/*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "ArnNotEquals"
      variable = "aws:PrincipalArn"
      values   = [local.ledger_writer_arn]
    }
  }
}

resource "aws_s3_bucket_policy" "ledger" {
  bucket     = aws_s3_bucket.ledger.id
  policy     = data.aws_iam_policy_document.ledger_bucket.json
  depends_on = [aws_s3_bucket_public_access_block.ledger]
}

# --- the writer ----------------------------------------------------------------

resource "aws_iam_role" "ledger_writer" {
  name                 = "optimizer-ledger-writer"
  path                 = local.protected_path
  description          = "Writes the decision ledger object. Nothing else."
  max_session_duration = 3600
  assume_role_policy   = data.aws_iam_policy_document.sso_admin_trust.json
}

data "aws_iam_policy_document" "ledger_writer" {
  statement {
    sid       = "ReadAndWriteTheLedgerObjectOnly"
    actions   = ["s3:GetObject", "s3:PutObject"]
    resources = [local.ledger_object_arn]
  }
}

resource "aws_iam_role_policy" "ledger_writer" {
  name   = "optimizer-ledger-writer"
  role   = aws_iam_role.ledger_writer.id
  policy = data.aws_iam_policy_document.ledger_writer.json
}
