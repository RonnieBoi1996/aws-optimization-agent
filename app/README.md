# optimizer: the Python project

The agents, the rules and the `optimizer` command. Run every `uv` command from this folder:

```bash
uv sync                  # create .venv and install dependencies
uv run pytest -q         # offline tests: no AWS, no model
uv run optimizer --help
```

| Path | What |
| --- | --- |
| `src/optimizer/` | the package |
| `tests/` | mirrors `src/optimizer/` |
| `config.yaml` | models, budgets, thresholds, GitHub targets |
| `context/` | constraints and docs for each service |
| `evals/` | live and replay evals |
| `monitoring/` | local Grafana, Postgres and Tempo |
| `runs/`, `out/`, `.cache/` | run logs, results and API cache (git-ignored) |

The main guide is the [README at the repo root](../README.md).
