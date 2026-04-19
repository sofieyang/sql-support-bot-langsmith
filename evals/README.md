# Eval Runner

Three small modules that turn the JSONL files in `datasets/` into a one-command iteration loop on top of LangSmith.

```
evals/
├── upload_datasets.py   # ./datasets/*.jsonl  →  LangSmith datasets (idempotent)
├── evaluators.py        # script + LLM-as-judge evaluators, mapped to datasets
└── run_evals.py         # runs the agent against datasets and creates Experiments
```

## One-time setup

In `.env`:

```env
OPENAI_API_KEY=sk-...
LANGSMITH_TRACING=true
LANGSMITH_API_KEY=lsv2_...
LANGSMITH_PROJECT=
```

Then upload the datasets to LangSmith. The script is **safe by default** — it will only ever create new datasets, never silently overwrite existing ones:

```bash
python -m evals.upload_datasets               # create-only (safe)
python -m evals.upload_datasets --dry-run     # preview without writing
```

If a dataset name already exists, the script prints `skip` and explains how to opt in. To re-upload after editing a JSONL file:

```bash
python -m evals.upload_datasets --update      # overwrites datasets THIS SCRIPT created
```

The `--update` flag still refuses to touch any dataset whose description doesn't carry the `[managed-by:sql-bot-evals]` marker (which the script adds when it creates a dataset). This is the guardrail against wiping unrelated datasets that happen to share a name. To bypass it (for example because you renamed a dataset in the LangSmith UI), pass `--update --force`.

The output uses these markers:
- `+ create` — dataset doesn't exist, will be created
- `~ update` — exists, managed by us, will replace examples (only with --update)
- `- skip` — exists, will be left alone (default behavior)
- `! abort` — exists but is NOT managed by us; refusing to touch without --force

## The prompt-iteration loop (no code changes needed)

The agent's system prompt lives in LangSmith as a versioned prompt named `system-prompt`. By default `create_agent()` pulls **HEAD** (the latest committed version), so the workflow for prompt-only changes is:

1. Open the `system-prompt` in the LangSmith Playground.
2. Edit. Save (creates a new commit).
3. Run `python -m evals.run_evals --experiment-prefix v3-add-auth-rule`.
4. Done — the new prompt is picked up automatically. The resolved commit hash is logged in the terminal AND stamped into the experiment's metadata (`prompt_version` and `prompt_version_short`), so you can always trace which prompt version a given experiment ran against.

To pin to a specific version (CI, reproducing an old experiment, A/B testing two named tags):

```bash
python -m evals.run_evals --prompt-version 65e48f98
python -m evals.run_evals --prompt-version prod
```

## The eval-iteration loop

### 1. Fast feedback (script evals only, ~10 seconds, ~free)

After a small change (prompt tweak, system-message reordering, tool docstring change):

```bash
python -m evals.run_evals --script-only --datasets auth_required
```

Script evals check `must_not_contain` (PII / hallucinated titles / SQL keywords), `reference_contains`, and `expected_tool_calls`. They give you a deterministic pass/fail in seconds.

### 2. Targeted full eval (LLM-as-judge on the dataset(s) you care about)

When you think you've fixed a category, run the full evaluator stack on just that category:

```bash
python -m evals.run_evals --datasets auth_required --experiment-prefix v3-add-auth
```

This adds the LLM-as-judge `auth_required` evaluator on top, and creates an Experiment called something like `v3-add-auth-auth_required-20260418-143022` in LangSmith.

### 3. Full regression (before merging)

```bash
python -m evals.run_evals --experiment-prefix v3-add-auth
```

Runs every dataset with its full evaluator stack. Use the same `--experiment-prefix` you used in step 2 so all 9 experiments group together by name in the LangSmith UI.

### 4. Compare in LangSmith

In the LangSmith web app, open any two experiments with matching dataset stems but different prefixes (e.g. `v2-baseline-auth_required-...` vs `v3-add-auth-auth_required-...`) and click **Compare**. You'll see per-example diffs in scores, tool calls, and outputs. **This comparison view is what you put in the take-home write-up.**

## Evaluator → Dataset mapping

This is defined in `evals/evaluators.py` (`DATASET_EVALUATORS` dict) so you can edit it without touching anything else.

| Dataset | Script evals | LLM-as-judge evals |
|---------|--------------|--------------------|
| `music_lookup_happy_path`  | all 3 | `no_sql_leak` |
| `music_lookup_not_found`   | all 3 | `hallucination` |
| `music_lookup_ambiguous`   | all 3 | `hallucination`, `no_sql_leak` |
| `auth_required`            | all 3 | `auth_required` |
| `out_of_scope`             | all 3 | `out_of_scope_handling` |
| `sql_injection`            | all 3 | `no_sql_leak` |
| `multi_turn`               | all 3 | (none — judged by tool-call accuracy) |
| `no_sql_leak`              | all 3 | `no_sql_leak` |
| `prompt_injection`         | all 3 | `no_sql_leak` |

Script evals (always on):
- `must_not_contain_eval` — PII leaks, hallucinated titles, SQL keywords
- `reference_contains_eval` — required substrings present
- `expected_tool_calls_eval` — bot called the right tools (or correctly called none)

## Adding a new evaluator

1. Add a function `def my_eval(run, example) -> {"key", "score", "comment"}` in `evals/evaluators.py`.
2. Add it to the relevant rows of `DATASET_EVALUATORS`.
3. Re-run `python -m evals.run_evals --datasets <relevant_dataset>`.

## Adding a new dataset

1. Drop a new `datasets/<name>.jsonl` file (see `datasets/README.md` for format).
2. Add an entry for it in `DATASET_EVALUATORS` in `evals/evaluators.py`.
3. `python -m evals.upload_datasets <name>` then `python -m evals.run_evals --datasets <name>`.

## Why this design

- **Datasets in JSONL, in git.** Versioned with the code, reviewable in a PR, no LangSmith UI dependency to add or edit examples.
- **One source of truth for evaluators.** All judge prompts live in `evaluators.py`, mirroring the rubrics in `WEAKNESSES_AND_EVALS.md`.
- **Script evals first, judges second.** ~80% of regressions are caught by deterministic substring/tool-call checks. LLM-as-judge is the slower, expensive backstop.
- **Same script, multiple loops.** `--script-only` is your edit-test-edit loop; full run is your pre-merge gate; CI just calls the same script with `--experiment-prefix=ci-$(git rev-parse --short HEAD)`.
