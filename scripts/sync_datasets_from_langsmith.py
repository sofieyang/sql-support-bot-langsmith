"""
Pull LangSmith datasets down to local JSONL files — one-way sync, LangSmith → git.

LangSmith is the source of truth for dataset content (non-technical users edit
there). This script exports each ``{prefix}*`` dataset to ``datasets/<stem>.jsonl``
so the examples are versioned in git for code-review, diffing, and offline audit.

Run manually, or on a daily schedule via .github/workflows/sync-datasets.yml.
The workflow opens a PR if any file changed.

Usage:
    uv run python -m scripts.sync_datasets_from_langsmith
    uv run python -m scripts.sync_datasets_from_langsmith --prefix sql-bot-
    uv run python -m scripts.sync_datasets_from_langsmith --dry-run
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from dotenv import load_dotenv
from langsmith import Client

load_dotenv()

REPO_ROOT = Path(__file__).resolve().parents[1]
DATASETS_DIR = REPO_ROOT / "datasets"
DEFAULT_PREFIX = "sql-bot-"


def example_to_row(ex) -> dict:
    return {
        "inputs": ex.inputs or {},
        "outputs": ex.outputs or {},
        "metadata": ex.metadata or {},
    }


def dump_dataset(client: Client, name: str, stem: str, *, dry_run: bool) -> tuple[str, int]:
    """Write one dataset to datasets/<stem>.jsonl. Returns (status, n_examples)."""
    dataset = client.read_dataset(dataset_name=name)
    examples = list(client.list_examples(dataset_id=dataset.id))
    examples.sort(key=lambda e: str(e.created_at or e.id))

    out_path = DATASETS_DIR / f"{stem}.jsonl"
    new_body = "".join(
        json.dumps(example_to_row(e), ensure_ascii=False) + "\n" for e in examples
    )

    old_body = out_path.read_text() if out_path.exists() else ""
    if new_body == old_body:
        return ("unchanged", len(examples))

    if dry_run:
        return ("would-update", len(examples))

    DATASETS_DIR.mkdir(exist_ok=True)
    out_path.write_text(new_body)
    return ("updated", len(examples))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", default=DEFAULT_PREFIX)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    client = Client()

    all_datasets = [
        d for d in client.list_datasets(limit=500)
        if d.name.startswith(args.prefix)
    ]
    if not all_datasets:
        print(f"No datasets found with prefix '{args.prefix}'.")
        return

    print(f"Syncing {len(all_datasets)} dataset(s) with prefix '{args.prefix}'"
          f"{' (DRY RUN)' if args.dry_run else ''}:")

    changed = 0
    for d in sorted(all_datasets, key=lambda x: x.name):
        stem = d.name[len(args.prefix):]
        status, n = dump_dataset(client, d.name, stem, dry_run=args.dry_run)
        marker = {"updated": "~", "would-update": "~", "unchanged": " "}.get(status, "?")
        print(f"  {marker} {status:12} {d.name:40} ({n} examples)")
        if status in ("updated", "would-update"):
            changed += 1

    print()
    if args.dry_run:
        print(f"Dry run complete. {changed} file(s) would change.")
    else:
        print(f"Sync complete. {changed} file(s) updated.")


if __name__ == "__main__":
    main()
