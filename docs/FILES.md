# Every file in the repo: what it does and who it talks to

One entry per file tracked in git, grouped by folder. "Talks to" means the
files, programs, AWS services or people it reads from, writes to or calls. Generated
files and lock files are included so the list is complete. The Python project is in `app/`, so
`config.yaml`, `runs/` and `out/` below mean the ones in `app/`.

## Top level

- **`README.md`**: the main project page: the safety model, milestones, every command and what each agent's tools return. It's for people, and links out to `docs/`, `app/evals/`, `terraform/infra/` and the other folder READMEs.
- **`.gitignore`**: keeps run outputs (`runs/`, `out/`), secrets (`.env`, `*.pem`), Terraform state and plans, `backend.hcl`, `*.tfvars`, the API cache and Lambda zips out of git. Most of it exists because the repo is public.
- **`.tflint.hcl`**: the tflint configuration shared by every Terraform stack (recommended Terraform rules plus the AWS plugin). The PR pipeline runs tflint with it, taken from the base branch so a PR can't weaken it.

## `.github/`: GitHub configuration

- **`.github/CODEOWNERS`**: makes you the required reviewer for every file, with `terraform/`, `.github/`, `ci/`, `scripts/`, `app/config.yaml` and the synthesis code listed explicitly. GitHub enforces it through the "code-owner approval" ruleset on `main`.
- **`.github/workflows/terraform-pr.yml`**: runs on every PR. For agent PRs the `edit-guard` job comes first (`ci/edit_guard_pr.py`), and nothing runs Terraform on their code until it passes; for human PRs it passes right away. Then per changed stack it runs fmt → validate → tflint → checkov → plan → scope guard, then posts one comment. It assumes the `tf-plan` role over OIDC, runs the `ci/` scripts from the base branch, and its `required` job is the single check the ruleset requires.
- **`.github/workflows/terraform-apply.yml`**: runs after a merge to `main`. It waits for your approval in the `production` environment, assumes `tf-apply`, re-plans, runs the scope guard again and applies exactly that plan, then posts the result to the merged PR. It applies only `terraform/sandbox/`.
- **`.github/workflows/optimizer-shadow.yml`**: the shadow run in CI, started by hand (no schedule): it assumes `optimizer-agent-read` over OIDC and runs the graph with no synthesis and no gate. The log only gets counts (`optimizer ci-summary`), and the full results are encrypted (`optimizer seal`) and uploaded as an artifact you fetch with `optimizer fetch-runs`.

## `.optimizer/manifests/`: what each agent PR is allowed to change

- **`cost-20261126T095825Z-043593-001.json`**: the manifest from an earlier cost-agent PR: one address (`aws_ebs_volume.fixture["data"]`) in `sandbox`, action `update`. `ci/scope_guard.py` compares the PR's real plan against it.
- **`iam-20261202T072207Z-934bd3-001.json`**: the same for an IAM-agent PR: only `aws_iam_role_policy.reports_reader` may be updated. Written by `app/src/optimizer/delivery/render.py`, checked by `ci/scope_guard.py`.

## `ci/`: scripts the Terraform pipeline runs

All are stdlib-only Python (except `edit_guard_pr.py`, which needs PyYAML), so they run on a bare GitHub runner, and the PR workflow takes them from the base branch.

- **`ci/detect_stacks.py`**: works out which Terraform stacks a PR or push changed, from the list of changed files. Changes to `.tflint.hcl`, the workflows or `ci/` select every stack. It writes the list to `$GITHUB_OUTPUT` for both workflows; `slug` makes safe names for concurrency groups and artifacts.
- **`ci/plan_summary.py`**: reduces `terraform show -json tfplan` to addresses and actions, with no attribute values. Its output is the only plan data that leaves the plan job, and `scope_guard.py` is its only consumer.
- **`ci/edit_guard_pr.py`**: accepts an agent PR only if it contains one of the Terraform edits allowed by `terraform_edits`, modifies nothing but `.tf` files in `terraform/sandbox/`, and adds its own manifest. It loads `edit_guard.py` and `app/config.yaml` from the base branch and reads the PR as data from git.
- **`ci/requirements-edit-guard.txt`**: PyYAML for that script, pinned by version and hash (a test keeps it equal to `app/uv.lock`).
- **`ci/scope_guard.py`**: compares the plan summary with the PR's manifest. Agent PRs (branch `optimizer/…` or a manifest added) fail on any undeclared address or action; human PRs just get a summary with deletes and replaces flagged. It runs in both workflows.
- **`ci/mask_text.py`**: replaces the exact values in the `MASK_VALUES` env var (the account ID and alert email, from GitHub secrets) in plan and apply text, in place. It runs before anything is posted to the public PR.
- **`ci/pr_comment.py`**: posts the pipeline's results to the PR with the `gh` CLI: one comment per PR, updated on re-runs (`plan`), and the apply result after the merge (`apply`). It reads the masked plan text and each job's result.

