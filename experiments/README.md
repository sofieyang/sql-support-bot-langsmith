# Experiments

YAML-driven experiment specs. Each file defines a **matrix** of variants ×
datasets. The runner (`evals/run_experiment.py`) launches one LangSmith
experiment per (variant, dataset) cell.

## Source of truth

| Artifact | Lives in | Edited by |
|---|---|---|
| **Prompts** | LangSmith (`system-prompt`, `judge-*`) | PMs, in Playground |
| **Datasets** | LangSmith (`sql-bot-*`) — mirrored to `datasets/*.jsonl` nightly | PMs, in LangSmith UI |
| **Evaluators** | LangSmith (attached to each dataset, server-side) | PMs, in LangSmith UI |
| **Experiment specs** | This directory, in git | Developers |
| **Agent code / factories** | `agent.py` (or `agent/vN_*.py` for variants) | Developers |

The runner deliberately does **not** pass any local evaluator functions —
server-side evaluators configured in LangSmith fire automatically on each
experiment. This keeps "what counts as a pass" tunable by non-technical users.

## Writing a spec

```yaml
name: prompt-v3-vs-v2        # groups all cells in LangSmith (metadata.experiment)
datasets:                    # LangSmith dataset names (already exist in LangSmith)
  - sql-bot-auth_required
  - sql-bot-out_of_scope
max_concurrency: 4           # optional; default 4

variants:
  - name: baseline
    factory: agent:create_agent   # dotted import path — any callable that
                                  # returns (agent, prompt_version)
    prompt_version: prod          # kwargs forwarded to the factory
  - name: candidate
    factory: agent:create_agent
    prompt_version: candidate
```

Any field on a variant other than `name`, `factory`, and `branch` is
forwarded as a kwarg to the factory. `agent:create_agent` currently accepts:

- `prompt_name:` — LangSmith prompt name (default: `system-prompt`). Set
  this per-variant if you want to compare two *different* prompts, not just
  two commits of the same prompt.
- `prompt_version:` — commit hash or named tag like `prod`. Omit to use
  the latest commit.

To A/B two models, add a `model=` kwarg to the factory and set it
per-variant in YAML.

## Running

```bash
uv run python -m evals.run_experiment experiments/example-prompt-ab.yaml
uv run python -m evals.run_experiment experiments/example-prompt-ab.yaml --dry-run
```

## Results

Every run writes a markdown report to `experiments/results/<name>-<timestamp>.md`
containing:
- Per-(variant, dataset) scores for every server-side evaluator
- A baseline-vs-candidate delta table
- Deep-link URLs into LangSmith for each cell (dataset → Experiments tab)

The runner polls LangSmith for feedback stats after all cells launch
(default 120s per cell — server-side evaluators run async). Skip the wait
with `--no-report` if you just want to fire off the experiments.

## Comparing in LangSmith

Each cell is tagged with:

- `metadata.experiment` — the YAML's `name:` (groups the matrix)
- `metadata.variant` — `baseline` / `candidate` / ...
- `metadata.prompt_version` — resolved commit hash
- `metadata.git_sha` / `metadata.git_branch` — current HEAD (for branch-based code experiments)
- `metadata.dataset` — dataset name

In the LangSmith UI, experiments live under each **dataset** (Datasets →
your dataset → Experiments tab), NOT under Projects. The MD report emits
direct deep-links. To compare: select two cells with the same dataset
but different `variant` → **Compare**.

## Branch-based code experiments

Add `branch:` to a variant to pin it to a git branch. The runner validates
the current HEAD matches (and aborts with a clear error if not), so you
can't accidentally run a variant against the wrong code:

```yaml
variants:
  - name: baseline
    branch: main
    factory: agent:create_agent
    prompt_version: prod
  - name: candidate
    branch: feature/add-refund-tool
    factory: agent:create_agent
    prompt_version: prod
```

Since both branches can't be checked out at once, run each half with
`--variants`:

```bash
git checkout main
uv run python -m evals.run_experiment spec.yaml --variants baseline

git checkout feature/add-refund-tool
uv run python -m evals.run_experiment spec.yaml --variants candidate
```

Both halves write under the same experiment name in LangSmith, so the MD
report / Compare view stitches them back together. For parallel execution,
use `git worktree add ../repo-candidate <branch>` and run each in its own
directory.
