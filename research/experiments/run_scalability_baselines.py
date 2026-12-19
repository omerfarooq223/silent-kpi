"""Scalability and boundary-swap experiments:
1. Strong projected/hinted V1 baselines (V1+DepProj, V1+DepProj+CapPrune, V1+DepProj+Hints) vs V2 on 1M-row NYC TLC & UK Land Registry workloads (5 seeds, 8.0s budget).
2. Count-preserving cross-month date-swap test (2 unequal-value rows swapped across month boundary in the same store -> zero boundary_flux count delta, yet KPI flips).
"""

from __future__ import annotations

import json
import time
import pandas as pd

from research.experiments.run_benchmark import MANIFEST_DIR
from research.experiments.run_mixed_and_flux import _eval_boundary_flux_guard
from research.faults.grammar import EditOp, FaultGrammar
from research.method.assertion_synthesis import derive_supplemental_suite, evaluate_supplemental_sql
from research.method.v2_structure_aware import run_v2_structure_aware
from research.schemas.warehouse import WarehouseSpec, build_clean_warehouse
from research.verifier.duckdb_verifier import verify_edits_duckdb
from research.workloads.specs import WorkloadSpec, eval_kpi_sql


def main() -> None:
    seeds = [11, 22, 33, 44, 55]
    budget = 8.0
    t0 = time.perf_counter()

    print("[1/2] Loading 1M NYC TLC and 1.004M UK Land Registry warehouses...")
    con_nyc = build_clean_warehouse(WarehouseSpec("nyc_tlc", seed=42, max_fact_rows=1_000_000))
    con_uk = build_clean_warehouse(WarehouseSpec("uk_land_registry"))

    wl_nyc = WorkloadSpec(
        "nyc_full_1m", "store_rev", "pairwise_rank", 202512, 202511, 20251001, 20260131,
        target_group="230_Times_Sq_Theatre_District", compare_group="236_Upper_East_Side_North",
        validation_tier="schema_balancing",
    )
    wl_uk = WorkloadSpec(
        "uk_full_1m", "store_rev", "pairwise_rank", 202512, 202511, 20250101, 20251231,
        target_group="SURREY", compare_group="ESSEX", validation_tier="schema_balancing",
    )
    gram = FaultGrammar(("reassign_store",), max_edit_cost=10)

    variants = [
        ("V1+DepProj", dict(use_dep_proj=True, use_cap_prune=False, use_prefix_pool=False, use_hints=False)),
        ("V1+DepProj+CapPrune", dict(use_dep_proj=True, use_cap_prune=True, use_prefix_pool=False, use_hints=False)),
        ("V1+DepProj+Hints", dict(use_dep_proj=True, use_cap_prune=True, use_prefix_pool=False, use_hints=True)),
        ("V2", dict(use_dep_proj=True, use_cap_prune=True, use_prefix_pool=True, use_hints=False)),
    ]

    rows = []
    for label, con_obj, wl in [("nyc_full_1m", con_nyc, wl_nyc), ("uk_full_1m", con_uk, wl_uk)]:
        for vname, kw in variants:
            for s in seeds:
                met = {}
                out = run_v2_structure_aware(con_obj, wl, gram, seed=s, time_budget_sec=budget, metrics_out=met, method_label=vname, **kw)
                rows.append({
                    "workload_id": label, "variant": vname, "seed": s,
                    "succ": bool(out.found), "status": out.status,
                    "total_sec": round(out.total_time_sec, 4),
                    "vars": int(met.get("n_solver_vars", 0)),
                    "cost": int(out.verification.edit_cost) if out.found else None,
                })
            sub = [r for r in rows if r["workload_id"] == label and r["variant"] == vname]
            print(f"  {label} | {vname}: succ={sum(r['succ'] for r in sub)}/5, med_t={pd.Series([r['total_sec'] for r in sub]).median():.3f}s, vars={sub[0]['vars']}")

    # [2/2] Count-preserving cross-month boundary swap test
    print("\n[2/2] Testing count-preserving cross-month boundary date swap (same store)...")
    # Find 1 high-value Dec 29..31 row in 161_Midtown_Center and 1 low-value Jan 1..3 row in 161_Midtown_Center
    kn01 = eval_kpi_sql(con_nyc, WorkloadSpec("n01", "store_rev", "threshold_ge", 202601, 202512, 20251201, 20260131))
    mid_jan = kn01["161_Midtown_Center"]
    # High-value Jan 1..3 row moved to Dec 31, and low-value Dec 29..31 row moved to Jan 1 -> net boundary count delta = 0 in BOTH months!
    hi_jan = con_nyc.execute("""
        SELECT f.row_id, f.date_key, f.sales_cents FROM FactSales f
        JOIN DimStore s ON f.store_key=s.store_key
        WHERE s.store_id='161_Midtown_Center' AND f.date_key BETWEEN 20260101 AND 20260103
        ORDER BY f.sales_cents DESC LIMIT 1
    """).fetchone()
    lo_dec = con_nyc.execute("""
        SELECT f.row_id, f.date_key, f.sales_cents FROM FactSales f
        JOIN DimStore s ON f.store_key=s.store_key
        WHERE s.store_id='161_Midtown_Center' AND f.date_key BETWEEN 20251229 AND 20251231
        ORDER BY f.sales_cents ASC LIMIT 1
    """).fetchone()
    net_drop = int(hi_jan[2]) - int(lo_dec[2])
    wl_swap = WorkloadSpec(
        "nyc_1m_count_preserving_swap", "store_rev", "threshold_ge", 202601, 202512, 20251201, 20260131,
        threshold_cents=int(mid_jan - net_drop + 1), target_group="161_Midtown_Center", validation_tier="schema_balancing",
    )
    swap_edits = [
        EditOp("date_shift", int(hi_jan[0]), new_date_key=int(lo_dec[1])),
        EditOp("date_shift", int(lo_dec[0]), new_date_key=int(hi_jan[1])),
    ]
    ver = verify_edits_duckdb(con_nyc, wl_swap, FaultGrammar(("date_shift",), max_date_shift_days=3, max_edit_cost=4), swap_edits)
    s3 = derive_supplemental_suite(con_nyc, wl_swap, max_store_share_rel_shift=0.025)
    det3, trigs3, _ = evaluate_supplemental_sql(con_nyc, wl_swap, s3, edits=swap_edits)
    det4, _ = _eval_boundary_flux_guard(con_nyc, wl_swap, edits=swap_edits)

    swap_summary = {
        "hi_jan_row": {"row_id": int(hi_jan[0]), "date_key": int(hi_jan[1]), "sales_cents": int(hi_jan[2])},
        "lo_dec_row": {"row_id": int(lo_dec[0]), "date_key": int(lo_dec[1]), "sales_cents": int(lo_dec[2])},
        "net_jan_revenue_drop_cents": net_drop,
        "duckdb_verified_witness": bool(ver.valid),
        "max_h_diff": int(ver.max_h_diff),
        "det_3rule": bool(det3),
        "det_4rule_flux": bool(det4),
        "evaded_all_4_guards": bool(ver.valid and not det3 and not det4),
    }
    print("Count-preserving swap result:", json.dumps(swap_summary, indent=2))

    df = pd.DataFrame(rows)
    df.to_csv(MANIFEST_DIR / "million_row_baselines.csv", index=False)
    agg = df.groupby(["workload_id", "variant"]).agg(
        succ_rate=("succ", "mean"),
        med_sec=("total_sec", "median"),
        vars=("vars", "first"),
        med_cost=("cost", "median"),
    ).reset_index().to_dict(orient="records")
    out_json = {"wall_sec": round(time.perf_counter() - t0, 2), "million_row_baselines": agg, "count_preserving_swap": swap_summary}
    (MANIFEST_DIR / "scalability_baselines.json").write_text(json.dumps(out_json, indent=2))
    con_nyc.close(); con_uk.close()


if __name__ == "__main__":
    main()
