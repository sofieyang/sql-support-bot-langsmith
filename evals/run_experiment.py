"""
YAML-driven experiment runner.

Reads an experiment spec (see experiments/*.yaml), then launches one LangSmith
experiment per (variant, dataset) cell. LangSmith's server-side evaluators
(configured on each dataset in the LangSmith UI) fire automatically — we do
NOT pass local evaluator functions.

Usage:
    uv run python -m evals.run_experiment experiments/example-prompt-ab.yaml
    uv run python -m evals.run_experiment experiments/example-prompt-ab.yaml --dry-run
    uv run python -m evals.run_experiment experiments/example-prompt-ab.yaml --variants candidate

Each cell is tagged with metadata:
    experiment:      <yaml name>         (groups all cells of one run)
    variant:         <variant name>      (e.g. baseline, candidate)
    prompt_version:  <resolved hash>     (the actual prompt that ran)
    git_sha:         <current HEAD>      (for branch-based code experiments)
    git_branch:      <variant.branch>    (if declared in YAML)
    dataset:         <dataset name>

Branch-based code experiments:
    Add `branch:` to a variant. The runner validates that the current git HEAD
    matches that branch, otherwise aborts. To run two branches in one YAML:

        git checkout main
        uv run python -m evals.run_experiment spec.yaml --variants baseline
        git checkout feature/x
        uv run python -m evals.run_experiment spec.yaml --variants candidate

    Both halves write into the same MD report (identified by the YAML `name:`).
"""

from __future__ import annotations

import argparse
import importlib
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv
from langsmith import Client, uuid7
from langsmith.run_helpers import get_current_run_tree

load_dotenv()

REPO_ROOT = Path(__file__).resolve().parent.parent
RESULTS_DIR = REPO_ROOT / "experiments" / "results"


# ---------------------------------------------------------------------------
# Spec loading
# ---------------------------------------------------------------------------


def load_spec(path: Path) -> dict[str, Any]:
    with open(path) as f:
        spec = yaml.safe_load(f)
    required = {"name", "datasets", "variants"}
    missing = required - spec.keys()
    if missing:
        raise SystemExit(f"{path}: missing required fields: {sorted(missing)}")
    if not spec["variants"]:
        raise SystemExit(f"{path}: at least one variant required")
    for v in spec["variants"]:
        if "name" not in v or "factory" not in v:
            raise SystemExit(f"{path}: each variant needs 'name' and 'factory' (got {v})")
    return spec


def import_factory(dotted: str):
    if ":" not in dotted:
        raise SystemExit(f"factory '{dotted}' must be 'module:attr'")
    module_name, attr = dotted.split(":", 1)
    return getattr(importlib.import_module(module_name), attr)


def current_git_sha() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], stderr=subprocess.DEVNULL
        ).decode().strip()
    except Exception:
        return "unknown"


def current_git_branch() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], stderr=subprocess.DEVNULL
        ).decode().strip()
    except Exception:
        return "unknown"


# ---------------------------------------------------------------------------
# Target factory
# ---------------------------------------------------------------------------


def make_target(agent, *, experiment_name: str, variant: str, dataset: str):
    def target(inputs: dict[str, Any]) -> dict[str, Any]:
        if "messages" in inputs:
            messages = list(inputs["messages"])
        else:
            messages = [{"role": "user", "content": inputs["question"]}]
        thread_meta = {
            "thread_id": str(uuid7()),
            "session_type": "eval",
            "experiment": experiment_name,
            "variant": variant,
            "dataset": dataset,
        }
        parent = get_current_run_tree()
        if parent is not None:
            parent.add_metadata(thread_meta)
        return agent.invoke({"messages": messages}, config={"metadata": thread_meta})

    return target


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


def build_variant(variant_spec: dict) -> tuple[Any, str]:
    factory = import_factory(variant_spec["factory"])
    ignored = {"name", "factory", "branch"}
    kwargs = {k: v for k, v in variant_spec.items() if k not in ignored}
    result = factory(**kwargs)
    if isinstance(result, tuple) and len(result) == 2:
        return result
    return result, "n/a"


