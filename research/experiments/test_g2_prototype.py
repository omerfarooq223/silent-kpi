"""Gate G2 smoke test: verify SQL witnesses, V0, V1_cpsat vs V1_z3 on synthetic and TPC-DS/TPC-H."""

from __future__ import annotations

import time
from research.baselines.v0_mutations import run_v0_baseline
from research.baselines.v1_generic_solver import run_v1_cpsat, run_v1_z3
from research.faults.grammar import FaultGrammar
from research.schemas.warehouse import WarehouseSpec, build_clean_warehouse
from research.workloads.specs import WorkloadSpec, eval_kpi_sql, pick_default_months


def test_g2_synthetic_and_tpcds_smoke() -> None:
    # 1. Synthetic micro-warehouse check
    con = build_clean_warehouse(WarehouseSpec("synthetic", seed=7, max_fact_rows=32))
    m1, m2, dk_min, dk_max = pick_default_months(con)
    wl_base = WorkloadSpec(
        workload_id="g2_syn",
        query_template="store_rev",
        decision_type="threshold_ge",
        target_month=m1,
        prev_month=None,
        window_start_date_key=dk_min,
        window_end_date_key=dk_max,
    )
    kpi = eval_kpi_sql(con, wl_base)
    top_store, top_val = max(kpi.items(), key=lambda kv: kv[1])
    wl = WorkloadSpec(
        **{
            **wl_base.__dict__,
            "target_group": top_store,
            "threshold_cents": int(top_val - 1500),
            "validation_tier": "schema_balancing",
        }
    )
    gram = FaultGrammar(allowed_ops=("reassign_store",), max_edit_cost=5)

    r_v0 = run_v0_baseline(con, wl, gram, variant="v0_targeted", seed=7, max_candidates=50)
    r_cp = run_v1_cpsat(con, wl, gram, seed=7, time_budget_sec=5.0)
    r_z3 = run_v1_z3(con, wl, gram, seed=7, time_budget_sec=5.0)

    assert r_cp.found and r_cp.verification and r_cp.verification.valid
    assert r_z3.found and r_z3.verification and r_z3.verification.valid
    assert r_v0.found and r_v0.verification and r_v0.verification.valid

    # 2. Check TPC-DS SF=1.0 (multi-store, 3-month active slice) timing gap between V1_cpsat and V1_z3
    con_ds = build_clean_warehouse(WarehouseSpec("tpcds", scale_factor=1.0, seed=42, max_fact_rows=8000))
    m1_ds, m2_ds, dk_min_ds, dk_max_ds = pick_default_months(con_ds)
    wl_ds_base = WorkloadSpec(
        workload_id="g2_tpcds",
        query_template="store_rev",
        decision_type="threshold_ge",
        target_month=m2_ds,
        prev_month=m1_ds,
        window_start_date_key=dk_min_ds,
        window_end_date_key=dk_max_ds,
    )
    kpi_ds = eval_kpi_sql(con_ds, wl_ds_base)
    top_s_ds, top_v_ds = max(kpi_ds.items(), key=lambda kv: kv[1])
    wl_ds = WorkloadSpec(
        **{
            **wl_ds_base.__dict__,
            "target_group": top_s_ds,
            "threshold_cents": int(top_v_ds * 0.99),  # 1% below clean KPI
            "validation_tier": "schema_balancing",
        }
    )
    gram_ds = FaultGrammar(allowed_ops=("reassign_store",), max_edit_cost=10)

    r_ds_cp = run_v1_cpsat(con_ds, wl_ds, gram_ds, seed=42, time_budget_sec=8.0)
    r_ds_z3 = run_v1_z3(con_ds, wl_ds, gram_ds, seed=42, time_budget_sec=8.0)
    print(f"\nTPC-DS SF=1.0 slice rows in window: {con_ds.execute('SELECT count(*) FROM FactSales WHERE date_key BETWEEN ? AND ?', [dk_min_ds, dk_max_ds]).fetchone()[0]}, stores: {len(kpi_ds)}")
    print(f"V1_cpsat: found={r_ds_cp.found}, time={r_ds_cp.total_time_sec:.3f}s, cost={r_ds_cp.verification.edit_cost if r_ds_cp.verification else None}, status={r_ds_cp.status}")
    print(f"V1_z3:    found={r_ds_z3.found}, time={r_ds_z3.total_time_sec:.3f}s, cost={r_ds_z3.verification.edit_cost if r_ds_z3.verification else None}, status={r_ds_z3.status}")
    assert r_ds_cp.found or r_ds_z3.found
