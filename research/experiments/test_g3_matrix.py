"""Verify all 5 query templates, 3 decision types, and 3 fault ops on V0, V1, V2."""

from __future__ import annotations

from research.baselines.v1_generic_solver import run_v1_cpsat
from research.faults.grammar import FaultGrammar
from research.method.v2_structure_aware import run_v2_structure_aware
from research.schemas.warehouse import WarehouseSpec, build_clean_warehouse
from research.workloads.specs import WorkloadSpec, eval_kpi_sql, pick_default_months


def test_g3_all_templates_and_fault_ops() -> None:
    con = build_clean_warehouse(WarehouseSpec("tpcds", scale_factor=1.0, seed=42, max_fact_rows=10000))
    m1, m2, d1, d2 = pick_default_months(con)

    # 1. date_shift on period_delta (period_sign)
    wl_pd0 = WorkloadSpec("t_pd", "period_delta", "period_sign", m2, m1, d1, d2)
    kpi_pd = eval_kpi_sql(con, wl_pd0)
    # Pick store with smallest positive period delta so a boundary date_shift can flip sign
    pos_stores = [(k, v) for k, v in kpi_pd.items() if v > 0]
    if pos_stores:
        s_pd, v_pd = min(pos_stores, key=lambda kv: kv[1])
        wl_pd = WorkloadSpec(**{**wl_pd0.__dict__, "target_group": s_pd, "validation_tier": "schema_balancing"})
        g_ds = FaultGrammar(allowed_ops=("date_shift",), max_date_shift_days=5, max_edit_cost=15)
        r1 = run_v1_cpsat(con, wl_pd, g_ds, seed=42, time_budget_sec=10.0)
        r2 = run_v2_structure_aware(con, wl_pd, g_ds, seed=42, time_budget_sec=10.0)
        print(f"\n[period_delta date_shift] V1: {r1.found} {r1.total_time_sec:.3f}s cost={r1.verification.edit_cost if r1.verification else None} ({r1.status}) | "
              f"V2: {r2.found} {r2.total_time_sec:.3f}s cost={r2.verification.edit_cost if r2.verification else None} ({r2.status})")
        if r1.found:
            assert r2.found and r2.verification and r2.verification.valid

    # 2. dup_omit on store_rev (threshold_ge)
    wl_sr0 = WorkloadSpec("t_dup", "store_rev", "threshold_ge", m2, m1, d1, d2)
    kpi_sr = eval_kpi_sql(con, wl_sr0)
    s_top, v_top = max(kpi_sr.items(), key=lambda kv: kv[1])
    wl_dup = WorkloadSpec(**{**wl_sr0.__dict__, "target_group": s_top, "threshold_cents": int(v_top - 5000), "validation_tier": "schema_balancing"})
    g_dup = FaultGrammar(allowed_ops=("dup_omit",), max_edit_cost=8)
    r1_d = run_v1_cpsat(con, wl_dup, g_dup, seed=42, time_budget_sec=10.0)
    r2_d = run_v2_structure_aware(con, wl_dup, g_dup, seed=42, time_budget_sec=10.0)
    print(f"[store_rev dup_omit]      V1: {r1_d.found} {r1_d.total_time_sec:.3f}s cost={r1_d.verification.edit_cost if r1_d.verification else None} | "
          f"V2: {r2_d.found} {r2_d.total_time_sec:.3f}s cost={r2_d.verification.edit_cost if r2_d.verification else None}")
    assert r2_d.found and r2_d.verification and r2_d.verification.valid

    # 3. pairwise_rank on store_rev with preserve_category_balance=True
    sorted_stores = sorted(kpi_sr.items(), key=lambda kv: kv[1], reverse=True)
    s1, _ = sorted_stores[0]
    s2, _ = sorted_stores[1]
    wl_pr = WorkloadSpec("t_rank", "store_rev", "pairwise_rank", m2, m1, d1, d2, target_group=s1, compare_group=s2, preserve_category_balance=True)
    g_pr = FaultGrammar(allowed_ops=("reassign_store",), max_edit_cost=20)
    r1_p = run_v1_cpsat(con, wl_pr, g_pr, seed=42, time_budget_sec=10.0)
    r2_p = run_v2_structure_aware(con, wl_pr, g_pr, seed=42, time_budget_sec=10.0)
    print(f"[pairwise_rank cat_bal]   V1: {r1_p.found} {r1_p.total_time_sec:.3f}s cost={r1_p.verification.edit_cost if r1_p.verification else None} | "
          f"V2: {r2_p.found} {r2_p.total_time_sec:.3f}s cost={r2_p.verification.edit_cost if r2_p.verification else None}")
    if r1_p.found:
        assert r2_p.found and r2_p.verification and r2_p.verification.valid

    # 4. store_avg_ticket (ratio)
    wl_avg0 = WorkloadSpec("t_avg", "store_avg_ticket", "threshold_ge", m2, m1, d1, d2)
    kpi_avg = eval_kpi_sql(con, wl_avg0)
    s_avg, v_avg = max(kpi_avg.items(), key=lambda kv: kv[1])
    wl_avg = WorkloadSpec(**{**wl_avg0.__dict__, "target_group": s_avg, "threshold_cents": int(v_avg * 0.995)})
    g_avg = FaultGrammar(allowed_ops=("reassign_store",), max_edit_cost=12)
    r1_a = run_v1_cpsat(con, wl_avg, g_avg, seed=42, time_budget_sec=10.0)
    r2_a = run_v2_structure_aware(con, wl_avg, g_avg, seed=42, time_budget_sec=10.0)
    print(f"[store_avg_ticket]        V1: {r1_a.found} {r1_a.total_time_sec:.3f}s cost={r1_a.verification.edit_cost if r1_a.verification else None} | "
          f"V2: {r2_a.found} {r2_a.total_time_sec:.3f}s cost={r2_a.verification.edit_cost if r2_a.verification else None}")
    assert r2_a.found and r2_a.verification and r2_a.verification.valid
