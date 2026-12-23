"""Regression cases for the verifier's reporting window and integer decisions."""

from contextlib import closing
from dataclasses import replace

import pytest

from research.faults.grammar import EditOp, FaultGrammar
from research.method.v2_structure_aware import run_v2_structure_aware
from research.schemas.warehouse import WarehouseSpec, build_clean_warehouse
from research.verifier.duckdb_verifier import verify_edits_duckdb
from research.workloads.specs import WorkloadSpec, eval_kpi_sql


@pytest.mark.parametrize(
    ("edit", "reason"),
    [
        (EditOp("date_shift", 1, new_date_key=20250201), "date_shift_outside_workload_window"),
        (EditOp("date_shift", 2, new_date_key=20250131), "date_shift_outside_workload_window"),
        (EditOp("dup_omit", 1, omit_row_id=2), "dup_omit_outside_workload_window"),
        (EditOp("dup_omit", 2, omit_row_id=1), "dup_omit_outside_workload_window"),
    ],
)
def test_rejects_edits_crossing_the_workload_window(edit, reason):
    with closing(build_clean_warehouse(WarehouseSpec("synthetic", max_fact_rows=4))) as con:
        con.execute("UPDATE FactSales SET date_key = 20250131 WHERE row_id = 1")
        con.execute("UPDATE FactSales SET date_key = 20250201 WHERE row_id = 2")
        workload = WorkloadSpec(
            "window", "store_rev", "threshold_ge", 202501,
            window_start_date_key=20250129, window_end_date_key=20250131,
            target_group="S1", threshold_cents=1,
        )
        result = verify_edits_duckdb(con, workload, FaultGrammar((edit.op_type,)), [edit])
        assert not result.valid
        assert result.reason == reason


def test_verifier_preserves_a_one_cent_decision_above_double_integer_precision():
    with closing(build_clean_warehouse(WarehouseSpec("synthetic", max_fact_rows=4))) as con:
        con.execute("UPDATE FactSales SET date_key = 20250131")
        con.execute("UPDATE FactSales SET sales_cents = ? WHERE row_id = 1", [2**53 + 1])
        workload = WorkloadSpec(
            "precision", "store_rev", "threshold_ge", 202501,
            target_group="S1", threshold_cents=2**53 + 1,
        )
        assert eval_kpi_sql(con, workload)["S1"] == 2**53 + 1
        result = verify_edits_duckdb(
            con, workload, FaultGrammar(("reassign_store",)),
            [EditOp("reassign_store", 1, new_store_key=2)],
        )
        assert result.valid
        assert result.clean_decision is True
        assert result.perturbed_decision is False

        result = verify_edits_duckdb(
            con, replace(workload, threshold_cents=2**53 + 2),
            FaultGrammar(("reassign_store",)), [EditOp("reassign_store", 1, new_store_key=2)],
        )
        assert not result.valid
        assert result.reason == "decision_unchanged"


def test_store_month_balance_blocks_a_count_preserving_boundary_swap():
    with closing(build_clean_warehouse(WarehouseSpec("synthetic", max_fact_rows=4))) as con:
        con.execute("DELETE FROM FactSales WHERE row_id > 2")
        con.execute("""
            UPDATE FactSales
            SET store_key = 1,
                store_version_key = (SELECT MIN(version_key) FROM DimStoreSCD2 WHERE store_id = 'S1'),
                date_key = CASE row_id WHEN 1 THEN 20250131 ELSE 20250201 END,
                sales_cents = CASE row_id WHEN 1 THEN 200 ELSE 100 END
        """)
        window = WorkloadSpec(
            "swap", "store_rev", "threshold_ge", 202501,
            window_start_date_key=20250131, window_end_date_key=20250201,
            target_group="S1", threshold_cents=150,
            preserve_category_balance=True, preserve_store_balance=True,
        )
        monthly = replace(window, preserve_store_month_balance=True)
        grammar = FaultGrammar(("date_shift",), max_date_shift_days=1, max_edit_cost=2)
        edits = [
            EditOp("date_shift", 1, new_date_key=20250201),
            EditOp("date_shift", 2, new_date_key=20250131),
        ]
        assert verify_edits_duckdb(con, window, grammar, edits).valid
        assert verify_edits_duckdb(con, monthly, grammar, edits).reason.startswith(
            "store_month_sum_balance_failed:"
        )
        assert run_v2_structure_aware(con, window, grammar).found
        result = run_v2_structure_aware(con, monthly, grammar)
        assert result.status == "NO_WITNESS_FOUND"
        assert result.candidates_evaluated == 0
