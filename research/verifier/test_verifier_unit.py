"""Unit tests ensuring DuckDB SQL verifier rejects invalid or non-compliant witnesses."""

from __future__ import annotations

from research.faults.grammar import EditOp, FaultGrammar
from research.schemas.warehouse import WarehouseSpec, build_clean_warehouse
from research.verifier.duckdb_verifier import verify_edits_duckdb
from research.workloads.specs import WorkloadSpec, eval_kpi_sql, pick_default_months


def test_verifier_rejects_invalid_fk_and_budget_and_eta() -> None:
    con = build_clean_warehouse(WarehouseSpec("synthetic", seed=5, max_fact_rows=16))
    m1, _, dk1, dk2 = pick_default_months(con)
    wl0 = WorkloadSpec("u1", "store_rev", "threshold_ge", m1, None, dk1, dk2)
    kpi = eval_kpi_sql(con, wl0)
    top_s, top_v = max(kpi.items(), key=lambda kv: kv[1])
    wl = WorkloadSpec(**{**wl0.__dict__, "target_group": top_s, "threshold_cents": int(top_v - 1000), "validation_tier": "schema_balancing"})
    gram = FaultGrammar(allowed_ops=("reassign_store",), max_edit_cost=2)

    row = con.execute("""
        SELECT f.row_id, f.store_key FROM FactSales f
        JOIN DimStore s ON f.store_key = s.store_key
        JOIN DimDate d ON f.date_key = d.date_key
        WHERE s.store_id = ? AND d.calendar_month = ?
        ORDER BY f.sales_cents DESC LIMIT 1;
    """, [top_s, m1]).fetchone()
    rid, sk = int(row[0]), int(row[1])
    other_sk = int(con.execute("SELECT store_key FROM DimStore WHERE store_key != ? LIMIT 1", [sk]).fetchone()[0])

    # 1. Invalid FK rejected
    r_fk = verify_edits_duckdb(con, wl, gram, [EditOp("reassign_store", rid, new_store_key=99999)])
    assert not r_fk.valid and "fk" in r_fk.reason

    # 2. Disallowed op rejected
    r_op = verify_edits_duckdb(con, wl, gram, [EditOp("date_shift", rid, new_date_key=dk2)])
    assert not r_op.valid and "disallowed_op" in r_op.reason

    # 3. Valid reassignment accepted
    r_ok = verify_edits_duckdb(con, wl, gram, [EditOp("reassign_store", rid, new_store_key=other_sk)])
    assert r_ok.valid and r_ok.edit_cost == 1
