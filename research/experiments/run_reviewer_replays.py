"""Rerun the manuscript's historical experiments and retain DuckDB-verified edits."""

from __future__ import annotations

import argparse
import inspect
import json
import shutil
import sys
import tempfile
import tracemalloc
from contextlib import ExitStack, closing
from dataclasses import asdict
from functools import wraps
from pathlib import Path
from unittest.mock import patch

from research.baselines.v0_mutations import SearchOutcome
from research.baselines.v1_generic_solver import run_v1_cpsat
from research.experiments import run_ablation_experiments as ablation
from research.experiments import run_benchmark as benchmark
from research.experiments import run_extended_experiments as extended
from research.experiments import run_extensions_benchmark as extensions
from research.experiments import run_mixed_and_flux as mixed
from research.experiments import run_random_prefix_ablation as prefix_order
from research.experiments import run_realworld_benchmark as retail
from research.experiments import run_recent_realworld_experiments as recent
from research.experiments import run_scalability_baselines as scalability
from research.experiments.run_manuscript_probes import load_inventory
from research.faults.grammar import EditOp, FaultGrammar
from research.schemas.warehouse import WarehouseSpec, build_clean_warehouse
from research.verifier.duckdb_verifier import VerificationResult, verify_edits_duckdb
from research.workloads.specs import WorkloadSpec

MANIFESTS = Path(__file__).resolve().parent / "manifests"
ARCHIVE = MANIFESTS / "reviewer_replays"
SEEDS = [11, 22, 33, 44, 55]
SUITES = {
    "benchmark": benchmark,
    "benchmark_extensions": extensions,
    "retail": retail,
    "recent": recent,
    "ablation_and_exact": ablation,
    "extended": extended,
    "mixed_and_flux": mixed,
    "million_row": scalability,
    "prefix_order": prefix_order,
}
SEARCHES = (
    "run_v0_baseline",
    "run_v1_cpsat",
    "run_v2_structure_aware",
    "run_v3_exact",
    "run_greedy_conserv",
    "run_joint_v1",
    "run_joint_v2",
)


def write_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n")
    temporary.replace(path)


class RunArchive:
    """Append completed calls and reuse matching records when a suite is resumed."""

    def __init__(self, path):
        self.path = path
        self.rows = []
        self.cursor = 0
        if path.exists():
            with path.open("rb+") as handle:
                while line := handle.readline():
                    if not line.endswith(b"\n"):
                        handle.seek(-len(line), 1)
                        handle.truncate()
                        break
                    self.rows.append(json.loads(line))

    def previous(self, config):
        if self.cursor == len(self.rows):
            return None
        row = self.rows[self.cursor]
        if row["config"] != config:
            raise ValueError(
                f"Replay configuration changed at {self.path}:{self.cursor + 1}"
            )
        self.cursor += 1
        return row

    def append(self, row):
        assert self.cursor == len(self.rows)
        with self.path.open("a") as handle:
            handle.write(json.dumps(row, allow_nan=False) + "\n")
        self.rows.append(row)
        self.cursor += 1
        if self.cursor % 25 == 0:
            print(f"{self.path.stem}: {self.cursor} archived calls", flush=True)


def serialized_outcome(outcome):
    verified = bool(outcome.verification and outcome.verification.valid)
    if outcome.found != verified or (verified and not outcome.edits):
        raise ValueError(f"Inconsistent verified outcome from {outcome.method}")
    record = asdict(outcome)
    if not verified:
        record["edits"] = []
    return record


def restore_outcome(record):
    verification = record["verification"]
    return SearchOutcome(
        **{
            **record,
            "verification": VerificationResult(**verification)
            if verification
            else None,
            "edits": [EditOp(**edit) for edit in record["edits"]],
        }
    )


def capture_search(fn, archive, warehouses):
    signature = inspect.signature(fn)

    @wraps(fn)
    def wrapped(con, workload, grammar, *args, **kwargs):
        bound = signature.bind(con, workload, grammar, *args, **kwargs)
        bound.apply_defaults()
        options = bound.arguments.copy()
        options.pop(next(iter(options)))
        for name in list(options)[:2]:
            options.pop(name)
        metrics = options.pop("metrics_out", None)
        config = {
            "runner": fn.__name__,
            "warehouse": warehouses[con],
            "workload": asdict(workload),
            "grammar": asdict(grammar),
            "options": options,
            "memory_probe": tracemalloc.is_tracing(),
            "duckdb_threads": con.execute(
                "SELECT current_setting('threads')"
            ).fetchone()[0],
        }
        config = json.loads(json.dumps(config))
        if not config["workload"]["preserve_store_month_balance"]:
            del config["workload"]["preserve_store_month_balance"]
        previous = archive.previous(config)
        if previous is not None:
            if metrics is not None:
                metrics.update(previous["metrics"])
            return restore_outcome(previous["result"])
        outcome = fn(con, workload, grammar, *args, **kwargs)
        archive.append(
            {
                "config": config,
                "result": serialized_outcome(outcome),
                "metrics": metrics or {},
            }
        )
        return outcome

    return wrapped


