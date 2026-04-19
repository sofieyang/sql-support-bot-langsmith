"""
Mirror LangSmith evaluator rules across every dataset with a given prefix.

LangSmith attaches "evaluator rules" to individual datasets via its /runs/rules
REST endpoint (the Python SDK doesn't wrap this yet). This script:

1. Lists all existing rules on any dataset matching ``--prefix``.
2. Computes the UNION of rule "identities" (keyed by display_name + hub_ref).
3. For every dataset matching ``--prefix``, creates any rule in the union
   that isn't already attached. Idempotent: re-running is a no-op.

Use this when you've configured a canonical set of evaluators on ONE dataset
(via the LangSmith UI) and want to propagate that set to every sibling
dataset in the workspace.

Usage:
    uv run python -m scripts.mirror_evaluators --dry-run
    uv run python -m scripts.mirror_evaluators --prefix sql-bot-
    uv run python -m scripts.mirror_evaluators --from sql-bot-out_of_scope
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from typing import Any

import requests
from dotenv import load_dotenv
from langsmith import Client

load_dotenv()

DEFAULT_PREFIX = "sql-bot-"

# Fields we copy when creating a new rule. We reference the existing
# Evaluator by evaluator_id + evaluator_version rather than re-POSTing the
# inline evaluators array — that path triggers server-side hub validation
# which fails for evaluators this API key didn't author.
RULE_FIELDS_TO_COPY = [
    "display_name",
    "sampling_rate",
    "filter",
    "trace_filter",
    "tree_filter",
    "evaluator_id",
    "evaluator_version",
    "alerts",
    "webhooks",
    "extend_only",
    "include_extended_stats",
    "is_enabled",
    "group_by",
    "use_corrections_dataset",
    "num_few_shot_examples",
]


def auth() -> tuple[str, dict[str, str]]:
    api = os.environ.get("LANGSMITH_ENDPOINT", "https://api.smith.langchain.com")
    key = os.environ.get("LANGSMITH_API_KEY")
    if not key:
        sys.exit("LANGSMITH_API_KEY not set")
    return api, {"x-api-key": key, "Content-Type": "application/json"}


def list_rules(api: str, headers: dict) -> list[dict[str, Any]]:
    r = requests.get(f"{api}/runs/rules", headers=headers, timeout=30)
    r.raise_for_status()
    return r.json()


def rule_identity(rule: dict) -> tuple:
    """A tuple that uniquely identifies 'the same evaluator config'.

    Keyed on the server-side evaluator_id. Two rules with the same
    evaluator_id are the same evaluator, just attached to different datasets.
    """
    return (rule.get("evaluator_id") or rule.get("display_name", ""),)


def create_rule(api: str, headers: dict, dataset_id: str, template: dict) -> dict:
    # Only include non-null fields. The API rejects some null combinations
    # (e.g. num_few_shot_examples=null + group_by="thread_id") even when the
    # source rule stores them together.
    body = {
        k: template[k]
        for k in RULE_FIELDS_TO_COPY
        if k in template and template[k] is not None
    }
    body["dataset_id"] = dataset_id
    # Server defaults num_few_shot_examples to a non-null value if omitted,
    # which conflicts with group_by="thread_id". Force it to 0 explicitly.
    if body.get("group_by"):
        body["num_few_shot_examples"] = 0
    r = requests.post(
        f"{api}/runs/rules",
        headers=headers,
        data=json.dumps(body, default=str),
        timeout=30,
    )
    if not r.ok:
        raise SystemExit(
            f"POST /runs/rules failed ({r.status_code}): {r.text[:500]}"
        )
    return r.json()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", default=DEFAULT_PREFIX)
    parser.add_argument(
        "--from",
        dest="source",
        default=None,
        help="Only mirror rules that live on THIS dataset (by name). "
             "Default: union of all rules on any matching dataset.",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    api, headers = auth()

    # 1. Datasets we target
    client = Client()
    datasets = [
        d for d in client.list_datasets(limit=500)
        if d.name.startswith(args.prefix)
    ]
    if not datasets:
        sys.exit(f"No datasets with prefix '{args.prefix}'")
    dsid_by_name = {d.name: str(d.id) for d in datasets}
    print(f"Target datasets: {len(datasets)}")
    for d in sorted(datasets, key=lambda x: x.name):
        print(f"  - {d.name}")
    print()

    # 2. Current rules on those datasets
    all_rules = list_rules(api, headers)
    scoped = [r for r in all_rules if r.get("dataset_name") in dsid_by_name]

    # 3. Determine the canonical set to propagate
    if args.source:
        templates = [r for r in scoped if r.get("dataset_name") == args.source]
        if not templates:
            sys.exit(f"No rules found on source dataset '{args.source}'")
        print(f"Using {len(templates)} rule(s) from '{args.source}' as canonical set.")
    else:
        # Union: one template per unique identity (first occurrence wins)
        seen: dict[tuple, dict] = {}
        for r in scoped:
            ident = rule_identity(r)
            if ident not in seen:
                seen[ident] = r
        templates = list(seen.values())
        print(f"Canonical set (union across matching datasets): {len(templates)} rule(s)")

    for t in templates:
        print(f"  • {t['display_name']}  (from {t['dataset_name']})")
    print()

    # 4. Per-dataset: which identities exist?
    current_by_ds: dict[str, set] = defaultdict(set)
    for r in scoped:
        current_by_ds[r["dataset_name"]].add(rule_identity(r))

    # 5. Plan
    plan: list[tuple[str, str, dict]] = []   # (dataset_name, display_name, template)
    for d in sorted(datasets, key=lambda x: x.name):
        existing = current_by_ds.get(d.name, set())
        for t in templates:
            if rule_identity(t) not in existing:
                plan.append((d.name, t["display_name"], t))

    if not plan:
        print("All target datasets already have the full canonical set. Nothing to do.")
        return

    print(f"Planned additions: {len(plan)}")
    for ds, name, _ in plan:
        print(f"  + {ds}  ←  {name}")
    print()

    if args.dry_run:
        print("Dry run — no changes made.")
        return

    print("Creating rules...")
    for ds, name, template in plan:
        created = create_rule(api, headers, dsid_by_name[ds], template)
        print(f"  created  {ds}  ←  {name}  (id {created['id'][:8]})")

    print("\nDone.")


if __name__ == "__main__":
    main()
