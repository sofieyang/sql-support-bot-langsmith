"""
Run the SQL support bot against one or more LangSmith datasets and record
results as a LangSmith Experiment.

Each invocation creates one experiment per dataset, named
    {experiment_prefix}-{dataset_stem}-{timestamp}
so you can compare runs side-by-side in the LangSmith UI.

Usage:
    # full regression: every dataset, every evaluator
    python -m evals.run_evals

    # focus on one or two datasets while iterating
    python -m evals.run_evals --datasets auth_required out_of_scope

    # fast feedback loop: skip the LLM-as-judge evaluators
    python -m evals.run_evals --script-only

    # tag the run so you can find it in LangSmith
    python -m evals.run_evals --experiment-prefix v3-add-auth-tool

    # pin to a specific prompt version (defaults to LATEST in LangSmith)
    python -m evals.run_evals --prompt-version 65e48f98
"""

from __future__ import annotations

import argparse
import time
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from langsmith import Client, uuid7
from langsmith.run_helpers import get_current_run_tree

from agent import create_agent
from evals.evaluators import DATASET_EVALUATORS, evaluators_for

load_dotenv()

DATASETS_DIR = Path(__file__).resolve().parent.parent / "datasets"
DEFAULT_DATASET_PREFIX = "sql-bot-"
DEFAULT_EXPERIMENT_PREFIX = "exp"


def make_target(agent, *, experiment_name: str, dataset_stem: str):
    """Wrap the agent so client.evaluate can call it with example inputs.

    LangSmith calls target(inputs) -> outputs.
    Inputs come from the dataset rows (`inputs.question` or `inputs.messages`).

    Each invocation gets a unique ``thread_id`` so it shows up as its own
    conversation under the LangSmith Threads tab — useful for inspecting
    multi-turn agent behavior step-by-step. We also stamp each thread with
    the experiment and dataset name so you can filter Threads by experiment.
    """

    def target(inputs: dict[str, Any]) -> dict[str, Any]:
        if "messages" in inputs:
            messages = list(inputs["messages"])
        else:
            messages = [{"role": "user", "content": inputs["question"]}]
        thread_id = str(uuid7())
        thread_meta = {
            "thread_id": thread_id,
            "session_type": "eval",
            "experiment": experiment_name,
            "dataset": dataset_stem,
        }
        # Also stamp the parent ``Target`` run that LangSmith wraps around us
        # so the WHOLE trace tree (root + all descendants) is part of the
        # same thread — otherwise the root row sits outside the Threads tab.
        parent = get_current_run_tree()
        if parent is not None:
            parent.add_metadata(thread_meta)
        return agent.invoke({"messages": messages}, config={"metadata": thread_meta})

    return target


def run_one(
    client: Client,
    agent,
    dataset_name: str,
    dataset_stem: str,
    experiment_prefix: str,
    script_only: bool,
    max_concurrency: int,
    prompt_version: str,
) -> None:
    evaluators = evaluators_for(dataset_stem, script_only=script_only)
    eval_names = [getattr(e, "__name__", str(e)) for e in evaluators]

    print(f"\n→ {dataset_name}")
    print(f"  evaluators: {', '.join(eval_names)}")

    if not client.has_dataset(dataset_name=dataset_name):
        print(f"  SKIP: dataset '{dataset_name}' not found in LangSmith. "
              f"Run `python -m evals.upload_datasets` first.")
        return

    timestamp = time.strftime("%Y%m%d-%H%M%S")
    experiment_name = f"{experiment_prefix}-{dataset_stem}-{timestamp}"
    target = make_target(
        agent, experiment_name=experiment_name, dataset_stem=dataset_stem,
    )

    results = client.evaluate(
        target,
        data=dataset_name,
        evaluators=evaluators,
        experiment_prefix=experiment_name,
        max_concurrency=max_concurrency,
        metadata={
            "prompt_version": prompt_version,
            "prompt_version_short": prompt_version[:8],
            "script_only": script_only,
        },
    )

    summary = _summarize_results(results)
    print(f"  {summary}")
    print(f"  view: https://smith.langchain.com/o/-/datasets/{dataset_name}")


def _summarize_results(results) -> str:
    """Produce a one-liner like 'no_sql_leak: 6/6, must_not_contain: 5/6'."""
    counts: dict[str, list[int]] = {}
    try:
        for result in results:
            for er in result.get("evaluation_results", {}).get("results", []) or []:
                key = getattr(er, "key", None)
                score = getattr(er, "score", None)
                if key is None or score is None:
                    continue
                counts.setdefault(key, []).append(int(score))
    except Exception as e:  # noqa: BLE001 - summary is nice-to-have
        return f"(could not summarize: {e})"

    if not counts:
        return "(no scored evaluators — check experiment in LangSmith)"

    parts = [
        f"{key}: {sum(scores)}/{len(scores)}"
        for key, scores in sorted(counts.items())
    ]
    return " | ".join(parts)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--datasets",
        nargs="*",
        help="Dataset stems to run (e.g. auth_required out_of_scope). "
             "Default: all datasets in datasets/.",
    )
    parser.add_argument(
        "--dataset-prefix",
        default=DEFAULT_DATASET_PREFIX,
        help=f"LangSmith dataset name prefix (default: {DEFAULT_DATASET_PREFIX})",
    )
    parser.add_argument(
        "--experiment-prefix",
        default=DEFAULT_EXPERIMENT_PREFIX,
        help="Tag for this batch of experiments (e.g. v3-add-auth-tool)",
    )
    parser.add_argument(
        "--script-only",
        action="store_true",
        help="Skip LLM-as-judge evaluators for fast feedback (~free, ~10s).",
    )
    parser.add_argument(
        "--max-concurrency",
        type=int,
        default=4,
        help="Parallelism per dataset (default: 4).",
    )
    parser.add_argument(
        "--prompt-version",
        default=None,
        help="Pin to a specific LangSmith prompt commit hash or tag. "
             "Default: pull the latest committed version.",
    )
    args = parser.parse_args()

    if args.datasets:
        stems = args.datasets
        unknown = [s for s in stems if s not in DATASET_EVALUATORS]
        if unknown:
            print(f"Warning: no evaluator mapping for {unknown}; "
                  f"will use script evals only.")
    else:
        stems = sorted(p.stem for p in DATASETS_DIR.glob("*.jsonl"))

    print("Building agent...")
    agent, prompt_version = create_agent(prompt_version=args.prompt_version)

    pin_note = "(pinned)" if args.prompt_version else "(latest)"
    print(f"  prompt: system-prompt:{prompt_version[:8]} {pin_note}")

    client = Client()

    print(f"\nRunning {len(stems)} dataset(s) with experiment prefix "
          f"'{args.experiment_prefix}':")
    for stem in stems:
        dataset_name = f"{args.dataset_prefix}{stem}"
        run_one(
            client=client,
            agent=agent,
            dataset_name=dataset_name,
            dataset_stem=stem,
            experiment_prefix=args.experiment_prefix,
            script_only=args.script_only,
            max_concurrency=args.max_concurrency,
            prompt_version=prompt_version,
        )

    print("\nDone. Compare experiments at https://smith.langchain.com/")


if __name__ == "__main__":
    main()