def run_cell(
    client: Client,
    *,
    agent,
    dataset_name: str,
    experiment_name: str,
    variant_name: str,
    prompt_version: str,
    max_concurrency: int,
    git_sha: str,
    git_branch: str,
) -> tuple[str, str] | None:
    """Launch one experiment cell. Returns (resolved_experiment_name, url) or None on skip."""
    if not client.has_dataset(dataset_name=dataset_name):
        print(f"    [SKIP] dataset '{dataset_name}' not found in LangSmith")
        return None

    dataset = client.read_dataset(dataset_name=dataset_name)
    timestamp = time.strftime("%Y%m%d-%H%M%S")
    cell_prefix = f"{experiment_name}-{variant_name}-{dataset_name}-{timestamp}"

    target = make_target(
        agent,
        experiment_name=experiment_name,
        variant=variant_name,
        dataset=dataset_name,
    )

    results = client.evaluate(
        target,
        data=dataset_name,
        experiment_prefix=cell_prefix,
        max_concurrency=max_concurrency,
        metadata={
            "experiment": experiment_name,
            "variant": variant_name,
            "prompt_version": prompt_version,
            "prompt_version_short": (prompt_version or "")[:8] or "n/a",
            "git_sha": git_sha,
            "git_sha_short": git_sha[:8],
            "git_branch": git_branch,
            "dataset": dataset_name,
        },
    )
    resolved = results.experiment_name
    url = f"https://smith.langchain.com/datasets/{dataset.id}/compare?selectedSessions={resolved}"
    print(f"    [OK] {resolved}")
    return (resolved, url)


# ---------------------------------------------------------------------------
# Feedback aggregation + MD report
# ---------------------------------------------------------------------------


def poll_feedback_stats(
    client: Client,
    experiment_name: str,
    timeout: float = 180,
    poll: float = 8,
    stable_for: int = 2,
) -> dict[str, dict]:
    """Poll the experiment's project until feedback stats stabilize.

    Waits until the set of evaluator keys is unchanged for ``stable_for``
    consecutive polls (or until ``timeout``). This avoids returning half-
    populated stats when only the fastest evaluator has finished so far.
    """
    deadline = time.time() + timeout
    last: dict[str, dict] = {}
    last_keys: frozenset = frozenset()
    stable_count = 0
    while time.time() < deadline:
        try:
            proj = client.read_project(project_name=experiment_name, include_stats=True)
            stats = getattr(proj, "feedback_stats", None) or {}
            keys = frozenset(stats.keys())
            if keys and keys == last_keys:
                stable_count += 1
                if stable_count >= stable_for:
                    return stats
            else:
                stable_count = 0
            if keys:
                last = stats
                last_keys = keys
        except Exception:
            pass
        time.sleep(poll)
    return last


def fmt_pct(avg: float | None) -> str:
    if avg is None:
        return "—"
    return f"{avg * 100:.0f}%" if 0 <= avg <= 1 else f"{avg:.2f}"


