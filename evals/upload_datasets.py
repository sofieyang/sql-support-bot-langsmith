"""
Upload all JSONL datasets in datasets/ to LangSmith.

SAFETY-FIRST: this script will NEVER mutate a pre-existing dataset by default.
- If a target dataset name does not exist in LangSmith, it is created.
- If a target dataset name DOES already exist, the script aborts with a
  clear message. You must explicitly opt in with --update to overwrite,
  and the script still refuses to touch any dataset it did not create
  itself (identified by a marker in the dataset's description) unless you
  also pass --force.

Use --dry-run to preview what would happen without making any changes.

Usage:
    python -m evals.upload_datasets                       # create-only (safe)
    python -m evals.upload_datasets --dry-run             # preview, no writes
    python -m evals.upload_datasets --update              # overwrite OUR datasets
    python -m evals.upload_datasets auth_required out_of_scope --update
    python -m evals.upload_datasets --update --force      # last-resort: overwrite ANY dataset
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from langsmith import Client

load_dotenv()

DATASETS_DIR = Path(__file__).resolve().parent.parent / "datasets"
DEFAULT_PREFIX = "sql-bot-"

# Marker we put in every dataset description we create. The script refuses
# to overwrite a dataset whose description does NOT start with this string,
# unless --force is passed. This is the guardrail against wiping unrelated
# datasets that happen to share a name.
MANAGED_MARKER = "[managed-by:sql-bot-evals]"


def mask_api_key(key: str | None) -> str:
    if not key:
        return "(none)"
    if len(key) <= 14:
        return key[:4] + "..."
    return f"{key[:8]}...{key[-4:]}"


def fetch_workspace_identity(client: Client) -> dict:
    """Hit LangSmith's REST API directly to identify which org + workspace this
    API key resolves to. The Python SDK doesn't expose this, but the URLs in
    the LangSmith UI include both IDs, so printing them lets you cross-check
    against your browser.
    """
    import requests
    api_key = os.environ.get("LANGSMITH_API_KEY", "")
    headers = {"x-api-key": api_key}
    out: dict = {}
    try:
        r = requests.get(f"{client.api_url}/orgs/current", headers=headers, timeout=10)
        if r.ok:
            o = r.json()
            out["org_id"] = o.get("id")
            out["org_name"] = o.get("display_name")
    except Exception:  # noqa: BLE001
        pass
    try:
        r = requests.get(f"{client.api_url}/workspaces", headers=headers, timeout=10)
        if r.ok:
            workspaces = r.json()
            if workspaces:
                w = workspaces[0]
                out["workspace_id"] = w.get("id")
                out["workspace_name"] = w.get("display_name")
                out["workspace_count"] = len(workspaces)
    except Exception:  # noqa: BLE001
        pass
    return out


def print_workspace_info(client: Client, *, list_datasets: bool = False) -> int:
    """Print which LangSmith workspace we're about to write to, and return the
    current dataset count so the caller can sanity-check before mutating.

    This is the most important guardrail: if the count or workspace name is
    different from what you expect, ABORT — you're probably authenticated
    against the wrong workspace.
    """
    api_url = client.api_url
    api_key_masked = mask_api_key(os.environ.get("LANGSMITH_API_KEY"))
    project = os.environ.get("LANGSMITH_PROJECT", "(unset)")
    identity = fetch_workspace_identity(client)
    org_id = identity.get("org_id", "?")
    workspace_id = identity.get("workspace_id", "?")

    try:
        all_datasets = list(client.list_datasets(limit=500))
    except Exception as e:  # noqa: BLE001
        print(f"  (could not list datasets: {e})")
        all_datasets = []

    print("LangSmith target:")
    print(f"  api_url:         {api_url}")
    print(f"  api_key:         {api_key_masked}")
    print(f"  organization:    {identity.get('org_name', '?')}  (id: {org_id})")
    print(f"  workspace:       {identity.get('workspace_name', '?')}  (id: {workspace_id})")
    print(f"  tracing project: {project}  (datasets are workspace-scoped, not project-scoped)")
    if org_id != "?":
        print(f"  UI URL:          https://smith.langchain.com/o/{org_id}/datasets")
        print(f"  ^ open this in your browser. If it's blank or different from what you expect,")
        print(f"    you're logged into a different LangSmith account in the UI than this API key.")
    print(f"  existing datasets in this workspace: {len(all_datasets)}")

    if list_datasets and all_datasets:
        print()
        print(f"  {'name':<55} {'examples':>10}  {'created':<19}  id")
        print(f"  {'-' * 55} {'-' * 10}  {'-' * 19}  {'-' * 8}")
        for d in sorted(all_datasets, key=lambda x: x.name):
            n = getattr(d, "example_count", None) or 0
            created = str(d.created_at)[:19] if d.created_at else ""
            print(f"  {d.name:<55} {n:>10}  {created:<19}  {str(d.id)[:8]}")
    elif all_datasets:
        sample_names = sorted(d.name for d in all_datasets)[:5]
        suffix = ", ..." if len(all_datasets) > len(sample_names) else ""
        print(f"  first few names: {', '.join(sample_names)}{suffix}")
        print(f"  (re-run with --list to see all {len(all_datasets)} dataset names)")

    print()
    return len(all_datasets)


def confirm_workspace(dataset_count: int, *, assume_yes: bool, dry_run: bool) -> None:
    """Pause before any destructive run unless --yes was passed."""
    if dry_run or assume_yes:
        return
    answer = input(
        f"About to write to the workspace shown above ({dataset_count} existing datasets). "
        f"Continue? [y/N]: "
    ).strip().lower()
    if answer not in ("y", "yes"):
        print("Aborted by user.")
        sys.exit(0)


def load_jsonl(path: Path) -> list[dict]:
    examples = []
    with open(path) as f:
        for i, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as e:
                raise ValueError(f"{path.name} line {i}: invalid JSON ({e})") from e
            examples.append(row)
    return examples


def is_managed(description: str | None) -> bool:
    return bool(description) and description.startswith(MANAGED_MARKER)


def plan_action(client: Client, dataset_name: str, *, update: bool, force: bool) -> tuple[str, str]:
    """Decide what we're going to do for this dataset name.

    Returns (action, reason).
    action ∈ {"create", "update", "skip", "abort"}.
    """
    if not client.has_dataset(dataset_name=dataset_name):
        return ("create", "does not exist yet")

    existing = client.read_dataset(dataset_name=dataset_name)
    managed = is_managed(existing.description)

    if not update:
        return (
            "skip",
            "already exists; pass --update to replace its examples"
            + ("" if managed else " (this dataset was NOT created by this script)"),
        )

    if managed:
        return ("update", "managed by this script — safe to replace examples")

    if force:
        return (
            "update",
            "NOT managed by this script — overwriting because --force was passed",
        )

    return (
        "abort",
        "exists but was NOT created by this script. "
        "Refusing to overwrite. Either choose a different --prefix, "
        "delete it manually in LangSmith, or pass --force to overwrite.",
    )


def execute(
    client: Client,
    jsonl_path: Path,
    dataset_name: str,
    action: str,
) -> None:
    rows = load_jsonl(jsonl_path)
    if not rows:
        print(f"  skip (empty file): {jsonl_path.name}")
        return

    if action == "create":
        new = client.create_dataset(
            dataset_name=dataset_name,
            description=(
                f"{MANAGED_MARKER} SQL support bot eval dataset — "
                f"see datasets/{jsonl_path.name}"
            ),
        )
        dataset_id = new.id
    elif action == "update":
        existing = client.read_dataset(dataset_name=dataset_name)
        for ex in client.list_examples(dataset_id=existing.id):
            client.delete_example(example_id=ex.id)
        dataset_id = existing.id
    else:
        return

    client.create_examples(
        dataset_id=dataset_id,
        examples=[
            {
                "inputs": row["inputs"],
                "outputs": row.get("outputs", {}),
                "metadata": row.get("metadata", {}),
            }
            for row in rows
        ],
    )
    print(f"  {action}d: {dataset_name} ({len(rows)} examples)")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "datasets",
        nargs="*",
        help="Dataset filenames (without .jsonl). If empty, processes all.",
    )
    parser.add_argument(
        "--prefix",
        default=DEFAULT_PREFIX,
        help=f"Prefix for LangSmith dataset names (default: '{DEFAULT_PREFIX}'). "
             "Use a custom prefix to keep these datasets cleanly namespaced.",
    )
    parser.add_argument(
        "--update",
        action="store_true",
        help="Allow overwriting existing datasets that this script created. "
             "Without this flag, existing datasets are skipped (safe default).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="DANGEROUS: also overwrite datasets that this script did NOT create. "
             "Requires --update.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would happen without making any changes.",
    )
    parser.add_argument(
        "-y", "--yes",
        action="store_true",
        help="Skip the workspace-confirmation prompt. Use in CI / scripts.",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="Print every dataset in the workspace (name, example count, created, id) "
             "and exit without uploading anything. Use this to audit what's already there.",
    )
    args = parser.parse_args()

    if args.force and not args.update:
        parser.error("--force requires --update")

    if not args.prefix:
        parser.error(
            "--prefix may not be empty. Datasets need a namespace to avoid "
            "collisions with unrelated work in your LangSmith workspace."
        )

    client = Client()
    dataset_count = print_workspace_info(client, list_datasets=args.list)

    if args.list:
        return

    if args.datasets:
        files = [DATASETS_DIR / f"{name}.jsonl" for name in args.datasets]
        missing = [f for f in files if not f.exists()]
        if missing:
            raise SystemExit("Not found: " + ", ".join(str(f) for f in missing))
    else:
        files = sorted(DATASETS_DIR.glob("*.jsonl"))

    print(f"Planning {len(files)} dataset(s) with prefix '{args.prefix}':")
    print(f"  mode: {'DRY-RUN' if args.dry_run else 'LIVE'}, "
          f"update={args.update}, force={args.force}\n")

    plans: list[tuple[Path, str, str, str]] = []
    has_abort = False
    for path in files:
        name = f"{args.prefix}{path.stem}"
        action, reason = plan_action(
            client, name, update=args.update, force=args.force,
        )
        plans.append((path, name, action, reason))
        marker = {"create": "+", "update": "~", "skip": "-", "abort": "!"}[action]
        print(f"  {marker} {action:6}  {name:40}  {reason}")
        if action == "abort":
            has_abort = True

    if has_abort:
        print(
            "\nERROR: one or more datasets cannot be processed safely. "
            "See messages above. No changes were made."
        )
        sys.exit(2)

    if args.dry_run:
        print("\nDry run complete — no changes made.")
        return

    will_mutate = any(action in ("create", "update") for _, _, action, _ in plans)
    if will_mutate:
        confirm_workspace(dataset_count, assume_yes=args.yes, dry_run=args.dry_run)

    print("\nExecuting...")
    for path, name, action, _ in plans:
        if action in ("create", "update"):
            execute(client, path, name, action)

    print("\nDone. View datasets at https://smith.langchain.com/")


if __name__ == "__main__":
    main()