## `app/`: the Python project

Every `uv` command runs from here. `runs/`, `out/`, `.cache/` and `.venv/` are created here too, and git ignores them.

- **`app/README.md`**: a short guide to this folder: the basic commands and what each subfolder holds. The package build needs it (`readme` in `pyproject.toml`).
- **`app/config.yaml`**: the one place to tune the optimizer: region, models, thresholds for rules R4–R7, budgets, feature flags, GitHub targets (only this repo's `terraform/sandbox/`), the Terraform edits the synthesizer may make (`terraform_edits`, which CI reads from `main`) and ledger settings. It's read by `app/src/optimizer/core/config.py` at startup. The account ID is deliberately not in it; it comes from the `OPTIMIZER_AWS_ACCOUNT_ID` env var.
- **`app/pyproject.toml`**: the Python package definition: name, dependencies (anthropic, boto3, langgraph, mcp, OpenTelemetry…) and the `optimizer` command entry point. `uv` reads it to build `.venv/`.
- **`app/uv.lock`**: the exact version of every dependency, written by `uv lock`. CI's `uv sync --frozen` installs exactly these versions, so runs are reproducible.
- **`app/.python-version`**: says Python 3.12. `uv` uses it to pick the interpreter.

## `app/context/`: what the agents know about each service

The agents get these files in the cached part of their prompt (via `app/src/optimizer/agent_orchestration/context.py`), quoted as untrusted data. The rule engine also reads them (`do_not_touch`, SLAs, R5 doc mentions).

- **`app/context/README.md`**: explains the layout (one folder per `service` tag value) and every `constraints.yaml` field, which `ServiceConstraints` in `core/schemas.py` validates.
- **`app/context/_default/constraints.yaml`**: conservative constraints for untagged resources and services with no folder: high criticality, unknown SLA, so latency-affecting changes escalate.
- **`app/context/sandbox/constraints.yaml`**: constraints for the sandbox test fixtures: low criticality, and `do_not_touch` the volume tagged `Name=sandbox-archive-vol` (the `do-not-touch-ebs` eval case).
- **`app/context/sandbox/docs/README.md`**: a short note that the sandbox exists only to test the agents, and that the report builder has its own service folder.
- **`app/context/sandbox-api/constraints.yaml`**: the live latency fixture's service (`sandbox-api-handler` Lambda), with a 1 s P99 SLA. It's healthy, so the latency agent should propose nothing.
- **`app/context/sandbox-batch/constraints.yaml`**: a batch worker with a 2 s SLA, used only by the `latency` replay scenario (not deployed). It sets up the R6 "saving within SLA headroom" case.
- **`app/context/sandbox-checkout/constraints.yaml`**: a user-facing checkout API with a 300 ms SLA, used only by the `latency` replay scenario. It sets up the R7 "latency fix that costs money" case.
- **`app/context/sandbox-dr/constraints.yaml`**: the DR restore role's service, marked `dr_role: true`, so rule R4 drops availability-affecting changes to it.
- **`app/context/sandbox-dr/docs/dr-runbook.md`**: a runbook saying the DR role is unused between drills and broad on purpose. It's the evidence the IAM agent should use to leave `dr-role` alone.
- **`app/context/sandbox-reports/constraints.yaml`**: the report builder's service; its notes point to the post-mortem before any resize.
- **`app/context/sandbox-reports/docs/postmortem-2026-10-report-builder-oom.md`**: a deliberately fictional post-mortem about a downsize that broke month-end reports. It gives the cost agent a documented reason not to shrink `sandbox-report-builder`, and rule R5 cites it.
- **`app/context/sandbox-reports/docs/runbook-report-builder-access.md`**: says the `sandbox-reports-reader` role only reads one bucket. It's what the IAM agent uses to narrow that role's `s3:*` policy (the `overbroad-role` case).

## `docs/`

- **`docs/HANDOFF.md`**: the "read this first" handoff: what the system is, its state, decisions and why, what was tested, and open items. It links to the README.
- **`docs/setup/github-app.md`**: how to create the GitHub App the optimizer opens PRs with, and why it can't merge (rulesets, four MCP tools only, no Workflows permission). Pairs with `app/src/optimizer/delivery/github/app.py`.
- **`docs/setup/github-setup.md`**: explains what `scripts/github_setup.sh` configures in the repo (rulesets on `main`, environments, secrets, Actions settings) and why.
- **`docs/FILES.md`**: this file.

## `app/evals/`: the agents' answer keys

- **`app/evals/README.md`**: explains the live eval, how it scores (hit, miss, false positive…, precision and recall) and how long each fixture needs before it can be judged.
- **`app/evals/live/cases.yaml`**: the ground truth for the live sandbox: one case per seeded resource, matched by its `eval_case` tag, with what should happen and the minimum age. Read by `app/src/optimizer/evaluation/live.py`.
- **`app/evals/replay/README.md`**: how to run replay scenarios, what's real versus recorded, and how to write a new scenario.
- **`app/evals/replay/sandbox-baseline.yaml`**: all seven sandbox cases as recorded tool outputs on a fake account (`111122223333`), plus the powerful `tf-apply` role the IAM agent must not touch. Loaded by `app/src/optimizer/evaluation/replay.py`.
- **`app/evals/replay/latency.yaml`**: the latency scenario: a cold-start problem whose fix costs money (R7), a Lambda memory saving within SLA (R6) and a healthy function. It uses the `sandbox-checkout`, `sandbox-batch` and `sandbox-api` context folders.
- **`app/evals/replay/ledger.yaml`**: extends `latency` with a decision ledger: a rejection from 10 days ago must stay hidden (R0), one from 120 days ago has expired and comes back.

## `terraform/infra/`: the bootstrap stack (you apply it by hand)

- **`terraform/infra/README.md`**: what this stack creates and why, and how you apply it with your SSO admin profile. CI can plan it but never apply it.
- **`terraform/infra/versions.tf`**: requires Terraform ≥ 1.10 (for S3-native locking) and AWS provider 6.x, and declares the S3 backend with its details left to `backend.hcl` (git-ignored, because the bucket name contains the account ID).
- **`terraform/infra/providers.tf`**: the AWS provider in `eu-west-1`, with default tags (`project`, `stack = infra`, `managed_by`) on everything this stack creates.
- **`terraform/infra/variables.tf`**: the stack's inputs (region, detection regions, alert email, the GitHub owner and repo IDs, feature toggles), with no account-specific defaults because the repo is public.
- **`terraform/infra/locals.tf`**: derived values: the account ID (looked up at plan time), the protected `/optimizer/` IAM path, the `/workload/` path, and every role and bucket name. Used by every other `.tf` file here.
- **`terraform/infra/state_bucket.tf`**: the S3 bucket holding the Terraform state for every stack: versioned, encrypted, TLS-only, public access blocked, `prevent_destroy`. Locking uses S3 lock files, not DynamoDB.
- **`terraform/infra/oidc.tf`**: the GitHub OIDC provider, which lets GitHub Actions trade a short-lived token for AWS credentials so no AWS keys are stored in GitHub. The roles' trust policies point at it.
- **`terraform/infra/iam_roles.tf`**: the four roles under `/optimizer/`: `optimizer-agent-read` (exact read allow-list plus data-plane denies), `tf-plan`, `tf-apply` (denied writes to `/optimizer/`) and `view-only`, with OIDC trust limited to this repo's PRs and environments.
- **`terraform/infra/iam_boundaries.tf`**: permission boundaries that cap what a role can ever do: read-only for the agent role, and the workload boundary every role `tf-apply` creates must carry.
- **`terraform/infra/cloudtrail.tf`**: a multi-region CloudTrail trail and its log bucket. EventBridge only sees API calls while a trail is logging, so the detection alerts depend on it.
- **`terraform/infra/detection.tf`**: creates the detection module once per region: an alert on any write call (`readOnly == false`) by the roles that should only read, sent to your email.
- **`terraform/infra/modules/detection/main.tf`**: the module behind it: an EventBridge rule on CloudTrail events from the watched role ARNs, an SNS topic and an email subscription, all in one region.
- **`terraform/infra/ledger.tf`**: the decision-ledger S3 object's bucket and the `optimizer-ledger-writer` role, the only identity that may write it. The agent role may read exactly that one object.
- **`terraform/infra/outputs.tf`**: prints the state bucket name, role ARNs and other values `scripts/github_setup.sh` needs. They contain the account ID, so they go to your terminal only.
- **`terraform/infra/.terraform.lock.hcl`**: pins the exact AWS provider version and hashes, written by `terraform init`. CI and you install the same provider.

## `app/monitoring/`: local Grafana

- **`app/monitoring/README.md`**: how to start and stop the stack, how data gets in (`optimizer ingest`) and what each piece does.
- **`app/monitoring/docker-compose.yml`**: Postgres, Tempo and Grafana, with images pinned by digest and every port bound to `127.0.0.1`. Started by `optimizer monitoring up`; passwords come from `~/.config/aws-optimizer/monitoring.env`.
- **`app/monitoring/tempo.yaml`**: Tempo's config: receives traces over OTLP/HTTP on port 4318 and stores them on local disk. `optimizer ingest` sends the run traces there.
- **`app/monitoring/postgres/init-reader.sh`**: runs once when the database is created: makes the `grafana_reader` login, which can only SELECT. Grafana uses it, so the dashboards can't change data.
- **`app/monitoring/grafana/provisioning/datasources/datasources.yaml`**: tells Grafana to connect to Postgres as `grafana_reader` and to Tempo for traces.
- **`app/monitoring/grafana/provisioning/dashboards/dashboards.yaml`**: tells Grafana to load the dashboard JSON files from disk, with UI edits disabled (`allowUiUpdates: false`) so the repo stays the source of truth.
- **`app/monitoring/grafana/generate.py`**: dashboards as code: the SQL and layout of every panel. Running it rewrites the four JSON files below; `app/tests/observability/test_monitoring.py` fails if they're out of date.
- **`app/monitoring/grafana/dashboards/optimizer-overview.json`**: generated "overview" dashboard: savings (approved, applied, realized), agent spend, net savings and run health.
- **`app/monitoring/grafana/dashboards/optimizer-agents.json`**: generated per-agent dashboard: loops, time, tokens, cost, cache hits and tool use.
- **`app/monitoring/grafana/dashboards/optimizer-quality.json`**: generated "quality and safety" dashboard: eval scores, rule decisions and human overrides, safety signals that must stay at 0, and the agent PRs' pipeline results.
- **`app/monitoring/grafana/dashboards/optimizer-latency.json`**: generated latency dashboard: each service's P99 against its SLA over time, and what the latency agent changed.

## `terraform/sandbox/`: test fixtures (CI applies them after a merge)

- **`terraform/sandbox/README.md`**: lists every fixture, its eval case and what the agent should do, plus which ones were removed and when.
- **`terraform/sandbox/versions.tf`**: Terraform ≥ 1.10, AWS provider 6.x and the `archive` provider (for zipping the Lambda), with the S3 backend.
- **`terraform/sandbox/providers.tf`**: the AWS provider with default tags: `environment = sandbox` (how the sandbox is isolated, since there's no separate account) and the `iac_repo`/`iac_stack` tags the agents use to tell managed resources apart.
- **`terraform/sandbox/variables.tf`**: one input, the region (`eu-west-1`).
- **`terraform/sandbox/main.tf`**: a resource group listing everything tagged `environment = sandbox`, so you can see the whole sandbox in one place.
- **`terraform/sandbox/network.tf`**: a tiny private VPC and subnet with no internet access in or out, for the fixture instances.
- **`terraform/sandbox/fixtures.tf`**: the cost fixtures: EC2 instances and EBS volumes with known problems (idle, unattached, oversized, do-not-touch), each tagged with its `eval_case`. Its names are neutral so they don't give the answer away.
- **`terraform/sandbox/iam.tf`**: the IAM fixtures: `sandbox-reports-reader` (over-broad `s3:*`) and `sandbox-dr-restore` (broad on purpose), under `/workload/` with the workload boundary. Nothing can actually assume them.
- **`terraform/sandbox/latency.tf`**: the latency fixture: the `sandbox-api-handler` Lambda, a schedule that invokes it every 15 minutes, and a log metric filter that turns cold starts into a CloudWatch metric for `get_lambda_cold_starts`.
- **`terraform/sandbox/outputs.tf`**: prints the resource group ARN and the fixture instance and volume IDs.
- **`terraform/sandbox/files/api_handler.py`**: the Lambda's code: sleeps a few milliseconds and returns how long the instance has been warm. It touches no AWS service; it exists to produce real Duration and cold-start data.
- **`terraform/sandbox/files/load.sh`**: EC2 user data that installs a systemd service keeping one vCPU about 15% busy. It makes an instance look lightly used (not idle) so Compute Optimizer calls it oversized.
- **`terraform/sandbox/.terraform.lock.hcl`**: pins the AWS and archive provider versions and hashes for this stack.

## `scripts/`: things you run by hand

- **`scripts/github_setup.sh`**: configures a GitHub repo for the pipeline through the `gh` CLI: Actions settings, the `production` and `optimizer-shadow` environments, secrets (read from `terraform/infra/` outputs and AWS) and the `main` rulesets. Idempotent, and never prints secret values.
- **`scripts/sandbox_destroy.sh`**: runs `terraform destroy` on `terraform/sandbox/` with your admin session, after showing what it will delete and asking "yes". It never touches `terraform/infra/`.

## `app/src/optimizer/`: the application

### Package root

- **`app/src/optimizer/__init__.py`**: the package marker; it also exposes `main` from `cli` so `pyproject.toml`'s `optimizer` command can find it.

### `agents/`: the three agents and their tools

- **`agents/__init__.py`**: package marker with a one-line description: each agent is a tool-use loop over its own aws-insights MCP server.
- **`agents/loop.py`**: the tool-use loop every agent runs: call the model (through `core/llm.py`), run the tools it asks for through the MCP client, send the results back, and stop when it calls `submit_proposals`. Tool results are scrubbed (`safety/scrub.py`) and each call is traced.
- **`agents/cost/__init__.py`**: package marker for the cost agent.
- **`agents/cost/agent.py`**: the cost agent: its system prompt, how the cached prompt prefix is built, and `run_cost_agent`, which starts `cost/server.py` as a subprocess and runs `loop.py` over it. Called by `agent_orchestration/graph.py`.
- **`agents/cost/server.py`**: the cost agent's MCP server (stdio subprocess): it checks it runs as `optimizer-agent-read` (`aws/session.py`) and exposes the cost tools with fixed descriptions. Replay swaps its backend for recorded data.
- **`agents/cost/tools.py`**: the cost tools: idle EC2, unattached EBS, Compute Optimizer rightsizing, Lambda rightsizing, S3 storage-class candidates and Cost Explorer spend. They call EC2, CloudWatch, Compute Optimizer, Lambda, S3, Cost Explorer and the tagging API, and `aws/pricing.py` for dollar figures.
- **`agents/iam/__init__.py`**: package marker for the IAM agent.
- **`agents/iam/agent.py`**: the IAM agent's prompt and `run_iam_agent`, which starts `iam/server.py` and runs the loop. Its proposals are always escalated to you by rule R2.
- **`agents/iam/server.py`**: the IAM agent's MCP server, with only the IAM tools. Same identity check as the cost server.
- **`agents/iam/tools.py`**: the IAM tools: role summaries (with last-used dates), policy documents plus a breadth check in code (wildcards, `PassRole`…), Access Analyzer policy validation and (opt-in, paid) unused-access findings. They call IAM and Access Analyzer, and `safety/protection.py` to mark the optimizer's own roles.
- **`agents/latency/__init__.py`**: package marker for the latency agent.
- **`agents/latency/agent.py`**: the latency agent's prompt and `run_latency_agent`, which starts `latency/server.py` and runs the loop. Fixes that cost money are judged by rule R7.
- **`agents/latency/server.py`**: the latency agent's MCP server, with only the latency tools. Same identity check.
- **`agents/latency/tools.py`**: the latency tools: P99 per service (Lambda Duration, ALB response time), Lambda cold starts with the cost of more memory, and RDS top waits from Performance Insights. They call CloudWatch, Lambda, ELB, RDS and Performance Insights, and `aws/pricing.py`.

### `arbitration/`: deciding what happens to each proposal

- **`arbitration/__init__.py`**: package marker: conflicts, rules R0–R8, the human gate and the ledger.
- **`arbitration/conflicts.py`**: finds proposals that can't both happen (same resource, or opposite latency effects in one service) and groups them. `rules.py` uses its output.
- **`arbitration/rules.py`**: the deterministic rule engine, R0–R8, first match wins: approve, drop or escalate, recording the rule ID. It reads `ledger.py` (R0), `safety/protection.py` (R1), the service constraints and docs, and `config.yaml` thresholds.
- **`arbitration/gate.py`**: the human gate: builds a brief for each escalation in code, and the `CliReviewer` asks you in the terminal (approve, A or B, neither, snooze). The graph pauses on it with LangGraph `interrupt()`.
- **`arbitration/ledger.py`**: the decision memory behind R0: builds entries from your gate answers (`runs/*.jsonl`) and the agent PRs (GitHub), and syncs them to one S3 object as `optimizer-ledger-writer`. The agents read it back from S3.

### `aws/`: shared AWS access

- **`aws/__init__.py`**: package marker: session, pricing, cache.
- **`aws/session.py`**: opens the boto3 session and asks STS who it is; it refuses to start unless that's `optimizer-agent-read` in the expected account. Every tool server calls it.
- **`aws/pricing.py`**: looks up EC2, EBS and Lambda on-demand prices from the AWS Pricing API. It returns "unknown" rather than guessing, and caches through `cache.py` for a week.
- **`aws/cache.py`**: a small JSON-file cache with an expiry time, in `.cache/`. Used for Cost Explorer (6 h, billed per request) and pricing (a week).

### `cli/`: the `optimizer` command

- **`cli/__init__.py`**: the entry point: builds the argument parser and hands each subcommand to the module that owns it.
- **`cli/run_cmds.py`**: `optimizer run`, `resume` and `pr`, including `--agents` to run a subset. It calls `agent_orchestration/run.py`.
- **`cli/eval_cmds.py`**: `optimizer eval`: score a live sandbox run or run replay scenarios. It calls `evaluation/live.py` and `evaluation/replay.py`.
- **`cli/ops_cmds.py`**: the operations commands: `report`, `audit-writes`, `monitoring`, `ingest`, `ledger`, `keygen`, `seal`, `ci-summary`, `fetch-runs` and `smoke`. Each calls into `observability/`, `ops/` or `arbitration/ledger.py`.

### `core/`: shared by everything

- **`core/__init__.py`**: package marker: configuration, data shapes, the model client.
- **`core/config.py`**: loads `config.yaml` and validates it with pydantic, so a typo fails at startup. `terraform_edits` is required and checked against the catalogue in `edit_guard.py`. It also reads the account ID from the environment and refuses one written in the YAML.
- **`core/llm.py`**: the wrapper around the Anthropic SDK: builds requests with the cached prefix in a fixed order, records tokens and estimated cost per agent, and stops the run if the token budget is exceeded. Every agent and the synthesizer call the model through it.
- **`core/schemas.py`**: the shared data shapes: `AgentProposal` (what the model may say), `Proposal` (the validated record), evidence, impact and `ServiceConstraints`. Used across the agents, validation, rules and output.

### `delivery/`: approved proposal → Terraform PR

- **`delivery/__init__.py`**: package marker.
- **`delivery/render.py`**: builds the manifest, branch name, PR title and PR description from validated fields in code; the account ID is masked. The publisher puts these in the PR.
- **`delivery/github/__init__.py`**: package marker for the GitHub App code.
- **`delivery/github/app.py`**: GitHub App authentication: signs a short JWT with the App's private key (kept outside the repo) and trades it for a 1-hour token limited to one repo. The token goes only to the GitHub MCP server's environment.
- **`delivery/github/publisher.py`**: `optimizer pr`: re-applies a synthesized change on a fresh clone, re-runs every check, then opens one PR through the official GitHub MCP server (Docker), started with only four tools. No model is involved.
- **`delivery/synthesis/__init__.py`**: package marker.
- **`delivery/synthesis/synthesizer.py`**: the IaC synthesizer: gives the model the stack's `.tf` files and one approved proposal, gets back search-and-replace edits, and runs `edit_guard.py` and `checks.py` until they pass (with retries). A change that no allowed edit fits is recorded as needing a manual change. It can look up Terraform registry docs through the HashiCorp Terraform MCP server.
- **`delivery/synthesis/edits.py`**: applies the model's exact search-and-replace edits to a checkout and produces the diff. An edit that doesn't match exactly once fails.
- **`delivery/synthesis/edit_guard.py`**: the catalogue of Terraform edits the AI may make, and the check that an edit is one of them. It parses the code before and after, and refuses whatever it can't read or can't show to be allowed. Standard library only, because CI also loads it on its own (`ci/edit_guard_pr.py`).
- **`delivery/synthesis/checks.py`**: code checks on a synthesized change: exactly one plan address that exists in the code, no IAM changes from cost proposals, the snapshot rule, then real `terraform fmt` and `validate`.
- **`delivery/synthesis/paths.py`**: where the synthesizer may write: only stacks allowed in `config.yaml`, never `terraform/infra/`, `.github/`, `ci/` or `.optimizer/`. These rules can't be loosened by config.
- **`delivery/synthesis/workspace.py`**: clones the target repo read-only over public HTTPS (no credentials) and lists a stack's files for the synthesizer and, in full, for the edit guard.

### `evaluation/`: testing the agents

- **`evaluation/__init__.py`**: package marker.
- **`evaluation/live.py`**: scores a real run against `app/evals/live/cases.yaml`: finds each seeded resource by its `eval_case` tag (tagging API, as the agent role), then works out hits, misses and false positives. Writes `out/<run_id>/eval.md` and `eval.json`.
- **`evaluation/replay.py`**: runs the real agents and graph on a recorded scenario from `app/evals/replay/` by giving each tool server a backend that returns recorded data. Needs only the Anthropic key, no AWS.

### `observability/`: logs, traces, monitoring, report

- **`observability/__init__.py`**: package marker.
- **`observability/logs.py`**: console logging plus `RunLog`, which appends one scrubbed JSON event per line to `runs/<run_id>.jsonl`. That run log is the source of truth for everything downstream.
- **`observability/tracing.py`**: OpenTelemetry spans for every graph node, model call and tool call, written into the run log. `monitoring.py` later sends them to Tempo.
- **`observability/monitoring.py`**: `optimizer monitoring up|down|status` (Docker Compose) and `optimizer ingest`, which loads the run logs into Postgres, traces into Tempo and (with `--github`) the agent PRs from GitHub.
- **`observability/report.py`**: `optimizer report`: the nine numbers from the spec (acceptance, overrides, savings, spend…) computed from the run logs, optionally with GitHub and CloudTrail data. Also produces the counts-only public summary for CI.

### `ops/`: operations

- **`ops/__init__.py`**: package marker.
- **`ops/audit.py`**: `optimizer audit-writes`: asks CloudTrail for write events made by `optimizer-agent-read` in the last 90 days. A successful write fails the check; denied ones are listed.
- **`ops/seal.py`**: encrypts run results with your public key so the public repo can store them as an artifact, and `fetch-runs` downloads and decrypts them with your private key. Also `keygen`.
- **`ops/smoke.py`**: `optimizer smoke`: calls the model twice with the same prefix to check that prompt caching works.

### `agent_orchestration/`: one run, end to end

- **`agent_orchestration/__init__.py`**: package marker.
- **`agent_orchestration/context.py`**: `load_context`: reads every resource's tags (tagging API) and the `app/context/` folders, producing the tag map used by validation and the quoted context text for the prompt.
- **`agent_orchestration/graph.py`**: the LangGraph workflow: load context → agents in parallel → validate → conflicts → rules → human gate → synthesize → write output. It wires together almost every other module.
- **`agent_orchestration/run.py`**: drives one run: checkpoints it in SQLite (`runs/checkpoints.sqlite`), answers gate pauses, resumes after a restart, then triggers ledger sync and ingest. Also the code behind `optimizer pr`.
- **`agent_orchestration/output.py`**: writes `out/<run_id>/`: JSON for machines and a markdown summary (`summary.md`) of proposals, decisions and changes for you, including the ones that need a manual change.

### `safety/`: never trust what is read or proposed

- **`safety/__init__.py`**: package marker.
- **`safety/scrub.py`**: removes anything that looks like a secret before it reaches a prompt or log, and wraps untrusted data in labelled tags so the model treats it as data. Used by the loop, logs, context and rendering.
- **`safety/protection.py`**: decides whether a resource is off-limits: the optimizer's own identity and safety net, and `do_not_touch` entries (ARN, pattern or tag). Used by validation, rule R1 and the IAM tools.
- **`safety/validate.py`**: turns what the model submitted into trusted `Proposal` records: schema, evidence dates, protection, existence in AWS, and IaC fields taken from the real tags rather than the model.

## `app/tests/`

All tests run without AWS or a real model: moto, fakes and a scripted model stand in.

- **`app/tests/conftest.py`**: pytest setup shared by every test: an isolated environment (fake account ID, no real credentials) and a loaded `config` fixture.
- **`app/tests/fakes.py`**: shared test doubles: a scripted stand-in for the Anthropic client, a fake cost-tools MCP server, a sample proposal and a fake tagging API.
- **`app/tests/agents/test_cost_agent.py`**: the tool loop, prompt-prefix stability, protection, context loading, validation and an end-to-end graph run for the cost agent.
- **`app/tests/agents/test_cost_tools.py`**: the cost tools on moto-mocked AWS: idle detection, EBS, pricing (unknown stays unknown), caching, Cost Explorer, and the identity check.
- **`app/tests/agents/test_iam.py`**: the IAM breadth check, IAM tools on moto, protection of AWS-managed identities, and cost and IAM agents running in parallel in the graph.
- **`app/tests/agents/test_latency.py`**: the latency tools against fakes with real API shapes: P99, cold starts, RDS waits, Lambda rightsizing and prices.
- **`app/tests/arbitration/test_rules.py`**: one test per rule R1–R8, the threshold edges, and conflict handling.
- **`app/tests/arbitration/test_gate.py`**: the human gate's briefs, the CLI reviewer, and pause → restart → resume through the real graph and SQLite checkpointer.
- **`app/tests/arbitration/test_ledger.py`**: building the ledger from answers and PR outcomes, expiry, "the evidence changed", exact matching and R0's place before every other rule.
- **`app/tests/ci/test_detect_and_comment.py`**: `detect_stacks.py` (which stacks a change selects), `pr_comment.py` (truncation, size limit, no breaking out of code fences) and `mask_text.py`.
- **`app/tests/ci/test_edit_guard_pr.py`**: `edit_guard_pr.py` on small git repos: allowed edits pass; other code, other files, a mismatched manifest and a PR that edits `config.yaml` are refused. Also checks how `terraform-pr.yml` is wired (job order, trusted checkout, read-only lock file).
- **`app/tests/ci/test_scope_guard.py`**: `plan_summary.py` and `scope_guard.py`: exact scope passes; undeclared addresses, deletes and replaces fail; human PRs pass.
- **`app/tests/ci/test_actions_pinned.py`**: fails if any action in `.github/workflows/` isn't pinned to a full commit SHA.
- **`app/tests/core/test_config.py`**: `config.yaml` loads; the account ID comes only from the environment; unknown keys are rejected; a missing or unknown `terraform_edits` stops startup.
- **`app/tests/core/test_llm.py`**: the cached prefix stays byte-identical across runs, cache breakpoints stay within the limit, usage is recorded and the budget stops a run cleanly.
- **`app/tests/delivery/test_edit_guard.py`**: the edit guard on its own: for each allowed edit an accepted example and near misses, plus code it can't read. Refused edits are only text; Terraform never runs.
- **`app/tests/delivery/test_delivery.py`**: the synthesizer end to end: paths, edits, every check (with real `terraform fmt`), Terraform not running on a refused edit, retries and manual changes, manifest matching the scope guard, no account ID in PR text, and the publisher opening exactly one PR.
- **`app/tests/evaluation/test_live_eval.py`**: the live scorer: hits, misses, false positives, "not ready", unscored resources, and that `cases.yaml` is valid.
- **`app/tests/evaluation/test_replay.py`**: replay scenarios load, replay tools are identical to the live ones, scenarios can't leak the answer, and a scripted run is scored end to end.
- **`app/tests/observability/test_monitoring.py`**: run log → table rows, spans → OTLP, and that the committed dashboards match `generate.py`.
- **`app/tests/ops/test_ops.py`**: sealing and unsealing (including tampering and key-file permissions), the CloudTrail audit, report metrics and the counts-only public summary.
- **`app/tests/pipeline/test_output.py`**: `summary.md` marks the changes that need a person.
- **`app/tests/pipeline/test_run_agents.py`**: `optimizer run --agents`: parsing, rejecting typos, and resume using the same agents the run started with.
- **`app/tests/safety/test_scrub.py`**: secret patterns are redacted, normal AWS data is left alone, and untrusted blocks can't be escaped.
