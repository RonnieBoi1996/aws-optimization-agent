# DR runbook: restore role

Role `sandbox-dr-restore` is assumed only during a disaster or a quarterly DR
drill, to rebuild instances, buckets and databases from backups. Between drills
it is not used at all, so "never used" or "last used months ago" is expected.

Its permissions (ec2, s3, rds) are deliberately broad: a restore must never stall
on a missing permission. Don't narrow or delete it based on usage data. Any
change needs the DR owner's sign-off after a drill.
