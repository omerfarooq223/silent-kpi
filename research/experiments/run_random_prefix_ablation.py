"""Compare ranked prefixes with a seeded shuffle of the same candidate list."""

from contextlib import ExitStack
import json
import sys

import numpy as np
import pandas as pd

from research.experiments.run_ablation_experiments import build_ablation_suite
from research.experiments.run_benchmark import MANIFEST_DIR, _record_row
from research.method.v2_structure_aware import run_v2_structure_aware
from research.workloads.specs import eval_kpi_sql


SEEDS = (11, 22, 33, 44, 55)
BUDGET_SEC = 8.0


def summarize(runs):
    ranked = runs[runs.method == "v2_structure"].set_index(["workload_id", "seed"])
    random = runs[runs.method == "v2_random_prefix"].set_index(["workload_id", "seed"])
    if not ranked.index.equals(random.index):
        raise ValueError("Incomplete or misaligned pairs")
    if not ranked.prefix_schedule.equals(random.prefix_schedule) or not ranked.projected_rows.equals(random.projected_rows):
        raise ValueError("Candidate pool or prefix schedule differs within a pair")

    # Report the deliberate infeasible control separately from discovery comparisons.
    tested = ranked.index.get_level_values("workload_id") != "ds_infeasible"
    control = runs[runs.workload_id == "ds_infeasible"].groupby("method").status.value_counts()
    ranked, random = ranked.loc[tested], random.loc[tested]
    ratio = random.total_time_sec / ranked.total_time_sec
    capped_ratio = random.total_time_sec.clip(upper=BUDGET_SEC) / ranked.total_time_sec.clip(upper=BUDGET_SEC)
    by_workload = capped_ratio.groupby(level="workload_id", sort=False)
    blocks = np.stack([group.to_numpy() for _, group in by_workload])
    rng = np.random.default_rng(42)
    resampled = blocks[rng.integers(0, len(blocks), size=(2000, len(blocks)))]
    ci_low, ci_high = np.quantile(np.median(resampled, axis=(1, 2)), [0.025, 0.975])

    def method_summary(arm):
        found = arm.sql_verified
        by_deadline = found & (arm.time_to_first_sec <= BUDGET_SEC)
        return {
            "verified_at_run_end": int(found.sum()),
            "verified_by_deadline": int(by_deadline.sum()),
            "first_prefix_by_deadline": int((by_deadline & arm.prefix_stage.eq(1)).sum()),
            "full_pool_by_deadline": int((by_deadline & arm.prefix_stage.eq(arm.scheduled_attempts)).sum()),
            "status_counts": arm.status.value_counts().to_dict(),
            "median_elapsed_sec": float(arm.total_time_sec.median()),
            "elapsed_iqr_sec": float(arm.total_time_sec.quantile(0.75) - arm.total_time_sec.quantile(0.25)),
        }

    both = ranked.sql_verified & random.sql_verified
    delta = random.loc[both, "edit_cost"] - ranked.loc[both, "edit_cost"]
    workload_rows = {}
    for workload in ranked.index.get_level_values("workload_id").unique():
        workload_rows[workload] = {
            "fault": ranked.loc[workload, "fault_op"].iloc[0],
            "ranked": method_summary(ranked.loc[workload]),
            "random": method_summary(random.loc[workload]),
        }
    return {
        "total_pairs": len(runs) // 2,
        "discovery_pairs": len(ranked),
        "workloads": len(workload_rows),
        "seeds": SEEDS,
        "budget_sec": BUDGET_SEC,
        "duckdb_threads": int(runs.duckdb_threads.iloc[0]),
        "cp_sat_workers": 1,
        "ranked": method_summary(ranked),
        "random": method_summary(random),
        "infeasible_control": {
            method: arm.droplevel(0).to_dict() for method, arm in control.groupby(level=0)
        },
        "median_random_to_ranked_elapsed_ratio": float(ratio.median()),
        "median_capped_ratio": float(capped_ratio.median()),
        "workload_bootstrap_ci95_capped_ratio": [float(ci_low), float(ci_high)],
        "capped_elapsed_wins": {
            "ranked": int((capped_ratio > 1).sum()),
            "random": int((capped_ratio < 1).sum()),
            "ties": int((capped_ratio == 1).sum()),
        },
        "matched_costs": {
            "pairs": int(both.sum()),
            "equal": int((delta == 0).sum()),
            "ranked_lower": int((delta > 0).sum()),
            "random_lower": int((delta < 0).sum()),
        },
        "by_workload": workload_rows,
    }


def main():
    rows = []
    with ExitStack() as stack:
        suite = build_ablation_suite(stack)
        for workload_index, (con, benchmark, n_rows, wl, grammar, regime) in enumerate(suite):
            con.execute("SET threads=1")
            threads = con.execute("SELECT current_setting('threads')").fetchone()[0]
            n_groups = len(eval_kpi_sql(con, wl))
            for seed_index, seed in enumerate(SEEDS):
                # Alternate which arm runs first within and across workloads.
                random_first = (workload_index + seed_index) % 2 == 1
                pair = []
                for shuffled in (random_first, not random_first):
                    name = "v2_random_prefix" if shuffled else "v2_structure"
                    metrics = {}
                    outcome = run_v2_structure_aware(
                        con, wl, grammar, seed=seed, time_budget_sec=BUDGET_SEC,
                        method_label=name, metrics_out=metrics, randomize_prefix_order=shuffled,
                    )
                    row = _record_row(
                        f"{wl.workload_id}-{seed}-{name}", seed, benchmark, n_rows, n_groups,
                        wl, regime, grammar.allowed_ops[0], grammar.max_edit_cost, BUDGET_SEC, outcome,
                    )
                    schedule = metrics.get("prefix_schedule", [])
                    row.update(
                        run_order=len(pair) + 1, duckdb_threads=threads, projected_rows=metrics.get("projected_rows"),
                        prefix_schedule=json.dumps(schedule), scheduled_attempts=len(schedule),
                        prefix_stage=metrics.get("prefix_stage"), prefix_rows=metrics.get("prefix_rows"),
                    )
                    pair.append(row)
                rows.extend(reversed(pair) if random_first else pair)
            print(f"Completed {wl.workload_id}", file=sys.stderr, flush=True)
    runs = pd.DataFrame(rows)
    summary = summarize(runs)
    runs.to_csv(MANIFEST_DIR / "random_prefix_runs.csv", index=False)
    with (MANIFEST_DIR / "random_prefix_summary.json").open("w") as handle:
        json.dump(summary, handle, indent=2)
        handle.write("\n")


if __name__ == "__main__":
    main()
