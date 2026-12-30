# AWS Optimization Agent

A multi-agent system that analyzes one AWS account (region `eu-west-1`) and
proposes **cost**, **least-privilege IAM** and **latency** improvements, delivered
only as Terraform pull requests. A GitHub Actions pipeline checks each PR, and a
human approves it before anything is applied.

For a file-by-file guide, see [docs/FILES.md](docs/FILES.md).

## Safety model, in one paragraph

The agents only ever **read** AWS, under a read-only IAM role. The only thing they
write is a PR on an `optimizer/*` branch. Only the CI pipeline applies Terraform,
using its own role, after a human merges. Conflicts between agents are settled by
a plain-Python rule engine, never by a model, and anything unclear is escalated to
a human.

## Status

| Milestone | State |
| --- | --- |
| M0 Scaffold (config, logging, LLM wrapper with caching + usage tracking) | done |
| M1 Bootstrap infra (`terraform/infra/`): state bucket, OIDC, 4 roles, boundaries, CloudTrail, alerts | done (applied 2026-11-25) |
| M2 Terraform PR + apply pipeline (`.github/`, `ci/`, `terraform/sandbox/`) | done (first CI apply 2026-11-25, PR #2) |
| M3 `aws-insights` cost tools + Cost agent, shadow mode | done (2026-11-25, PR #4) |
| M4 Sandbox fixtures (`terraform/sandbox/fixtures.tf`) + eval (`app/evals/`, `optimizer eval`) | done (2026-11-26, PRs #5, #6); first full eval 2026-12-01: precision 100%, recall 67% (fixture fix in PR #10) |
| M5 IaC synthesizer + `optimizer pr` (GitHub App, GitHub + Terraform MCP servers) | done (2026-12-01; first agent PR #8, applied) |
| M6 IAM agent (parallel with Cost), IAM tools, IAM eval cases | done (2026-12-02: live eval 100% precision and recall; IAM cases overbroad-role hit, dr-role correctly skipped) |
| Replay eval: agents on recorded AWS data, no AWS (`optimizer eval --replay`) | done (2026-12-02, PR #15: 8/8 cases, $0.09) |
| M7 Conflicts, rules R1–R8, human gate (`interrupt()`), SQLite checkpointer, `optimizer resume` | done (2026-12-02, PR #16) |
| M8 Latency agent, latency tools, Lambda rightsizing (cost), R6/R7 replay case, sandbox Lambda | done (2026-12-02, PR #17; live check: cold-start metric filter and latency tools verified on the sandbox Lambda) |
| M9 Scheduled shadow run (OIDC), sealed results, `report`, `audit-writes` | done (2026-12-02, PR #18; first scheduled run passed) |
| Monitoring: Grafana + Postgres + Tempo (local), timings, traces, P99 per service | done (2026-12-02, PR #19) |
| Decision memory: ledger + rule R0 (don't re-propose what you already decided) | done (2026-12-02, PR #20) |

## Setup

Prerequisites (already installed on the dev machine): Python 3.12, [uv](https://docs.astral.sh/uv/), Docker (runs the GitHub and Terraform MCP servers),
Terraform, AWS CLI v2, tflint, checkov, gh.

The Python project is in `app/`. **Run every `uv` command in this file from there**;
`config.yaml`, `runs/` and `out/` are in it too.

```bash
cd app
uv sync                                  # create .venv and install dependencies
uv run pytest                            # offline tests, no key or account needed
uv run optimizer smoke                   # 2 Haiku calls; costs well under $0.01
```

### Environment variables

This repo is public, so nothing account-specific is committed. Set these in your
shell instead:

| Variable | What | Secret? |
| --- | --- | --- |
| `ANTHROPIC_API_KEY` | Anthropic API key (Console, project workspace with a spend limit) | Yes |
| `OPTIMIZER_AWS_ACCOUNT_ID` | 12-digit AWS account ID the optimizer is allowed to analyze | No, but kept out of the repo |
| `OPTIMIZER_GITHUB_APP_ID`, `OPTIMIZER_GITHUB_APP_INSTALLATION_ID` | GitHub App that opens PRs ([docs/setup/github-app.md](docs/setup/github-app.md)); its private key is a file, `~/.config/aws-optimizer/github-app.pem` | IDs no, key yes |

The recommended place is a file outside the repo, readable only by you, loaded
from `~/.zshrc`:

```bash
# ~/.config/aws-optimizer/anthropic.env   (chmod 600)
export ANTHROPIC_API_KEY=sk-ant-...
export OPTIMIZER_AWS_ACCOUNT_ID=123456789012

# ~/.zshrc
[ -f ~/.config/aws-optimizer/anthropic.env ] && source ~/.config/aws-optimizer/anthropic.env
```

`.env` is git-ignored as a safety net, but don't rely on it. `config.yaml` refuses
to load if someone adds an `account_id` to it.

### What `smoke` should print

```text
call 1: answer='250'  cache_wr=12342  cache_rd=0      uncached_in=68
call 2: answer='250'  cache_wr=0      cache_rd=12342  uncached_in=68
```

Call 1 writes the prompt cache and call 2 reads it. If call 2 shows `cache_rd=0`,
the cached prefix changed between the two calls (see "Prompt caching" below).

## Running the Cost agent (shadow mode)

```bash
aws sso login --profile AdministratorAccess-$OPTIMIZER_AWS_ACCOUNT_ID   # the agent role is assumed from it
AWS_PROFILE=agent-dev uv run optimizer run
```

It refuses to start unless AWS says it is `optimizer-agent-read` in your account, so it
can't accidentally run with admin rights. Nothing is changed in AWS and no PRs are opened.
Results go to `out/<run_id>/`:

| File | Contents |
| --- | --- |
| `summary.md` | human-readable proposals, unmanaged findings, rejections, token usage |
| `proposals.json` | validated proposals for Terraform-managed resources |
| `unmanaged.json` | findings on resources without IaC tags (never turned into PRs) |
| `rejected.json` | what the model proposed that failed validation, and why |

Every event also goes to `runs/<run_id>.jsonl`.

How a run flows:

```text
load_context   tags (tag:GetResources) -> service -> app/context/<service>/constraints.yaml + docs
cost_agent     Sonnet + aws-insights cost tools (MCP subprocess), ends with submit_proposals
validate       schema -> evidence dates -> protected/do_not_touch -> exists in AWS -> IaC tags
write_output   out/<run_id>/
```

The model never decides `service`, `iac_path` or plan addresses: those come from the
resource's real tags (and, in M5, from the Terraform code). See [app/context/README.md](app/context/README.md)
for the tags every stack must set.

### Cost tools (`aws-insights`)

| Tool | What it returns |
| --- | --- |
| `get_cost_by_service(days)` | Cost Explorer spend per service (cached 6 h: every request is billed $0.01) |
| `get_idle_ec2(days)` | running instances with avg CPU < 5 %, peak hourly CPU < 20 %, network < 5 MB/day, with ≥ 24 h of data (newer instances are listed as `too_new_to_judge`) |
| `get_unattached_ebs()` | volumes in state `available`, with size, age and monthly cost |
| `get_rightsizing_recommendations()` | Compute Optimizer over/under-provisioned instances |
| `get_storage_class_candidates(bucket)` | buckets with ≥ 1 GB STANDARD and no transition rule. `bucket` is optional (all buckets), because untagged buckets don't show up in tag lookups |

Every result includes its time `window` and a `data_timestamp`. Prices come from the AWS
Pricing API (cached a week); when a price can't be found it's reported as unknown, never guessed.

## Decision memory (rule R0)

Once you've decided something, the agents shouldn't ask again. Example: the Cost and
Latency agents conflict on a Lambda, you pick the cost change; next week the Latency
agent must not propose its memory increase again.

- **The ledger** is one JSON object in S3 (`terraform/infra/ledger.tf`). Nobody types it: `optimizer
  ledger sync` compiles it from your gate answers (the `human_decision` events) and the
  agent PRs' outcomes on GitHub, and runs on its own after every `run`, `resume` and
  `fetch-runs`.
- **Rule R0** (before R1) drops a proposal for the same resource and `change_kind` (a fixed
  list: delete, stop, resize_down, resize_up, narrow_permissions, storage_class, other) that
  you rejected in the last 90 days, snoozed in the last 7, or that's in an open PR. It comes
  back early if the evidence moved a lot (saving 2x, or P99 30% worse), with a "decided
  before" note in the brief. Tune it in `config.yaml` under `ledger`.
- **Agents see it too**, as "Recent decisions" in their context, so they don't spend tokens
  re-proposing. R0 is the guarantee; the context just saves money.
- **Why a ledger, not RAG:** this is an exact lookup, and the answer must be the same every
  time. Similarity search is fuzzy, and arbitration here is deterministic code.

**Security.** Only the new `optimizer-ledger-writer` role can write the object (bucket
policy), and only your SSO login can assume it. The agent role gets read access to that one
object; every other object read stays denied. The ledger holds structured fields only (no
model text, no notes) and still reaches the agents as untrusted data. A bad ledger can only
*hide* proposals, never approve or add any; the bucket is versioned, so it can be rolled back.

```bash
uv run optimizer ledger show     # what's remembered right now
uv run optimizer ledger sync     # sync now (normally automatic)
```

## Monitoring

```bash
uv run optimizer monitoring up    # then http://127.0.0.1:3000 (see monitoring/README.md)
```

Local Grafana with four dashboards (overview, agents, latency by service, quality and
safety), fed from the run logs by `optimizer ingest`, which runs on its own after every
run. Every run now also records:

- each tool call (tool, arguments, duration, result size, error) and each model call's
  duration;
- each agent's time to finish, next to its loops and tokens;
- one OpenTelemetry trace per run (run, then nodes, then agents, then model and tool
  calls), stored in the run log and loaded into Tempo, so scheduled CI runs have traces too;
- the P99 of every service with an SLA, measured in code (not by a model), so the latency
  dashboard shows before and after a change.

## Operations (M9)

### The shadow run in CI

[.github/workflows/optimizer-shadow.yml](.github/workflows/optimizer-shadow.yml) runs the
whole graph when you start it by hand (from the Actions tab, or with `gh workflow run`) as
`optimizer-agent-read`, over OIDC. That role trusts only this repo's `optimizer-shadow`
environment, which only `main` can use. It runs with `--no-synth --no-gate`: no Terraform
change, no PR, no AWS write. Escalations stay "pending" for you.

**This repo is public**, so anyone can read the job log and any signed-in GitHub user can
download its artifacts. The run's output therefore never reaches the log:

- the log and job summary get **counts only** (`optimizer ci-summary`);
- everything else (run log, proposals, decisions, console output) is **encrypted** with a
  public key (repo variable `RESULTS_PUBLIC_KEY`) before upload. Only your private key opens
  it, and that key never leaves your machine.

One-time setup:

```bash
uv run optimizer keygen     # private key -> ~/.config/aws-optimizer/results-key.pem (600)
../scripts/github_setup.sh RonnieBoi1996/aws-optimization-agent shadow
```

The `shadow` step creates the environment (main only, no approval: the read-only role can't change anything), sets `AGENT_ROLE_ARN` and
`ANTHROPIC_API_KEY` (from your shell) as environment secrets, and publishes the public key.
Consider a separate Anthropic key with a spend limit for these runs (~$0.15 a run).

Reading the results:

```bash
uv run optimizer fetch-runs     # downloads + decrypts new CI runs into runs/ and out/
```

### The report

```bash
uv run optimizer report --days 30 --github
AWS_PROFILE=view-only uv run optimizer report --days 30 --github --cloudtrail
```

It reports nine metrics: run failure rate; validation failure rate (and invented
ARNs); acceptance per agent; human override rate per rule; estimated vs realized savings
(write realized ones in `runs/realized.yaml`); **write calls by the agent role (must be 0)**;
spend per run; prompt-cache hit ratio per agent; CI failures per step for the agent's PRs.
Replay evals and tests are left out.

### The write audit

```bash
AWS_PROFILE=view-only uv run optimizer audit-writes --days 7
```

The after-the-fact half of the write alert: every CloudTrail event marked `readOnly=false`
made by `optimizer-agent-read`, in eu-west-1 and us-east-1 (where IAM and STS are
recorded). A write that **succeeded** fails the check: treat it as an incident. A **denied**
attempt is shown as a warning. The 4 denied calls on 2026-11-25 at 11:10 UTC were the
deliberate M1 boundary test; `--since 2026-11-26T00:00:00Z` leaves them out.

## Decisions: rules and the human gate (M7)

After validation, every proposal is decided by plain Python ([rules.py](app/src/optimizer/arbitration/rules.py)).
No model decides. First match wins, and the rule ID is logged with every decision:

| Rule | When | Outcome |
| --- | --- | --- |
| R0 Decided | you already rejected / snoozed it, or it's in an agent PR (the decision ledger) | drop |
| R1 Protected | `do_not_touch`, or the optimizer's own roles and alerts | drop |
| R2 Sensitive | touches IAM, or not reversible | ask you |
| R3 Security | two proposals conflict and exactly one weakens security | that one is dropped |
| R4 Availability | would push P99 over the SLA; affects availability of a DR / multi-AZ / min-capacity service | drop |
| R5 Documented risk | the service docs name the resource (cites `doc:line`) | ask you |
| R6 Cost vs latency | a saving: approve if it adds no latency, or within `thresholds`; else | ask you |
| R7 Latency fix | costs money: approve up to `max_latency_fix_monthly_cost_usd`; else | ask you |
| R8 Fallthrough | nothing else matched | ask you |

Conflicts (two proposals on the same resource, or a saving that adds latency next to a
latency fix in the same service) are found first. If both survive the rules, you're asked
"A or B". The cautious readings of the spec are written at the top of `rules.py`.

**"Approve" never means "apply".** An approved proposal gets its Terraform change written,
and with `--no-dry-run` a PR opened. You still review and merge every PR, and the pipeline
still applies only after your approval.

When something is escalated, the run pauses and shows you a brief: Change, Why, What
you give up, Evidence, the rule that escalated it, and a priority-based recommendation
(security > availability > cost ≥ latency). You answer approve / don't / snooze (or A /
B / neither for a pair), plus an optional note.

```bash
AWS_PROFILE=agent-dev uv run optimizer run                 # asks you about each escalation
AWS_PROFILE=agent-dev uv run optimizer run --no-dry-run    # ...and opens PRs for what's approved
AWS_PROFILE=agent-dev uv run optimizer resume --run-id <id> # answer what's still waiting
uv run optimizer eval --replay --gate                       # try the gate on recorded data, no AWS
```

Press `q` (or close the terminal) to stop: the run is saved in `runs/checkpoints.sqlite`
and `optimizer resume` continues where you left off, without re-running the agents. Runs
without a terminal (cron, CI) pause instead of waiting for input. `--no-gate` and evals
leave escalations "pending" and synthesize only what the rules approved.

Every answer is logged (`human_decision` in `runs/<run_id>.jsonl`) with the rule, its
recommendation and whether you overrode it. Overrides per rule are how the rules and
thresholds get tuned. `out/<run_id>/decisions.json` and the summary's Decisions table
show the outcome for each proposal.

The brief is built by code from the proposal's own fields, not written by a model, so it
shows exactly what the rule engine saw and nothing added.

## The Latency agent (M8)

A third agent, in parallel with Cost and IAM. It judges every service that has a
`sla_p99_ms` in its `constraints.yaml`, finds the cause when P99 is near or over the SLA,
and proposes a fix with its cost. Its tools (`app/src/optimizer/agents/latency/tools.py`):

| Tool | Reads |
| --- | --- |
| `get_p99_by_service` | CloudWatch P99 for every Lambda and ALB tagged with the service |
| `get_lambda_cold_starts` | invocations, duration, cold starts, and the monthly cost now and with more memory (Pricing API) |
| `get_rds_top_waits` | Performance Insights DB load by wait event (never by SQL text: it can hold data) |

**Cold starts without reading logs:** Lambda has no cold-start metric, and the agent role
is denied Logs Insights on purpose (it reads log contents). So a function's own Terraform
adds a log metric filter that turns each cold start's init time into a metric, and the agent
reads only that metric. [terraform/sandbox/latency.tf](terraform/sandbox/latency.tf) is the example to copy.

The Cost agent also got `get_lambda_rightsizing` (Compute Optimizer). Less memory saves
money but makes a function slower, so it reports the projected P99 increase. That's what
rule R6 weighs against the SLA headroom. A latency fix that costs money goes through R7
(approved up to `max_latency_fix_monthly_cost_usd`, $20).

Proven in the replay scenario [app/evals/replay/latency.yaml](app/evals/replay/latency.yaml):

- a cold-start fix (128 to 512 MB, +$0.60/month) is approved by R7;
- a Lambda memory saving that adds 9 ms against 1,100 ms of headroom is approved by R6;
- a function that's mostly cold but far inside its SLA is left alone.

Cases can now say which rule must decide them (`expect_rule`, `expect_outcome`); a hit
decided by the wrong rule fails the eval. The live sandbox has one Lambda
(`sandbox-api-handler`, free tier) so the tools are checked against real AWS too.

## The IAM agent (M6)

Runs in parallel with the Cost agent (`config.yaml` `agents: [cost, iam]`), with its own
`aws-insights-iam` server:

| Tool | What it returns |
| --- | --- |
| `list_roles_summary()` | every role except AWS service-linked and SSO roles: last used, policies, admin-like AWS policies, boundary, trusted principals, IaC tags; the optimizer's own roles marked `protected` |
| `get_role_permissions(role_arn)` | inline + customer-managed policy documents with **breadth findings** (wildcard actions/resources, NotAction, PassRole on any role), computed in code |
| `get_policy_validation(policy_json)` | IAM Access Analyzer ValidatePolicy + the same breadth check; the agent validates any narrower policy it proposes |
| `get_unused_permissions(role_arn)` | Access Analyzer unused-access findings. **Off by default** (billed per role per month): `features.access_analyzer_unused_access` |

Why a breadth check in code: ValidatePolicy reports nothing for `s3:*` on `*` (tested), so
"over-broad" would otherwise rest on the model's impression.

- **IAM tags come from IAM**, because the tagging API doesn't return IAM roles. So IAM roles
  get their `service` and IaC tags like everything else.
- **Protected in code:** the optimizer's roles (`/optimizer/`) and AWS-managed identities
  (`/aws-service-role/`, `/aws-reserved/`).
- **What an IAM PR may change:** only the content of an existing `aws_iam_role_policy` /
  `aws_iam_policy`. Trust policies, boundaries and paths must stay byte-identical; no new
  IAM resources. All IAM proposals are escalated to a human by rule R2 (M7).
- **Cost:** CloudTrail marks every call the tools make as `readOnly=true` (checked for
  ValidatePolicy), so they don't trip the write alert.

## Evaluating the agents

**Replay eval (the default way to test the agents):** the real agents and model run on
recorded AWS data in [app/evals/replay/](app/evals/replay/README.md). No AWS, no waiting for
metrics, identical inputs every run, about $0.10 per scenario:

```bash
uv run optimizer eval --replay              # all scenarios
uv run optimizer eval --replay --repeat 3   # check the answers are stable
```

**Live sandbox eval (smoke test against real AWS):** use it when a tool or AWS API
changes, since replay can't catch AWS behaving differently from what was recorded.
Deploy the fixtures, run once, destroy the same day.

`terraform/sandbox/` seeds known cases: for the Cost agent an unattached volume, an oversized
instance, a `do_not_touch` volume and an instance a post-mortem says not to downsize;
for the IAM agent an over-broad role and a disaster-recovery role that must not be trimmed. `optimizer eval` scores a run against them:

```bash
AWS_PROFILE=agent-dev uv run optimizer eval --run     # run, then score (precision / recall)
../scripts/sandbox_destroy.sh                         # tear the fixtures down
```

Details: [app/evals/README.md](app/evals/README.md) and [terraform/sandbox/README.md](terraform/sandbox/README.md).

## Terraform changes and PRs (M5)

Every `optimizer run` also writes, for each managed proposal, the Terraform change that
would implement it. **Nothing is pushed.**

```text
out/<run_id>/changes/<proposal_id>/
  change.diff          the edit, after terraform fmt
  manifest.json        the kind of change and what the plan may touch (CI enforces both)
  pr_title.txt, pr_description.md
  result.json          status (ok / gave_up / manual / refused / failed), checks log
```

How a change is made (`app/src/optimizer/delivery/`):

1. **Where:** the resource's `iac_repo` / `iac_stack` tags pick the repo and stack, but only
   stacks allowed in `config.yaml` `github.targets`. In this repo only `terraform/sandbox/` is ever
   editable, whatever the config says (`paths.py`): `terraform/infra/`, `.github/` and `ci/` define
   the optimizer's own identity and checks.
2. **What:** Sonnet reads the stack's `.tf` files, looks up provider docs through the
   Terraform MCP server when unsure, and submits exact search-and-replace edits plus the
   one plan address it expects to change.
3. **Allowed edits (code, `edit_guard.py`):** only the kinds of edit listed in `config.yaml`
   `terraform_edits` pass: resize, delete, snapshot before delete, narrow an IAM policy, S3
   storage class. Terraform doesn't run on anything else. A change that doesn't fit is marked
   "needs a manual change" in `summary.md`. CI checks this again on the PR.
4. **More checks (code, `checks.py`):** edits stay inside the stack, `.tf` only; exactly one plan
   address, and it exists in the code; no IAM; a volume that needs a snapshot can only be
   deleted once `final_snapshot = true` is already applied (otherwise the change is "step 1:
   set it"); `terraform fmt` + `validate`. Failures go back to the model to fix.

To open one as a real PR, after reading its `pr_description.md`:

```bash
uv run optimizer pr --run-id <run_id> --proposal <proposal_id>
```

No model is involved: it re-applies the edits on a fresh clone of `main`, re-runs every
check, then makes three GitHub calls (branch, one commit with the `.tf` files and the
manifest, PR) through the official GitHub MCP server, as the GitHub App
([docs/setup/github-app.md](docs/setup/github-app.md)). The account ID is masked in everything sent to
GitHub. Only approved proposals have a change to open (by a rule or by you; see M7 above).

## Layout

```text
app/                      the Python project: run every `uv` command from here
  config.yaml             models, thresholds, guardrails, pricing (edit this, not code)
  src/optimizer/          one folder per pipeline stage:
    cli/                  `optimizer` command: run_cmds (run, resume, pr), eval_cmds, ops_cmds
    core/                 config.py (loads + validates config.yaml), schemas.py (pydantic),
                          llm.py (Anthropic wrapper: prompt layout, caching, usage, token budget)
    agent_orchestration/  graph.py (LangGraph workflow), run.py (run / resume / checkpoint),
                          context.py (tags -> service -> constraints + docs), output.py
    agents/               loop.py (the tool-use loop every agent runs), and one folder per agent:
      cost/, iam/, latency/   agent.py (prompt + settings), tools.py (AWS queries),
                              server.py (its own aws-insights MCP server)
    aws/                  session.py (refuses to run as anything but optimizer-agent-read),
                          pricing.py, cache.py
    safety/               scrub.py (secrets + <untrusted_data>), protection.py (own identity +
                          do_not_touch, rule R1), validate.py (schema, evidence, existence)
    arbitration/          conflicts.py, rules.py (R0-R8), gate.py (human gate), ledger.py (decision memory)
    delivery/             synthesis/ (Terraform edit + checks), github/ (App auth, publisher), render.py
    evaluation/           live.py (`optimizer eval`, scores against evals/live/cases.yaml), replay.py
    observability/        logs.py (console + runs/<run_id>.jsonl), tracing.py, monitoring.py, report.py
    ops/                  audit.py (CloudTrail write audit), seal.py (encrypted CI results), smoke.py
  tests/                  pytest, fully offline; tests/<area>/ mirrors src/optimizer/<area>/
                          (tests/pipeline/ covers agent_orchestration/), shared doubles in tests/fakes.py
  context/                per-service constraints.yaml + docs (see app/context/README.md)
  evals/                  live/cases.yaml (sandbox ground truth), replay/*.yaml (recorded scenarios)
  monitoring/             local Grafana + Postgres + Tempo; dashboards as code in grafana/generate.py
  runs/, out/, .cache/    run logs, dry-run outputs, API cache (git-ignored)
terraform/
  infra/                  bootstrap stack, applied by hand with admin (see terraform/infra/README.md)
  sandbox/                test fixtures for the agents; applied by CI (tagged environment=sandbox)
ci/                       pipeline scripts: stack detection, edit guard, plan summary, scope guard,
                          PR comment, masking (kept at ci/*.py: PRs run them from a trusted checkout of main)
.github/workflows/        terraform-pr.yml (checks + plan + comment), terraform-apply.yml, optimizer-shadow.yml
docs/                     HANDOFF.md, FILES.md, setup/ (GitHub App, repository settings)
scripts/github_setup.sh   repo settings, environment, secrets, rulesets (docs/setup/github-setup.md)
scripts/sandbox_destroy.sh  destroy the sandbox stack (you run it, with admin SSO)
.optimizer/manifests/     what each agent PR may change
.tflint.hcl               tflint config shared by both stacks (AWS ruleset)
```

The Terraform state keys are still `infra/terraform.tfstate` and `sandbox/terraform.tfstate`,
without the `terraform/` folder.

## Key design decisions (M0)

**Model roles, not model names.** Code asks for `fast` (Haiku 5.5: data gathering and
summarizing) or `smart` (Sonnet 5.5: reasoning, Terraform, briefs). The mapping lives in
`config.yaml`.

**Prompt caching.** Caching only works when the start of the prompt is byte-for-byte
identical between calls, so `llm.py` always builds requests in this order:

1. tools + system prompt → **cache breakpoint 1** (identical for every run of an agent)
2. the service's `constraints.yaml` + docs → **cache breakpoint 2** (identical per service)
3. the task, which carries the run ID, dates and anything else that changes → never cached
4. in agent loops, a **breakpoint 3** on the newest turn, so earlier turns are read from cache

Never put timestamps, run IDs or dates in a system prompt or tool description:
that silently turns caching off. `app/tests/core/test_llm.py` checks that the prefix stays
byte-identical. The API allows at most 4 breakpoints, and the minimum cacheable
prefix is 512 tokens on Haiku 5.5 and Sonnet 5.5.

**Usage and budget.** Every call records input, cache-write, cache-read and output
tokens per agent. `UsageTracker.summary_table()` prints these plus the hit ratio and
an estimated cost; prices are in `config.yaml`. Before each call the wrapper checks
`guardrails.run_token_budget`. Once it's exhausted, the run stops with a clear
`BudgetExceeded` message, never halfway through a call.

**Refusal fallback.** Sonnet calls set `fallbacks="default"` (beta
`server-side-fallback-2026-07-01`). If the model declines a request for policy reasons,
the API retries it on a fallback model inside the same call. Turn this off per model with
`refusal_fallback: false`.

**Untrusted data.** All AWS data, tags, repo files and docs go through `scrub()` (which
redacts AWS keys, tokens, passwords, PEM keys and URL credentials) and are wrapped in
`<untrusted_data>` tags before they reach a prompt. Every `runs/*.jsonl` event is
scrubbed too.

## Planned integrations

- **Terraform MCP server** (HashiCorp, official): gives the model live Terraform
  Registry docs for providers and modules, so it checks real resource arguments
  instead of guessing (rule 9). It will be wired into the agents that write
  Terraform (the IaC synthesizer, M5) and read-only, like every other agent tool.
- **GitHub MCP server** (official): used only by the IaC synthesizer node, to open PRs.
