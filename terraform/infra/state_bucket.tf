# S3 bucket holding Terraform state for every stack (terraform/infra/, terraform/sandbox/).
# Locking uses S3-native lock files (use_lockfile = true), so there is no DynamoDB table.

resource "aws_s3_bucket" "state" {
  # checkov:skip=CKV_AWS_18:Access logging for a single-user state bucket isn't worth a second bucket; CloudTrail records the bucket's management events.
  # checkov:skip=CKV_AWS_144:Cross-region replication isn't needed for short-lived personal infra; versioning covers accidental overwrites.
  # checkov:skip=CKV_AWS_145:SSE-S3 is used instead of a KMS CMK so the read-only roles never need kms:Decrypt.
  # checkov:skip=CKV2_AWS_62:No consumer for S3 event notifications on the state bucket.
  bucket = local.state_bucket_name

  # Losing state means Terraform forgets what it manages. Make deletion a deliberate,
  # two-step act (remove this block first).
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_versioning" "state" {
  bucket = aws_s3_bucket.state.id
  versioning_configuration {
    status = "Enabled" # every state write keeps the previous version
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_public_access_block" "state" {
  bucket                  = aws_s3_bucket.state.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    object_ownership = "BucketOwnerEnforced" # disables ACLs entirely
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "state" {
  bucket = aws_s3_bucket.state.id

  rule {
    id     = "expire-old-state-versions"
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

data "aws_iam_policy_document" "state_bucket" {
  statement {
    sid     = "DenyInsecureTransport"
    effect  = "Deny"
    actions = ["s3:*"]
    resources = [
      aws_s3_bucket.state.arn,
      "${aws_s3_bucket.state.arn}/*",
    ]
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
}

resource "aws_s3_bucket_policy" "state" {
  bucket = aws_s3_bucket.state.id
  policy = data.aws_iam_policy_document.state_bucket.json

  depends_on = [aws_s3_bucket_public_access_block.state]
}
