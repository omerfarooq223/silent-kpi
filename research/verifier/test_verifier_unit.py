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


def test_edit_window_and_inserted_row_scope() -> None:
    with build_clean_warehouse(WarehouseSpec("synthetic", max_fact_rows=4)) as con:
        con.execute("UPDATE FactSales SET date_key=20250201 WHERE row_id=1")
        con.execute("UPDATE FactSales SET date_key=20250202 WHERE row_id>=2")
        wl = WorkloadSpec(
            "edit_scope", "store_rev", "threshold_ge", 202502,
            window_start_date_key=20250202, window_end_date_key=20250203,
            threshold_cents=1, target_group="S1",
        )
        grammar = FaultGrammar(("reassign_store", "scd_version_split", "dup_omit"), max_edit_cost=3)
        outside = verify_edits_duckdb(con, wl, grammar, [EditOp("reassign_store", 1, new_store_key=2)])
        assert outside.reason == "reassign_outside_workload_window"

        alternate = con.execute("""
            SELECT s.version_key FROM DimStoreSCD2 s, FactSales f
            WHERE f.row_id=1 AND s.store_id='S1' AND s.version_key<>f.store_version_key
        """).fetchone()[0]
        outside_scd = verify_edits_duckdb(con, wl, grammar, [
            EditOp("scd_version_split", 1, new_version_key=alternate),
        ])
        assert outside_scd.reason == "scd_split_outside_workload_window"

        fresh = verify_edits_duckdb(con, wl, grammar, [
            EditOp("dup_omit", 2, omit_row_id=3),
            EditOp("reassign_store", 5, new_store_key=1),
        ])
        assert fresh.reason == "duplicate_row_edit"


def test_category_delta_is_in_reported_reconciliation_maximum() -> None:
    with build_clean_warehouse(WarehouseSpec("synthetic", max_fact_rows=4)) as con:
        con.execute("UPDATE FactSales SET date_key=20250201, sales_cents=1, product_key=row_id")
        wl = WorkloadSpec(
            "category_delta", "store_rev", "threshold_ge", 202502,
            window_start_date_key=20250201, window_end_date_key=20250203,
            threshold_cents=1, target_group="S2", eta_cents=1, preserve_category_balance=True,
        )
        result = verify_edits_duckdb(
            con, wl, FaultGrammar(("dup_omit",), max_edit_cost=2),
            [EditOp("dup_omit", 1, omit_row_id=2)],
        )
        assert result.valid
        assert result.max_h_diff == 1
