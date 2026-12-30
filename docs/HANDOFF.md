# Handoff: AWS optimization agent

State as of **2026-12-30**, `main` at `99f53bf` (PR #31) plus the allowed Terraform edits (section 4). 458 tests pass.
Read this first, then [README.md](../README.md).

## 1. What this is

A multi-agent system that analyzes one AWS account (eu-west-1) and proposes cost,
least-privilege IAM and latency improvements. Its only output is **Terraform pull
requests**, which a GitHub Actions pipeline checks and a human approves.

Agents never change AWS. Everything they do is read-only.

### Non-negotiable rules (enforced in code and IAM; don't relax them)

1. **Agents only read.**
   - They run as `optimizer-agent-read`.
   - Their only write is a PR on a feature branch, made by the GitHub App.
2. **Only CI applies Terraform,** using `tf-apply`, and only after a human merges.
   - CI applies `terraform/sandbox/` only.
   - `terraform/infra/` is applied by hand, with the admin SSO profile.
3. **No merge rights for the agent.** The App can't approve, can't merge, and isn't on the bypass list.
4. **The optimizer's own identity is off-limits.** This means `/optimizer/` roles and policies, CI roles, detection resources, and their files.
   - Enforced by `app/src/optimizer/safety/protection.py` (R1).
   - Also by `app/src/optimizer/delivery/synthesis/paths.py`, where only `terraform/sandbox/` is editable in this repo.
5. **Arbitration is deterministic Python** (`app/src/optimizer/arbitration/rules.py`). No model decides.
6. **No vector DB or RAG.** Decision memory is an exact-match ledger (see section 3).
7. **All AWS data, repo files, tags and docs are untrusted.**
   - They're wrapped in `<untrusted_data>` (`scrub.untrusted_block`).
   - Secrets are scrubbed before prompts and logs.
8. **Never run `terraform apply` yourself.** The only exception is `terraform/sandbox/` or `terraform/infra/`, and only when the user asks at that moment.
9. **Don't invent AWS APIs, Terraform arguments or Action inputs.** Every pin and argument here was checked against docs or schemas.
10. **Don't touch the AWS SSO configuration.** The 12-hour session is intentional.
11. **No AWS Organizations or SCPs.**
12. **The AI may only make the Terraform edits listed in `terraform_edits`** (`app/config.yaml`; see *Allowed Terraform edits* in section 2).
    - Code refuses everything else before Terraform runs, locally and again in CI.
    - CI takes the list and the guard from `main`, never from the PR.
13. **This repo is public.**
    - The account ID comes only from `OPTIMIZER_AWS_ACCOUNT_ID`, and is masked in anything sent to GitHub.
    - CI logs contain counts only, and CI artifacts are encrypted.

## 2. Architecture

```
            load_context  (tags -> service -> app/context/<svc>/constraints.yaml + docs;
                 |         P99 snapshot per SLA service; decision ledger from S3)
   +-------------+--------------+
 cost_agent   iam_agent   latency_agent     parallel; each has ONLY its own MCP tool server
   +-------------+--------------+
              validate          schema, evidence dates, protection (R1), ARN exists in AWS
                 |
          conflict_detect       same resource / saving-that-adds-latency vs latency fix
                 |
            rule_engine         R0..R8, deterministic, rule ID on every decision
                 |
            human_gate          LangGraph interrupt() per escalation; SQLite checkpoint
                 |
            synthesize          Terraform edit + manifest + PR text, APPROVED proposals only
                 |
           write_output         out/<run_id>/  (summary.md, *.json, changes/)
```

Code: `app/src/optimizer/agent_orchestration/graph.py`. Driver, checkpointing and resume: `app/src/optimizer/agent_orchestration/run.py`.

### The agents

All three agents use `claude-sonnet-5-5` (the "smart" role in `config.yaml`). Each has its own aws-insights MCP server and talks to the model through the Anthropic SDK directly (`app/src/optimizer/core/llm.py`, prompt caching).

| Agent | File | Tools (MCP server) | Proposes |
| --- | --- | --- | --- |
| Cost | `app/src/optimizer/agents/cost/agent.py` | `agents/cost/server.py`: `get_idle_ec2`, `get_unattached_ebs`, `get_rightsizing_recommendations` (Compute Optimizer EC2), `get_lambda_rightsizing` (Compute Optimizer Lambda, with projected P99 increase), `get_storage_class_candidates`, `get_cost_by_service` (Cost Explorer, cached 6 h) | delete, stop, resize_down, storage_class |
| IAM | `app/src/optimizer/agents/iam/agent.py` | `agents/iam/server.py`: `list_roles_summary`, `get_role_permissions` (with deterministic breadth findings), `get_policy_validation` (Access Analyzer + breadth check), `get_unused_permissions` (off: billed per role) | narrow_permissions (inline/customer policy only; boundary, trust and path frozen) |
| Latency | `app/src/optimizer/agents/latency/agent.py` | `agents/latency/server.py`: `get_p99_by_service` (Lambda Duration / ALB P99), `get_lambda_cold_starts`, `get_rds_top_waits` (Performance Insights by wait event, never by SQL) | resize_up (Lambda memory) |

**Common to all three:**
- Each tool server runs as a subprocess and refuses to start unless it runs as `optimizer-agent-read` (`aws/session.py`).
- Tool names and descriptions are fixed text, so prompt caching works.
- The same `build_server()` serves live AWS (`Live*Tools`) and the replay eval.

**Synthesizer** (`app/src/optimizer/delivery/`): Sonnet with the Terraform docs MCP server.
- It turns one approved proposal into exact search-and-replace edits.
- The edit guard (`delivery/synthesis/edit_guard.py`) then accepts only an allowed edit; see below.
- More code checks follow (`delivery/synthesis/checks.py`):
  - only `.tf` files, and only inside the stack;
  - exactly **one** plan address, which must already exist;
  - no IAM, except the IAM agent editing a policy;
  - the two-step snapshot-before-delete;
  - `terraform fmt` and `validate`.
- `optimizer pr` (`delivery/github/publisher.py`) opens the PR through the official GitHub MCP server, acting as the GitHub App.

### Allowed Terraform edits (`app/src/optimizer/delivery/synthesis/edit_guard.py`)

| Change (`change_kind`) | The only edit accepted |
| --- | --- |
| `resize_down`, `resize_up` | The resource's own `instance_type` or `memory_size`, set to a plain value. Not on a `for_each` block, whose instances share it |
| `delete` (volume or instance) | Remove its block, or its entry in the `for_each` map. The map may be a `local` that nothing else uses |
| `delete`, step 1 (volume) | `final_snapshot = true`; with `for_each`, `final_snapshot = each.key == "<its key>"` |
| `narrow_permissions` | New statements in `policy = jsonencode({...})`, as plain values that code can show grant nothing new |
| `storage_class` | One new `aws_s3_bucket_lifecycle_configuration` for the bucket, transitions only |
| `stop`, `other` | None: always a manual change |

- **`terraform_edits` in `config.yaml` switches these on.** It picks from the catalogue in `edit_guard.py`. An unknown name or a missing section stops startup, and an edit that is left out is off.
- **The guard reads the code's structure.** Outside the edited resource every byte must stay the same. What it can't parse, or can't show to be allowed, it refuses.
- **A refusal goes back to the synthesizer, which can retry.** If nothing fits, `summary.md` says "needs a manual change" and the run continues.
- **To support a new kind of edit,** add it to the catalogue with tests, then allow it in `config.yaml`.
- **CI checks agent PRs again** in the `edit-guard` job, using the change kind and `for_each` key in the PR's manifest (version 2).

### Rules (`app/src/optimizer/arbitration/rules.py`, first match wins)

| Rule | When | Outcome |
| --- | --- | --- |
| R0 | already decided: rejected <90 d, snoozed <7 d, or in an open/merged agent PR (ledger) | drop; comes back early if the saving grew 2x or P99 got 30% worse |
| R1 | `do_not_touch`, or the optimizer's own resources | drop |
| R2 | touches IAM, or not reversible | escalate |
| R3 | conflicting pair, exactly one weakens security | that one is dropped; the other continues |
| R4 | crosses the SLA; affects availability on a DR / multi-AZ / min-capacity service | drop |
| R5 | service docs name the resource (cites doc:line) | escalate |
| R6 | a saving: approve if it adds no latency, or adds within thresholds; else | escalate |
| R7 | a latency fix that costs money: approve up to $20/month; else | escalate |
| R8 | nothing matched | escalate |

The thresholds are in `config.yaml` (`thresholds`, `ledger`). Each service can override them in `app/context/<svc>/constraints.yaml`.

### Infrastructure (`terraform/infra/`, applied by hand with the admin profile)

| Resource | Purpose |
| --- | --- |
| State bucket `tfstate-<acct>-eu-west-1` | Terraform state, with S3-native locking |
| GitHub OIDC provider | Short-lived AWS credentials for Actions |
| `optimizer-agent-read` | The agents' role. Exact allow-list, deny-everything-else, data-plane deny, and a permission boundary. It may read exactly one object: the ledger. |
| `tf-plan` | Used by PR plans |
| `tf-apply` | `production` environment; sandbox only in this repo |
| `view-only` | Browsing |
| `optimizer-ledger-writer` | Writes the ledger object, nothing else; only SSO admin can assume it |
| `workload-boundary` | Required on every role `tf-apply` creates (path `/workload/`) |
| CloudTrail | All management events, plus S3 object writes by `optimizer-agent-read` and `view-only` (advanced selectors) |
| EventBridge → SNS email, eu-west-1 and us-east-1 | Alert on any write by the read-only roles |
| Ledger bucket `optimizer-ledger-<acct>-eu-west-1` | Holds the decision ledger |

### CI (`.github/workflows/`)

| Workflow | What it does |
| --- | --- |
| `terraform-pr.yml` | Agent PRs first go through `edit-guard` (`ci/edit_guard_pr.py`): only an allowed edit, only `.tf` files in `terraform/sandbox/`, plus the PR's own manifest. Then per changed stack: fmt, init (`-lockfile=readonly`), validate, tflint, checkov, plan, scope guard (`ci/scope_guard.py`: an agent PR may touch only the addresses in its `.optimizer/manifests/<id>.json`), plan comment |
| `terraform-apply.yml` | On push to `main`: applies `terraform/sandbox/` only, after approval in the `production` environment |
| `optimizer-shadow.yml` | Started by hand only. Runs `optimizer run --no-synth --no-gate` as the agent role over OIDC, environment `optimizer-shadow`. The log shows counts only; results are uploaded as the encrypted `sealed-results` artifact. |

## 3. Decisions made, and why

| Decision | Why |
| --- | --- |
| GitHub App, not a token | Scoped per repo, short-lived installation tokens, no merge rights. App ID 5935221, installation 186092251; key at `~/.config/aws-optimizer/github-app.pem` (600). |
| MCP servers pinned by digest, tools restricted | The GitHub MCP server's PR toolset includes merge, so it runs with only `create_branch`, `create_pull_request`, `list_pull_requests` and `push_files` |
| One plan address per agent change | Stops a `for_each` edit from reaching a protected sibling. This actually happened in M5 and was caught. |
| A fixed list of Terraform edits, checked by code | What the AI reads is untrusted, so what it can cause is limited by code rather than by the prompt. It limits how a change is written, not what the agents may find: the rest is reported as a manual change. |
| `final_snapshot = true` is refused on a `for_each` volume | It would change every volume in the map. The owner confirmed this on 2026-12-30. |
| Snapshot before delete is two steps | Terraform can't snapshot and delete in one apply (`final_snapshot` must be applied first) |
| Idle detection needs ≥24 h of data, decided in code | The model's call on brand-new resources wasn't consistent |
| Replay eval is the main way to test agents | Live fixtures cost money and need ~48 h of metrics, and each can only be used once. Replay gives identical inputs every run for ~$0.10. Live runs are kept as same-day smoke tests when tools or AWS APIs change. |
| Gate brief built by code, not Sonnet | It shows exactly what the rules saw, invents nothing and costs nothing. This deviates from spec §3; the user was told. |
| R3/R4/R6 interpretation choices | Documented at the top of `rules.py`. In each case the cautious reading was chosen: e.g. R4 drops only a change that *crosses* the SLA, and R6 with no latency estimate approves only if availability isn't affected. |
| Cold starts measured by a log metric filter, not Logs Insights | The agent role stays denied `logs:StartQuery`, because it reads log contents. Each function's own Terraform adds the filter: example in `terraform/sandbox/latency.tf`, namespace `Optimizer/LambdaColdStarts`. |
| Encrypted CI results (`app/src/optimizer/ops/seal.py`) | Public repo, so logs and artifacts are readable by anyone. Encryption is RSA-OAEP plus AES-256-GCM. The private key is at `~/.config/aws-optimizer/results-key.pem` and the public key is the repo variable `RESULTS_PUBLIC_KEY`. |
| Local Grafana, not CloudWatch | Free and private. It's fed from the run logs, which hold CI runs too after `fetch-runs`. CloudWatch would need a writing identity and monthly fees. |
| Ledger plus R0, not RAG | "Rejected resize_up on X" is an exact lookup by (resource, `change_kind`), and the answer must be deterministic. The ledger is compiled by code, so nobody types it. A bad ledger can only hide proposals. |
| No weekly schedule for the shadow run | The owner starts it by hand (2026-12-30). A local `optimizer run` can also answer escalations, which a CI run leaves pending. |
| `change_kind` is a fixed enum on every proposal | So repeats match exactly |
| Actions and images pinned to releases ≥2 weeks old | Supply-chain caution: never adopt a release published days ago |
| `app/` for the Python project, `terraform/` for both stacks | A tidy root. The state keys stayed `infra/...` and `sandbox/...` (the workflows strip `terraform/`), so no state moved and the IAM rules on those keys still match. The `iac_stack` tag is the full path, `terraform/sandbox`. |
| `tf-plan` excluded from S3 data-event alerting | It legitimately writes Terraform lock files on every plan |

## 4. Done

M0–M9 from the spec, plus three additions. PR numbers are on `RonnieBoi1996/aws-optimization-agent`.

| Item | Proof |
| --- | --- |
| M0 scaffold, LLM wrapper, caching | tests; cache hit 50–80% per agent |
| M1 `terraform/infra/` | applied 2026-11-25; boundary test: denied writes alerted |
| M2 pipeline + scope guard | PR #2 |
| M3 Cost agent | PR #4 |
| M4 sandbox fixtures + live eval | PRs #5, #6, #10 |
| M5 synthesizer + `optimizer pr` | agent PR #8 applied |
| M6 IAM agent | agent PR #14 narrowed `s3:*`; re-eval confirmed |
| Replay eval | PR #15 |
| M7 conflicts, R1–R8, gate, checkpoint/resume | PR #16 |
| M8 Latency agent + R6/R7 case | PR #17; live cold-start metric verified |
| M9 scheduled run, sealed results, `report`, `audit-writes` | PR #18; first scheduled run passed |
| Monitoring (Grafana/Postgres/Tempo, traces, P99 per service) | PR #19 |
| Decision memory (ledger + R0) | PR #20, `terraform/infra/` applied, permissions verified live |
| S3 data-event detection | PR #22, applied; a denied agent PutObject produced an alert email |
| `optimizer run --agents`, repo regrouped by pipeline stage, docstrings | PR #28 (includes #25, #26 and #27) |
| `infra-live` removed; ledger bucket protected from `tf-apply` and workload roles | PR #28; `terraform/infra/` applied 2026-12-30, follow-up plan clean |
| New layout: `app/` and `terraform/` | PR #30; no behavior change, no `terraform/infra/` apply needed |
| Allowed Terraform edits: edit guard, `terraform_edits`, manifest version 2, `edit-guard` CI job | tests; replay eval passed 2026-12-30; still to confirm on a real agent PR after merging |

The latest replay results are all passing:
- `sandbox-baseline`: 8/8
- `latency`: R7 approve, R6 approve, healthy function skipped
- `ledger`: a 10-day-old rejection stays dropped; a 120-day-old one comes back

## 5. In progress

No code or `terraform/infra/` change is pending. `terraform/infra/` was last applied on 2026-12-30 and matches `main`. CI hasn't used the updated `tf-plan` and `tf-apply` roles yet; the next PR that touches Terraform is their first test.

The sandbox fixtures are **not deployed**. A plan for `terraform/sandbox/` shows 19 resources to create, and any merge that touches `terraform/sandbox/` starts an apply job that waits for approval. Reject it unless you want the fixtures.

Two things are waiting on time or data:

- **The ledger is empty** (0 entries). Gate answers made before PR #20 have no `change_kind`, so they can't be matched. It fills as escalations get answered.
- **R0 hasn't been seen on a real account run yet.** It's proven on replay and in unit tests only.

## 6. Known issues and open questions

1. **CI shadow runs leave escalations "pending",** and the run's checkpoint isn't kept, so there's nothing to resume.
   - Today the way to act on them is to run `optimizer run` locally, interactively.
   - Open question: should CI upload its checkpoint so `optimizer resume` can answer them?
2. **`audit-writes` can't see S3 data events.** It uses LookupEvents, which only returns management events. The real-time alert does cover them, and they're in the trail's log files. A log-file reader would close this.
3. **Provisioned concurrency can't be proposed.** It needs a new Terraform resource, and the one-existing-address rule forbids that. Latency fixes are limited to Lambda memory.
4. **A service's P99 is the worst component's** (Lambda Duration or ALB), not end-to-end. Lambda Duration excludes init time.
5. **Realized savings are manual,** entered in `runs/realized.yaml` from the bill. "Applied savings" are estimates for merged and applied PRs.
6. **Agent output is nondeterministic.** For example, the Cost agent once marked an EC2 resize as not affecting availability. The prompt now states that a resize always does. Use `optimizer eval --replay --repeat 3` to check stability after prompt changes.
7. **The live sandbox has no EC2 fixtures.** They were removed to save money. The oversized and post-mortem EC2 cases are proven on replay only, and the live `cases.yaml` reports them as `not_seeded`.
8. **Agent PRs can only target this repo's `terraform/sandbox/`.** A separate target repo for real workloads (`infra-live`) was planned but never set up, and was removed from this project on 2026-12-14 (the GitHub repo itself still exists, unused). To add one later, add it to `github.targets` in `config.yaml`, give it the same two Terraform workflows, and add its OIDC subjects to `tf_plan` and `tf_apply` in `terraform/infra/oidc.tf`.
9. **Applying `terraform/infra/` locally needs the alert email,** or the SNS subscriptions are destroyed. This happened once.
   - The email is in the git-ignored `terraform/infra/alert.auto.tfvars`.
   - Always check a plan for `aws_sns_topic_subscription` destroys before applying.
10. **Access Analyzer unused-access is off** (billed per role), so IAM proposals rest on docs and runbooks, not measured usage.
11. **Version choices are deliberately conservative.**
    - Tempo is pinned to 2.10.10, although 3.x exists. 3.x changed its config format.
    - Before upgrading anything, check it's ≥2 weeks old and re-verify.
12. **CI uses the user's own Anthropic key.** A separate key with a spend limit is recommended for CI shadow runs; it's unknown whether the user made one.
13. **CI's AWS login can fail temporarily.** On 2026-12-30 both plan jobs got `Not authorized to perform sts:AssumeRoleWithWebIdentity` although the role's trust was correct, and passed on a re-run with no changes. The cause wasn't found. Re-run the failed jobs before investigating.
14. **An S3 storage-class PR passes the edit guard but fails checkov.** CKV_AWS_300 wants a rule that aborts incomplete uploads, and the allowed edit has transitions only. Until that is decided, a person has to finish such a PR.
15. **An instance whose deletion needs a snapshot is always a manual change.** Terraform can't snapshot an instance before deleting it.
16. **`terraform init` in CI doesn't update the lock file.** After changing a provider version, run `terraform init -upgrade` locally and commit `.terraform.lock.hcl`.
17. **Disk space.** The monitoring images take about 1.3 GB, and the disk filled up once.

## 7. How to run and test

**Run every `uv` command from `app/`.** `config.yaml`, `runs/` and `out/` are in it too.

**Each shell needs the env vars first:**

```bash
source ~/.config/aws-optimizer/anthropic.env
aws sso login --profile AdministratorAccess-<ACCOUNT_ID>   # when SSO expired (12 h)
```

The env file is sourced by `~/.zshrc`, but an old terminal may predate it. It provides `ANTHROPIC_API_KEY`, `OPTIMIZER_AWS_ACCOUNT_ID` and the GitHub App IDs.

**AWS profiles** (in `~/.aws/config`, all assumed from SSO admin):

| Profile | Use it for |
| --- | --- |
| `agent-dev` | running the agents |
| `view-only` | browsing and audits |
| `optimizer-ledger-writer` | ledger sync (automatic) |

**Tests and evals:**

```bash
uv run pytest -q                                   # no AWS, no model
uv run optimizer eval --replay                     # all replay scenarios, real model, ~$0.25
uv run optimizer eval --replay --scenario ledger --repeat 3
uv run optimizer eval --replay --gate              # answer escalations yourself
AWS_PROFILE=agent-dev uv run optimizer eval --run  # live sandbox eval (smoke test)
```

**A real run:**

```bash
AWS_PROFILE=agent-dev uv run optimizer run                 # agents -> rules -> asks you -> writes changes to out/
AWS_PROFILE=agent-dev uv run optimizer run --no-synth --no-gate
AWS_PROFILE=agent-dev uv run optimizer run --agents iam        # only some agents (comma-separated); resume keeps the same set
AWS_PROFILE=agent-dev uv run optimizer run --no-dry-run    # also opens PRs for APPROVED changes
AWS_PROFILE=agent-dev uv run optimizer resume --run-id <run_id>
uv run optimizer pr --run-id <run_id> --proposal <proposal_id>
```

**Operations:**

```bash
uv run optimizer fetch-runs                        # download + decrypt CI shadow runs
uv run optimizer report --days 30 --github         # section-10 metrics
AWS_PROFILE=view-only uv run optimizer report --cloudtrail
AWS_PROFILE=view-only uv run optimizer audit-writes --days 7 --since 2026-11-26T00:00:00Z
uv run optimizer ledger show                       # what R0 remembers
uv run optimizer ledger sync                       # normally automatic after runs
gh workflow run optimizer-shadow.yml --repo RonnieBoi1996/aws-optimization-agent
```

**Monitoring:**

```bash
uv run optimizer monitoring up     # http://127.0.0.1:3000, user admin, password in ~/.config/aws-optimizer/monitoring.env
uv run optimizer ingest --github   # normally automatic after runs; --github adds PR states
uv run python monitoring/grafana/generate.py   # after editing dashboards (a test checks they're in sync)
uv run optimizer monitoring down
```

**Terraform:**

- `terraform/sandbox/` is applied by CI after you merge and approve the deploy.
- To destroy it, use `scripts/sandbox_destroy.sh` (admin).
- `terraform/infra/` is applied by hand. Read `terraform/infra/README.md` first:

```bash
cd terraform/infra && export AWS_PROFILE=AdministratorAccess-<ACCOUNT_ID>
terraform init -backend-config=backend.hcl && terraform plan -out=tfplan && terraform apply tfplan
```

**Merging:**
- PRs opened with your `gh` login need the admin bypass: `gh pr merge <n> --merge --admin`. GitHub never lets you approve your own PR.
- Agent PRs are authored by the App, so you approve them normally.

## 8. Key paths

| Path | What |
| --- | --- |
| `app/config.yaml` | models, budgets, thresholds, ledger, GitHub targets, agents, allowed Terraform edits |
| `app/context/<service>/` | `constraints.yaml` + `docs/` per service (untrusted data for the agents) |
| `app/src/optimizer/cli/` | `optimizer` command: `run_cmds` (run, resume, pr), `eval_cmds`, `ops_cmds` |
| `app/src/optimizer/core/` | config, data shapes (`schemas.py`), the model client (`llm.py`) |
| `app/src/optimizer/agent_orchestration/` | the LangGraph graph; run / resume / checkpoint (`runs/checkpoints.sqlite`); context loading; outputs |
| `app/src/optimizer/agents/` | `loop.py` (the shared tool loop) + `cost/`, `iam/`, `latency/`, each with `agent.py`, `tools.py`, `server.py` |
| `app/src/optimizer/aws/` | read-only session with identity check, pricing, cache |
| `app/src/optimizer/safety/` | secret scrubbing, protected resources (R1), validation |
| `app/src/optimizer/arbitration/` | conflicts, rules R0–R8, human gate, decision ledger |
| `app/src/optimizer/delivery/` | `synthesis/` (synthesizer, edit guard, edits, checks, paths), `github/` (App auth, publisher), PR text |
| `app/src/optimizer/evaluation/` | live eval (`app/evals/live/cases.yaml`), replay (`app/evals/replay/*.yaml`) |
| `app/src/optimizer/observability/`, `ops/` | run logs, tracing, monitoring ingest, report; write audit, sealed results, smoke test |
| `app/tests/<area>/` | mirrors `app/src/optimizer/<area>/` (`app/tests/pipeline/` covers `agent_orchestration/`); shared doubles in `app/tests/fakes.py`; CI script tests in `app/tests/ci/` |
| `app/monitoring/` | docker compose, Grafana provisioning, dashboards as code (`grafana/generate.py`) |
| `terraform/infra/`, `terraform/sandbox/` | Terraform: applied by hand / by CI |
| `ci/`, `.github/workflows/` | CI scripts (stay at `ci/*.py`: the PR workflow runs them from a trusted checkout of main) and workflows |
| `app/runs/<run_id>.jsonl`, `app/out/<run_id>/` | run logs (source of truth) and outputs; both git-ignored |
| `~/.config/aws-optimizer/` | env file, GitHub App key, results key, monitoring passwords (all 600, never committed) |

## 9. Exact next step

Give R0 its first real decisions and confirm it on a real account run:

1. In `app/`: `source ~/.config/aws-optimizer/anthropic.env`, then `AWS_PROFILE=agent-dev uv run optimizer run`. Answer each escalation in the terminal; reject at least one.
   - If nothing gets escalated, there's no answer to record. In that case reject a proposal in `uv run optimizer eval --replay --gate`, or wait for a real escalation in a later run.
   - Replay answers never reach the ledger.
2. Check that the ledger picked the answer up: `uv run optimizer ledger show` should list it. The sync runs on its own at the end of the run.
3. Start a CI shadow run (`gh workflow run optimizer-shadow.yml --repo RonnieBoi1996/aws-optimization-agent`) and, when it finishes:
   - run `uv run optimizer fetch-runs`;
   - check the Grafana "Quality and safety" dashboard. "Rule outcomes" should show an **R0 drop** for the change you rejected, and that change should be absent from the run's proposals.