def write_markdown_report(
    *,
    spec_path: Path,
    spec: dict,
    cells: list[dict],   # [{variant, dataset, experiment, url, stats: {key: {n, avg}}}]
    git_sha: str,
    git_branch: str,
) -> Path:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    out = RESULTS_DIR / f"{spec['name']}-{ts}.md"

    variants = [v["name"] for v in spec["variants"]]
    datasets = spec["datasets"]

    # collect evaluator keys (union across cells)
    keys: set[str] = set()
    for c in cells:
        keys.update(c["stats"].keys())
    keys_sorted = sorted(keys)

    # index cells by (variant, dataset)
    by_cell: dict[tuple[str, str], dict] = {
        (c["variant"], c["dataset"]): c for c in cells
    }

    try:
        spec_display = spec_path.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        spec_display = spec_path.as_posix()

    lines: list[str] = []
    L = lines.append
    L(f"# Experiment: {spec['name']}")
    L("")
    L(f"- Spec: `{spec_display}`")
    L(f"- Run at: {datetime.now(timezone.utc).isoformat(timespec='seconds')}")
    L(f"- Git: `{git_branch}` @ `{git_sha[:8]}`")
    L(f"- Variants: {', '.join(variants)}")
    L(f"- Datasets: {len(datasets)}")
    L("")

    # Comparison section (only if ≥2 variants)
    if len(variants) >= 2 and keys_sorted:
        L("## Comparison (baseline = first variant)")
        L("")
        baseline = variants[0]
        for other in variants[1:]:
            L(f"### {baseline} → {other}")
            L("")
            L("| Dataset | Evaluator | " + f"{baseline} | {other} | Δ |")
            L("|---|---|---|---|---|")
            for d in datasets:
                base_cell = by_cell.get((baseline, d))
                cand_cell = by_cell.get((other, d))
                for k in keys_sorted:
                    b = (base_cell or {}).get("stats", {}).get(k)
                    c = (cand_cell or {}).get("stats", {}).get(k)
                    if not b and not c:
                        continue
                    b_avg = b["avg"] if b else None
                    c_avg = c["avg"] if c else None
                    if b_avg is None or c_avg is None:
                        delta = "—"
                    else:
                        d_pct = (c_avg - b_avg) * 100
                        delta = f"{'+' if d_pct >= 0 else ''}{d_pct:.0f} pts"
                    L(f"| {d} | {k} | {fmt_pct(b_avg)} ({b['n'] if b else 0}) | "
                      f"{fmt_pct(c_avg)} ({c['n'] if c else 0}) | {delta} |")
            L("")

    # Per-variant details
    L("## Per-variant detail")
    L("")
    for v in spec["variants"]:
        vname = v["name"]
        L(f"### Variant: `{vname}`")
        meta = {k: v[k] for k in v if k not in ("name", "factory")}
        if meta:
            L("")
            for k, val in meta.items():
                L(f"- `{k}`: `{val}`")
        L("")
        L("| Dataset | " + " | ".join(keys_sorted) + " | LangSmith |")
        L("|---|" + "|".join(["---"] * (len(keys_sorted) + 1)) + "|")
        for d in datasets:
            cell = by_cell.get((vname, d))
            if not cell:
                L(f"| {d} | " + " | ".join(["—"] * len(keys_sorted)) + " | skipped |")
                continue
            row = [d]
            for k in keys_sorted:
                s = cell["stats"].get(k)
                row.append(f"{fmt_pct(s['avg'])} ({s['n']})" if s else "—")
            row.append(f"[view]({cell['url']})")
            L("| " + " | ".join(row) + " |")
        L("")

    out.write_text("\n".join(lines) + "\n")
    return out


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("spec", type=Path, help="Path to experiment YAML")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--variants",
        nargs="+",
        default=None,
        help="Only run variants whose name matches one of these.",
    )
    parser.add_argument(
        "--no-report",
        action="store_true",
        help="Skip markdown report generation (still runs the experiments).",
    )
    parser.add_argument(
        "--feedback-timeout",
        type=int,
        default=180,
        help="Seconds to wait for server-side evaluators to populate stats (default 180).",
    )
    parser.add_argument(
        "--report-only",
        action="store_true",
        help="Skip running experiments; rebuild the MD report from the most "
             "recent LangSmith projects matching this spec's metadata.",
    )
    args = parser.parse_args()

    spec = load_spec(args.spec)
    name = spec["name"]
    datasets = spec["datasets"]
    all_variants = spec["variants"]
    variants = [
        v for v in all_variants
        if args.variants is None or v["name"] in args.variants
    ]
    if not variants:
        sys.exit(f"No variants matched --variants {args.variants}")

    max_concurrency = spec.get("max_concurrency", 4)
    git_sha = current_git_sha()
    git_branch = current_git_branch()

    print(f"Experiment: {name}")
    print(f"  spec:      {args.spec}")
    print(f"  git:       {git_branch} @ {git_sha[:8]}")
    print(f"  datasets:  {len(datasets)}")
    print(f"  variants:  {len(variants)} ({', '.join(v['name'] for v in variants)})"
          + (f"  [filtered from {len(all_variants)}]" if len(variants) != len(all_variants) else ""))
    print(f"  cells:     {len(variants) * len(datasets)}")
    print()

    # Branch validation: every variant with `branch:` set must match current HEAD
    for v in variants:
        if v.get("branch") and v["branch"] != git_branch:
            sys.exit(
                f"Variant '{v['name']}' declares branch '{v['branch']}' but current branch "
                f"is '{git_branch}'. Check out that branch first, or run with "
                f"--variants to limit execution to the matching variant(s)."
            )

    if args.dry_run:
        for v in variants:
            for d in datasets:
                print(f"  would run: {name}-{v['name']}-{d}")
        return

    client = Client()
    cells: list[dict] = []
    failed_variants: list[tuple[str, str]] = []

    if args.report_only:
        print("Report-only mode: looking up most recent LangSmith projects for this spec.\n")
        for v in variants:
            vname = v["name"]
            for d in datasets:
                # Find the most recent project matching (experiment, variant, dataset).
                match = None
                try:
                    projects = list(client.list_projects(
                        reference_dataset_name=d,
                        metadata={"experiment": name, "variant": vname, "dataset": d},
                        limit=50,
                    ))
                    projects = sorted(
                        projects,
                        key=lambda p: getattr(p, "start_time", None) or "",
                        reverse=True,
                    )
                    match = projects[0] if projects else None
                except Exception as e:  # noqa: BLE001
                    print(f"  [WARN] lookup failed for {vname} × {d}: {e}")

                if match is None:
                    print(f"  [MISS] {vname} × {d} — no matching project")
                    continue

                ds = client.read_dataset(dataset_name=d)
                url = f"https://smith.langchain.com/datasets/{ds.id}/compare?selectedSessions={match.name}"
                cells.append({
                    "variant": vname,
                    "dataset": d,
                    "experiment": match.name,
                    "url": url,
                    "stats": {},
                })
                print(f"  [FOUND] {vname} × {d} → {match.name}")
        print()
        # Fall through to the feedback-polling + report-writing block below,
        # skipping the run-cells loop.
        variants_to_run: list[dict] = []
    else:
        variants_to_run = variants

    for i, v in enumerate(variants_to_run, 1):
        vname = v["name"]
        print(f"[{i}/{len(variants_to_run)}] Building variant '{vname}' (factory={v['factory']})")
        try:
            agent, prompt_version = build_variant(v)
        except Exception as e:  # noqa: BLE001
            msg = f"{type(e).__name__}: {e}"
            print(f"    [FAIL] could not build variant: {msg}")
            failed_variants.append((vname, msg))
            continue
        print(f"    prompt resolved: {(prompt_version or 'n/a')[:8]}")

        for j, d in enumerate(datasets, 1):
            print(f"  [{j}/{len(datasets)}] {vname} × {d}")
            cell_info = run_cell(
                client,
                agent=agent,
                dataset_name=d,
                experiment_name=name,
                variant_name=vname,
                prompt_version=prompt_version or "n/a",
                max_concurrency=max_concurrency,
                git_sha=git_sha,
                git_branch=v.get("branch") or git_branch,
            )
            if cell_info:
                exp_name, url = cell_info
                cells.append({
                    "variant": vname,
                    "dataset": d,
                    "experiment": exp_name,
                    "url": url,
                    "stats": {},  # filled in next step
                })
        print()

    print(f"Launched {len(cells)} experiment(s). Tag: metadata.experiment=\"{name}\"")
    if failed_variants:
        print(f"\n[WARN] {len(failed_variants)} variant(s) failed to build and were skipped:")
        for vn, err in failed_variants:
            print(f"  - {vn}: {err}")

    if args.no_report:
        print("Skipping MD report (--no-report).")
        return

    # Wait for server-side evaluators to populate
    print(f"\nPolling feedback stats (timeout {args.feedback_timeout}s per cell)...")
    for c in cells:
        stats = poll_feedback_stats(client, c["experiment"], timeout=args.feedback_timeout)
        c["stats"] = stats
        n_keys = len(stats)
        print(f"  {c['variant']} × {c['dataset']}: {n_keys} evaluator(s) populated")

    out_path = write_markdown_report(
        spec_path=args.spec,
        spec=spec,
        cells=cells,
        git_sha=git_sha,
        git_branch=git_branch,
    )
    print(f"\nReport written: {out_path.relative_to(REPO_ROOT)}")


if __name__ == "__main__":
    main()
