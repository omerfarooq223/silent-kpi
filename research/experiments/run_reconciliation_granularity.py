"""Repeat six reported revenue workloads with cumulative exact reconciliations."""

from collections import Counter
from contextlib import closing
from dataclasses import asdict, replace
import json
from statistics import median

import duckdb
import ortools

from research.experiments.run_reviewer_replays import (
    ARCHIVE,
    MANIFESTS,
    SEEDS,
    serialized_outcome,
    write_json,
)
from research.faults.grammar import FaultGrammar
from research.method.v2_structure_aware import run_v2_structure_aware
from research.schemas.warehouse import WarehouseSpec, build_clean_warehouse
from research.workloads.specs import WorkloadSpec

WORKLOADS = {
    "benchmark": ("ds_margin_tight", "ds_dup_omit"),
    "retail": ("olist_rank_cat", "olist_shift", "uci_dup_1m", "uci_shift_2m"),
}
LEVELS = {
    "global": {},
    "category": {"preserve_category_balance": True},
    "store": {"preserve_category_balance": True, "preserve_store_balance": True},
    "store_month": {
        "preserve_category_balance": True,
        "preserve_store_balance": True,
        "preserve_store_month_balance": True,
    },
}
BUDGET_SEC = 8.0


def load_configurations(suite, workload_ids):
    configs = {}
    seeds = {key: set() for key in workload_ids}
    with (ARCHIVE / f"{suite}.jsonl").open() as records:
        for line in records:
            row = json.loads(line)
            config = row["config"]
            key = config["workload"]["workload_id"]
            if (
                key not in workload_ids
                or config["memory_probe"]
                or row["result"]["method"] != "v2_structure"
            ):
                continue
            triple = (config["warehouse"], config["workload"], config["grammar"])
            assert configs.setdefault(key, triple) == triple
            seeds[key].add(config["options"]["seed"])
    assert all(found == set(SEEDS) for found in seeds.values()), seeds
    return configs


def main():
    runs = []
    for suite, workload_ids in WORKLOADS.items():
        configs = load_configurations(suite, workload_ids)
        for key in workload_ids:
            warehouse, workload, grammar = configs[key]
            original = WorkloadSpec(**workload)
            assert original.query_template == "store_rev"
            assert original.validation_tier == "schema_balancing"
            assert original.eta_cents == 0 and not original.preserve_store_balance
            base = replace(original, preserve_category_balance=False)
            with closing(build_clean_warehouse(WarehouseSpec(**warehouse))) as con:
                con.execute("SET threads = 1")
                outside_month = con.execute(
                    """SELECT COUNT(*) FROM DimDate
                       WHERE calendar_month = ? AND date_key NOT BETWEEN ? AND ?""",
                    [base.target_month, base.window_start_date_key, base.window_end_date_key],
                ).fetchone()[0]
                assert outside_month == 0, key
                for index, seed in enumerate(SEEDS):
                    # Rotate the order of levels across paired seeds.
                    levels = list(LEVELS)
                    shift = index % len(levels)
                    for level in levels[shift:] + levels[:shift]:
                        wl = replace(base, **LEVELS[level])
                        metrics = {}
                        result = run_v2_structure_aware(
                            con, wl, FaultGrammar(**grammar), seed=seed,
                            time_budget_sec=BUDGET_SEC, metrics_out=metrics,
                        )
                        if result.found:
                            assert result.verification.max_h_diff == 0
                        runs.append({
                            "suite": suite,
                            "warehouse": warehouse,
                            "workload": asdict(wl),
                            "grammar": grammar,
                            "seed": seed,
                            "level": level,
                            "result": serialized_outcome(result),
                            "metrics": metrics,
                        })
                print(f"{key}: {len(SEEDS) * len(LEVELS)} runs", flush=True)

    assert len(runs) == sum(map(len, WORKLOADS.values())) * len(SEEDS) * len(LEVELS)
    summary = {}
    for level in LEVELS:
        results = [row["result"] for row in runs if row["level"] == level]
        verified = Counter(
            row["workload"]["workload_id"] for row in runs
            if row["level"] == level and row["result"]["found"]
        )
        summary[level] = {
            "runs": len(results),
            "verified": sum(verified.values()),
            "verified_by_cutoff": sum(
                r["found"] and r["time_to_first_sec"] <= BUDGET_SEC for r in results
            ),
            "verified_by_workload": {
                key: verified[key] for keys in WORKLOADS.values() for key in keys
            },
            "median_elapsed_sec": median(r["total_time_sec"] for r in results),
            "statuses": dict(Counter(r["status"] for r in results)),
        }
    assert summary["store_month"]["verified"] == 0
    write_json(MANIFESTS / "reconciliation_granularity.json", {
        "budget_sec": BUDGET_SEC, "duckdb_threads": 1, "cp_sat_workers": 1,
        "duckdb_version": duckdb.__version__, "ortools_version": ortools.__version__,
        "summary": summary, "runs": runs,
    })
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
