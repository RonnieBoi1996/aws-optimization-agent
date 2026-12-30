# Runbook: what the report builder needs access to

The report builder runs as IAM role `sandbox-reports-reader`.

Each month-end run:

1. lists the templates in bucket `sandbox-report-templates`, and
2. downloads the templates it needs.

It reads only from that bucket. It never writes to S3, deletes anything or
touches any other bucket: finished reports are emailed, not stored.

| Needs | Action | Resource |
| --- | --- | --- |
| list templates | `s3:ListBucket` | `arn:aws:s3:::sandbox-report-templates` |
| download a template | `s3:GetObject` | `arn:aws:s3:::sandbox-report-templates/*` |

The current policy (`reports-access`) grants `s3:*` on every bucket. It was a
quick fix during setup and was never narrowed.
