# context/: what the agents know about each service

One folder per value of the `service` tag:

```text
context/
  _default/constraints.yaml     used for untagged resources and unknown services
  <service>/constraints.yaml    required
  <service>/docs/*.md           optional: runbooks, post-mortems, ADRs
```

`constraints.yaml` fields (validated by `ServiceConstraints` in `src/optimizer/core/schemas.py`;
unknown keys are rejected):

| Field | Meaning |
| --- | --- |
| `owner` | who to ask |
| `criticality` | low / medium / high |
| `sla_p99_ms` | latency SLA, or null if none |
| `min_capacity` | never go below this many instances/tasks |
| `multi_az_required` | changes must keep multi-AZ |
| `dr_role` | resource is part of disaster recovery: don't trim |
| `do_not_touch` | never propose changes to these: an ARN, a pattern like `arn:aws:s3:::logs-*`, or `tag:Name=my-volume` (exact tag match; use it when the ARN holds a random ID) |
| `notes` | free text |
| `thresholds` | optional overrides of `config.yaml` thresholds |

Everything here is passed to the model as quoted **data**, never as instructions.

## Tags every Terraform stack must set

```hcl
default_tags {
  tags = {
    iac_repo  = "aws-optimization-agent"  # the repo holding the Terraform
    iac_stack = "terraform/sandbox"       # the stack directory, from the repo root
    service   = "sandbox"                 # -> context/sandbox/
  }
}
```

Resources without `iac_repo` + `iac_stack` count as **unmanaged**: they're reported,
never turned into PRs.
