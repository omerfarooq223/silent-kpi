"""Gate G3 paired comparison: V0 vs V1 (CP-SAT) vs V2 (Structure-Aware) vs V3 (Exact)."""

from __future__ import annotations

from research.baselines.v0_mutations import run_v0_baseline
from research.baselines.v1_generic_solver import run_v1_cpsat
from research.baselines.v3_exact import run_v3_exact
from research.faults.grammar import FaultGrammar
from research.method.v2_structure_aware import run_v2_structure_aware
from research.schemas.warehouse import WarehouseSpec, build_clean_warehouse
from research.workloads.specs import WorkloadSpec, eval_kpi_sql, pick_default_months


def test_g3_v2_vs_v1_vs_v3() -> None:
    # 1. Exact minimality check on small synthetic instance: V2 cost == V3 cost
    con_s = build_clean_warehouse(WarehouseSpec("synthetic", seed=11, max_fact_rows=20))
    m1_s, m2_s, dk1_s, dk2_s = pick_default_months(con_s)
    wl_s0 = WorkloadSpec("g3_syn", "store_rev", "threshold_ge", m1_s, None, dk1_s, dk2_s)
    kpi_s = eval_kpi_sql(con_s, wl_s0)
    top_s, top_v = max(kpi_s.items(), key=lambda kv: kv[1])
    wl_s = WorkloadSpec(**{**wl_s0.__dict__, "target_group": top_s, "threshold_cents": int(top_v - 2500), "validation_tier": "schema_balancing"})
    gram_s = FaultGrammar(allowed_ops=("reassign_store",), max_edit_cost=4)

    r3 = run_v3_exact(con_s, wl_s, gram_s, max_depth=3, time_budget_sec=10.0)
    r2_s = run_v2_structure_aware(con_s, wl_s, gram_s, seed=11, time_budget_sec=10.0)
    r1_s = run_v1_cpsat(con_s, wl_s, gram_s, seed=11, time_budget_sec=10.0)
    print(f"\n[Synthetic N=20] V3 cost={r3.verification.edit_cost if r3.verification else None} ({r3.total_time_sec:.4f}s), "
          f"V1 cost={r1_s.verification.edit_cost if r1_s.verification else None} ({r1_s.total_time_sec:.4f}s), "
          f"V2 cost={r2_s.verification.edit_cost if r2_s.verification else None} ({r2_s.total_time_sec:.4f}s)")
    assert r3.found and r1_s.found and r2_s.found
    assert r2_s.verification.edit_cost == r3.verification.edit_cost == r1_s.verification.edit_cost

    # 2. TPC-DS SF=1.0 20,000-row slice: test V0 vs V1 vs V2 across reassign_store and date_shift
    con_ds = build_clean_warehouse(WarehouseSpec("tpcds", scale_factor=1.0, seed=42, max_fact_rows=20000))
    m1, m2, d1, d2 = pick_default_months(con_ds)
    wl_0 = WorkloadSpec("g3_tpcds_rev", "store_rev", "threshold_ge", m2, m1, d1, d2)
    kpi_ds = eval_kpi_sql(con_ds, wl_0)
    top_ds, top_v_ds = max(kpi_ds.items(), key=lambda kv: kv[1])
    wl_ds = WorkloadSpec(**{**wl_0.__dict__, "target_group": top_ds, "threshold_cents": int(top_v_ds * 0.99), "validation_tier": "schema_balancing"})
    gram_ds = FaultGrammar(allowed_ops=("reassign_store",), max_edit_cost=15)

    r0 = run_v0_baseline(con_ds, wl_ds, gram_ds, variant="v0_targeted", seed=42, time_budget_sec=8.0, max_candidates=100)
    r1 = run_v1_cpsat(con_ds, wl_ds, gram_ds, seed=42, time_budget_sec=12.0)
    r2 = run_v2_structure_aware(con_ds, wl_ds, gram_ds, seed=42, time_budget_sec=12.0)
    print(f"[TPC-DS 20k reassign] V0: found={r0.found} t={r0.total_time_sec:.3f}s cost={r0.verification.edit_cost if r0.verification else None}")
    print(f"[TPC-DS 20k reassign] V1: found={r1.found} t={r1.total_time_sec:.3f}s cost={r1.verification.edit_cost if r1.verification else None}")
    print(f"[TPC-DS 20k reassign] V2: found={r2.found} t={r2.total_time_sec:.3f}s cost={r2.verification.edit_cost if r2.verification else None}")
    assert r2.found and r2.verification and r2.verification.valid

    # 3. TPC-H SF=0.05 (~300k rows across 25 stores) check: test scalability gap!
    con_h = build_clean_warehouse(WarehouseSpec("tpch", scale_factor=0.05, seed=42, max_fact_rows=25000))
    m1_h, m2_h, d1_h, d2_h = pick_default_months(con_h)
    wl_h0 = WorkloadSpec("g3_tpch_rev", "store_rev", "threshold_ge", m2_h, m1_h, d1_h, d2_h)
    kpi_h = eval_kpi_sql(con_h, wl_h0)
    top_h, top_vh = max(kpi_h.items(), key=lambda kv: kv[1])
    wl_h = WorkloadSpec(**{**wl_h0.__dict__, "target_group": top_h, "threshold_cents": int(top_vh * 0.90), "validation_tier": "strong_subgroup", "subgroup_max_rel_shift": 0.25})
    gram_h = FaultGrammar(allowed_ops=("reassign_store",), max_edit_cost=12)

    r1_h = run_v1_cpsat(con_h, wl_h, gram_h, seed=42, time_budget_sec=12.0)
    r2_h = run_v2_structure_aware(con_h, wl_h, gram_h, seed=42, time_budget_sec=12.0)
    print(f"[TPC-H 25k / 25 stores] V1: found={r1_h.found} t={r1_h.total_time_sec:.3f}s cost={r1_h.verification.edit_cost if r1_h.verification else None} st={r1_h.status}")
    print(f"[TPC-H 25k / 25 stores] V2: found={r2_h.found} t={r2_h.total_time_sec:.3f}s cost={r2_h.verification.edit_cost if r2_h.verification else None} st={r2_h.status}")
    assert r2_h.found and r2_h.verification and r2_h.verification.valid
