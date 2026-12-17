"""Smoke tests for HAVING eviction, 2-month rolling window RANK(), and SCD Type 2 version split."""

from __future__ import annotations

from research.baselines.v0_mutations import run_v0_baseline
from research.baselines.v1_generic_solver import run_v1_cpsat
from research.faults.grammar import FaultGrammar
from research.method.v2_structure_aware import run_v2_structure_aware
from research.schemas.warehouse import WarehouseSpec, build_clean_warehouse
from research.workloads.specs import WorkloadSpec, eval_kpi_sql, pick_default_months


def test_extensions_having_window_scd2() -> None:
    con = build_clean_warehouse(WarehouseSpec("tpcds", scale_factor=1.0, seed=42, max_fact_rows=10000))
    m1, m2, d1, d2 = pick_default_months(con)

    # 1. HAVING COUNT(*) eviction (threshold far below clean revenue, yet count near min_cnt!)
    cnts = dict(con.execute("""
        SELECT s.store_id, COUNT(*)::INT
        FROM FactSales f
        JOIN DimStore s ON f.store_key = s.store_key
        JOIN DimDate d ON f.date_key = d.date_key
        WHERE d.calendar_month = ?
        GROUP BY s.store_id;
    """, [m2]).fetchall())
    kpi_rev = eval_kpi_sql(con, WorkloadSpec("tmp", "store_rev", "threshold_ge", m2, m1, d1, d2))
    s_hav, v_hav = max(kpi_rev.items(), key=lambda kv: kv[1])
    min_c = int(cnts[s_hav]) - 2  # dropping 3 rows evicts store via HAVING even if rev threshold is 50% lower!
    wl_hav = WorkloadSpec(
        "ext_having", "having_filtered_rev", "threshold_ge", m2, m1, d1, d2,
        threshold_cents=int(v_hav * 0.50), target_group=s_hav, having_min_cnt=min_c
    )
    g_hav = FaultGrammar(("reassign_store",), max_edit_cost=8)
    r0_h = run_v0_baseline(con, wl_hav, g_hav, variant="v0_targeted", seed=42, time_budget_sec=8.0, max_candidates=100)
    r1_h = run_v1_cpsat(con, wl_hav, g_hav, seed=42, time_budget_sec=8.0)
    r2_h = run_v2_structure_aware(con, wl_hav, g_hav, seed=42, time_budget_sec=8.0)
    print(f"\n[HAVING eviction]   V0: {r0_h.found} {r0_h.total_time_sec:.3f}s c={r0_h.verification.edit_cost if r0_h.verification else None} | "
          f"V1: {r1_h.found} {r1_h.total_time_sec:.3f}s c={r1_h.verification.edit_cost if r1_h.verification else None} | "
          f"V2: {r2_h.found} {r2_h.total_time_sec:.3f}s c={r2_h.verification.edit_cost if r2_h.verification else None}")
    assert r1_h.found and r2_h.found and r2_h.verification.edit_cost == 3

    # 2. Rolling 2-month window RANK() flip
    kpi_win = eval_kpi_sql(con, WorkloadSpec("tmp_w", "window_rolling_rank", "pairwise_rank", m2, m1, d1, d2))
    sorted_w = sorted(kpi_win.items(), key=lambda kv: kv[1], reverse=True)
    w1, w2 = sorted_w[0][0], sorted_w[1][0]
    wl_win = WorkloadSpec("ext_window", "window_rolling_rank", "pairwise_rank", m2, m1, d1, d2, target_group=w1, compare_group=w2)
    g_win = FaultGrammar(("reassign_store",), max_edit_cost=20)
    r1_w = run_v1_cpsat(con, wl_win, g_win, seed=42, time_budget_sec=8.0)
    r2_w = run_v2_structure_aware(con, wl_win, g_win, seed=42, time_budget_sec=8.0)
    print(f"[Rolling Window]    V1: {r1_w.found} {r1_w.total_time_sec:.3f}s c={r1_w.verification.edit_cost if r1_w.verification else None} | "
          f"V2: {r2_w.found} {r2_w.total_time_sec:.3f}s c={r2_w.verification.edit_cost if r2_w.verification else None}")
    assert r2_w.found and r2_w.verification.valid

    # 3. SCD Type 2 version split with per-store sum & count balance preserved!
    kpi_scd = eval_kpi_sql(con, WorkloadSpec("tmp_s", "scd_tier_rev", "threshold_ge", m2, m1, d1, d2))
    flag_val = kpi_scd["Flagship"]
    wl_scd = WorkloadSpec(
        "ext_scd2", "scd_tier_rev", "threshold_ge", m2, m1, d1, d2,
        threshold_cents=int(flag_val * 0.98), target_group="Flagship", preserve_store_balance=True
    )
    g_scd = FaultGrammar(("scd_version_split",), max_edit_cost=12)
    r0_s = run_v0_baseline(con, wl_scd, g_scd, variant="v0_targeted", seed=42, time_budget_sec=8.0, max_candidates=100)
    r1_s = run_v1_cpsat(con, wl_scd, g_scd, seed=42, time_budget_sec=8.0)
    r2_s = run_v2_structure_aware(con, wl_scd, g_scd, seed=42, time_budget_sec=8.0)
    print(f"[SCD2 version split] V0: {r0_s.found} {r0_s.total_time_sec:.3f}s c={r0_s.verification.edit_cost if r0_s.verification else None} | "
          f"V1: {r1_s.found} {r1_s.total_time_sec:.3f}s c={r1_s.verification.edit_cost if r1_s.verification else None} | "
          f"V2: {r2_s.found} {r2_s.total_time_sec:.3f}s c={r2_s.verification.edit_cost if r2_s.verification else None}")
    assert r1_s.found and r2_s.found and r2_s.verification.valid
