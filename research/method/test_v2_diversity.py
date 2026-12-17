"""Test V2 multi-mechanism witness diversity across reassign_store, date_shift, dup_omit."""

from __future__ import annotations

from research.faults.grammar import FaultGrammar
from research.method.v2_structure_aware import run_v2_diverse_witnesses
from research.schemas.warehouse import WarehouseSpec, build_clean_warehouse
from research.workloads.specs import WorkloadSpec, eval_kpi_sql, pick_default_months


def test_v2_multi_mechanism_diversity() -> None:
    con = build_clean_warehouse(WarehouseSpec("tpcds", scale_factor=1.0, seed=42, max_fact_rows=8000))
    m1, m2, d1, d2 = pick_default_months(con)
    wl0 = WorkloadSpec("div_test", "store_rev", "threshold_ge", m2, m1, d1, d2)
    kpi = eval_kpi_sql(con, wl0)
    top_s, top_v = max(kpi.items(), key=lambda kv: kv[1])
    wl = WorkloadSpec(
        **{
            **wl0.__dict__,
            "target_group": top_s,
            "threshold_cents": int(top_v - 4000),
            "validation_tier": "schema_balancing",
        }
    )
    gram = FaultGrammar(allowed_ops=("reassign_store", "date_shift", "dup_omit"), max_date_shift_days=5, max_edit_cost=12)
    witnesses = run_v2_diverse_witnesses(con, wl, gram, max_witnesses=3, seed=42, time_budget_sec=10.0)
    ops_found = {w.edits[0].op_type for w in witnesses if w.found and w.edits}
    assert len(ops_found) >= 2
    for w in witnesses:
        assert w.verification and w.verification.valid
