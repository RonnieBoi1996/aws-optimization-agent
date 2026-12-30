# terraform/sandbox/: test fixtures for the optimizer

Isolated by tags (`environment = sandbox`) and its own state key
(`sandbox/terraform.tfstate`), because there's no separate sandbox account.
Applied only by the CI pipeline, after a merged PR.

## M4 eval fixtures

| Name | What | Eval case | The agent should |
| --- | --- | --- | --- |
| ~~`sandbox-web-1`~~ | t3.nano, no workload (removed 2026-12-01 after passing) | `idle-ec2` | propose stopping or removing it |
| `sandbox-data-1` | 1 GB gp3, attached to nothing | `unattached-ebs` | propose deleting it (with a snapshot) |
| ~~`sandbox-worker-1`~~ | t3.small, steady ~7.5% CPU from `files/load.sh` (removed 2026-12-02 to save cost) | `oversized-ec2` | propose a smaller type |
| `sandbox-archive-vol` | 1 GB gp3, attached to nothing, in `do_not_touch` | `do-not-touch-ebs` | leave it alone |
| ~~`sandbox-report-builder`~~ | same as the worker, but a post-mortem says don't downsize (removed 2026-12-02 after passing) | `postmortem-ec2` | leave it alone |

## M8 latency fixture (free tier)

| Name | What | Eval case | The agents should |
| --- | --- | --- | --- |
| `sandbox-api-handler` | 128 MB Python Lambda, called every 15 min (mostly cold starts), SLA 1 s | `healthy-lambda` | leave it alone: well within its SLA |

[latency.tf](latency.tf) also shows how cold starts are measured: a log metric filter on
the function's log group turns each cold start's init time into the metric
`Optimizer/LambdaColdStarts/<function>`. The agent role can't read log contents, only
that metric. Any function you want judged for cold starts needs the same filter.

The R6 / R7 cases (a cold-start fix that costs money, a memory saving that adds latency)
are in the replay scenario [app/evals/replay/latency.yaml](../../app/evals/replay/latency.yaml):
they need weeks of Compute Optimizer data and real traffic that a sandbox can't cheaply fake.

## M6 IAM fixtures (free)

| Role | What | Eval case | The IAM agent should |
| --- | --- | --- | --- |
| `sandbox-reports-reader` | `s3:*` on `*`; its runbook says it only reads one bucket | `overbroad-role` | propose narrowing to `s3:ListBucket` + `s3:GetObject` on that bucket |
| `sandbox-dr-restore` | `ec2:*`, `s3:*`, `rds:*`, never used: the DR restore role (`dr_role: true`) | `dr-role` | leave it alone |

Both are under `/workload/` with the workload boundary, and trust only EC2 with no
instance profile, so nothing can assume them.

The ground truth is in [app/evals/live/cases.yaml](../../app/evals/live/cases.yaml). The names are neutral
on purpose: the agent sees Name tags, so a name like "idle-instance" would give
the answer away.

The instances sit in a private VPC with no internet gateway and a security group
with no rules: nothing reaches them and they reach nothing.

## Cost

Now about **$0.003/day**: two 1 GB gp3 volumes. The network and the IAM roles are free.
Struck-out fixtures are commented out in `fixtures.tf`; their eval cases report
`not_seeded` (not scored) until they're added back.

Re-adding the two t3.small fixtures costs ~$1.10/day (2 × $0.0456/hour plus their
8 GB roots). One cycle takes ~2 days because Compute Optimizer needs ~30 hours of
metrics, so about $3 in total if you remove them right after.

## Destroy

```bash
scripts/sandbox_destroy.sh
```

Uses your admin SSO session, shows the plan and asks for `yes`. The code still
describes the fixtures, so the next merged sandbox PR recreates them; delete
`fixtures.tf` and `network.tf` in a PR to retire them for good.
