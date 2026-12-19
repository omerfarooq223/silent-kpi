"""Self-contained Kaggle/Colab spillover script for large TPC-DS scale factors (SF >= 5).

Note: Per AGENTS.md Section 5, do NOT mix timings from Kaggle/Colab into local M2
head-to-head latency tables. Run all compared methods on the same host for any
given table or figure.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import time
import pandas as pd

from research.baselines.v0_mutations import run_v0_baseline
from research.baselines.v1_generic_solver import run_v1_cpsat
from research.faults.grammar import FaultGrammar
from research.method.v2_structure_aware import run_v2_structure_aware
from research.schemas.warehouse import WarehouseSpec, build_clean_warehouse
from research.workloads.specs import WorkloadSpec, eval_kpi_sql, pick_default_months


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sf", type=float, default=5.0)
    ap.add_argument("--max-rows", type=int, default=150000)
    ap.add_argument("--out-csv", type=Path, default=Path("kaggle_large_runs.csv"))
    args = ap.parse_args()

    con = build_clean_warehouse(WarehouseSpec("tpcds", scale_factor=args.sf, seed=42, max_fact_rows=args.max_rows))
    m1, m2, d1, d2 = pick_default_months(con)
    wl0 = WorkloadSpec(f"kaggle_sf{args.sf}", "store_rev", "threshold_ge", m2, m1, d1, d2)
    kpi = eval_kpi_sql(con, wl0)
    top_s, top_v = max(kpi.items(), key=lambda kv: kv[1])
    wl = WorkloadSpec(**{**wl0.__dict__, "target_group": top_s, "threshold_cents": int(top_v * 0.985), "validation_tier": "schema_balancing"})
    gram = FaultGrammar(("reassign_store",), max_edit_cost=15)

    rows = []
    for seed in (11, 22, 33):
        for name, fn in (("v0_targeted", run_v0_baseline), ("v1_cpsat", run_v1_cpsat), ("v2_structure", run_v2_structure_aware)):
            t0 = time.perf_counter()
            if name == "v0_targeted":
                out = fn(con, wl, gram, variant="v0_targeted", seed=seed, time_budget_sec=20.0)
            else:
                out = fn(con, wl, gram, seed=seed, time_budget_sec=20.0)
            rows.append({
                "sf": args.sf,
                "max_rows": args.max_rows,
                "seed": seed,
                "method": out.method,
                "found": out.found,
                "valid": bool(out.verification.valid) if out.verification else False,
                "time_sec": round(out.total_time_sec, 4),
                "edit_cost": out.verification.edit_cost if out.verification else None,
                "status": out.status,
            })
    pd.DataFrame(rows).to_csv(args.out_csv, index=False)
    print("Saved Kaggle large-scale manifest to", args.out_csv)


if __name__ == "__main__":
    main()