def replay_suite(name):
    module = SUITES[name]
    marker = ARCHIVE / f"{name}.complete.json"
    if marker.exists():
        print(f"{name}: already complete", flush=True)
        return
    archive = RunArchive(ARCHIVE / f"{name}.jsonl")
    warehouses = {}

    def build(spec):
        con = build_clean_warehouse(spec)
        warehouses[con] = asdict(spec)
        return con

    # Historical reporting files are inputs only. The original drivers may
    # generate temporary summaries, but only verified edits are kept here.
    with (
        tempfile.TemporaryDirectory(prefix="jdim-replay-") as scratch,
        ExitStack() as stack,
    ):
        scratch = Path(scratch)
        if hasattr(module, "MANIFEST_DIR"):
            stack.enter_context(patch.object(module, "MANIFEST_DIR", scratch))
        for filename in ("runs.csv", "realworld_runs.csv", "rq4_assertions.csv"):
            shutil.copyfile(MANIFESTS / filename, scratch / filename)
        warehouse_owner = ablation if name == "prefix_order" else module
        stack.enter_context(
            patch.object(warehouse_owner, "build_clean_warehouse", build)
        )
        for method in SEARCHES:
            if hasattr(module, method):
                fn = getattr(module, method)
                stack.enter_context(
                    patch.object(
                        module, method, capture_search(fn, archive, warehouses)
                    )
                )
        if name == "benchmark":
            benchmark.run_scaling_and_main_suite(SEEDS)
            benchmark.run_rq4_heldout_assertions()
        elif name == "mixed_and_flux":
            mixed.main(scratch)
        else:
            module.main()

    if archive.cursor != len(archive.rows):
        raise ValueError(f"Unused replay records in {archive.path}")
    rows = [row for row in archive.rows if not row["config"]["memory_probe"]]
    write_json(
        marker,
        {
            "search_calls": len(rows),
            "verified_edit_lists": sum(row["result"]["found"] for row in rows),
            "memory_probe_calls": len(archive.rows) - len(rows),
        },
    )
    print(f"{name}: complete", flush=True)


def run_worker_probe():
    output = MANIFESTS / "reviewer_worker_probe.json"
    if output.exists():
        print("workers: already complete", flush=True)
        return
    row = load_inventory()["ds_rank_catbal"]
    workload = WorkloadSpec(
        **{key: row[key] for key in WorkloadSpec.__dataclass_fields__ if key in row}
    )
    grammar = FaultGrammar(
        **{key: row[key] for key in FaultGrammar.__dataclass_fields__}
    )
    warehouse = WarehouseSpec("tpcds", scale_factor=1.0, seed=42, max_fact_rows=10_000)
    runs = []
    with closing(build_clean_warehouse(warehouse)) as con:
        con.execute("SET threads=1")
        for workers in (1, 8):
            metrics = {}
            outcome = run_v1_cpsat(
                con,
                workload,
                grammar,
                seed=11,
                time_budget_sec=8,
                metrics_out=metrics,
                num_workers=workers,
            )
            if outcome.found:
                replay = verify_edits_duckdb(con, workload, grammar, outcome.edits)
                if not replay.valid:
                    raise ValueError("Worker sensitivity witness failed DuckDB replay")
            runs.append(
                {
                    "cp_sat_workers": workers,
                    "result": serialized_outcome(outcome),
                    "metrics": metrics,
                }
            )
    write_json(
        output,
        {
            "system_info": benchmark._sys_info(),
            "warehouse": asdict(warehouse),
            "workload": asdict(workload),
            "grammar": asdict(grammar),
            "seed": 11,
            "budget_sec": 8,
            "duckdb_threads": 1,
            "runs": runs,
        },
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("targets", nargs="+", choices=["workers", *SUITES])
    args = parser.parse_args()
    ARCHIVE.mkdir(exist_ok=True)
    sys.argv = sys.argv[:1]
    for target in args.targets:
        if target == "workers":
            run_worker_probe()
        else:
            replay_suite(target)


if __name__ == "__main__":
    main()
