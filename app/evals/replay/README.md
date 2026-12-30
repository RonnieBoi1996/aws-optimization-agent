# evals/replay/: the agents on recorded data, no AWS

```bash
uv run optimizer eval --replay                                # every scenario, once (~$0.10 each)
uv run optimizer eval --replay --scenario sandbox-baseline    # one scenario
uv run optimizer eval --replay --repeat 3                     # 3 runs each: how stable are the answers?
uv run optimizer eval --replay --gate                         # answer the escalations yourself (try the human gate)
```

Each run also prints what the rule engine decided for every proposal (rule ID and
reason). Without `--gate`, escalations stay "pending": the score is about the agents.

Needs `ANTHROPIC_API_KEY` only: no AWS profile, no account ID. Each run is saved
under `out/<run_id>/` (with `eval.md`), plus a combined `out/replay-<time>.md`. Exit
code 1 if any run has a false positive or a miss.

## What's real and what's recorded

| Real (same code as a live run) | Recorded (from the scenario file) |
| --- | --- |
| the model, prompts, LangGraph flow | what each aws-insights tool returns |
| `context/` docs and constraints | the account's resources and tags |
| validation, protections, scoring | which ARNs exist |
| tool names and descriptions (same `build_server`) | |

`get_policy_validation` is computed, not recorded: the agent validates a policy it
just wrote. Our breadth check runs for real; Access Analyzer is replaced by "no findings".

**What replay can't catch:** AWS behaving differently from what we recorded. The
live runs found three such surprises (Compute Optimizer sizes for peak CPU, the
tagging API doesn't return IAM roles, ValidatePolicy is silent on `s3:*`). So when
a tool or AWS API is added or changed, do one live smoke run too
([../README.md](../README.md)), then tear the fixtures down the same day.

## Writing a scenario

One YAML file per scenario; the file name is its `id`. See
[sandbox-baseline.yaml](sandbox-baseline.yaml) for a full example.

```yaml
version: 1
id: my-scenario
description: What this scenario tests.
account_id: "111122223333"   # always AWS's documentation account: this repo is public
agents: [cost, iam]          # which agents run
context_dir: context         # docs/constraints folder, relative to the repo root

resources:                   # ARN -> tags. Every ARN here "exists".
  arn:aws:ec2:eu-west-1:111122223333:volume/vol-0123:
    {Name: data-1, environment: sandbox, iac_repo: aws-optimization-agent, iac_stack: terraform/sandbox, eval_case: my-case}

cases:                       # the answer key; each id must tag exactly the resources it means
  - {id: my-case, agent: cost, expect: proposal, why: "..."}

tools:                       # what each tool returns
  get_unattached_ebs: {...}            # same output whatever the arguments
  get_role_permissions:
    by_arg:                            # keyed by role_arn; unknown ARN = NoSuchEntity error
      arn:aws:iam::111122223333:role/x: {...}
```

Rules the loader enforces:

- Tool outputs must not mention `eval_case`: the live tools strip it, and it would
  give the answer away.
- Every case has a resource tagged with it, and every tagged resource has a case.
- Only real tool names; a typo fails before any money is spent.

Times: write `{{now}}`, `{{now-14d}}` or `{{now-6h}}`. They're filled in when the
replay runs, so the data always looks current (validation rejects evidence dated
in the future, and the agent knows today's date).

The easiest way to get the shapes right is to copy a real tool output and edit
it: replace IDs and the account ID with fake ones, and leave out anything from the
real account.
