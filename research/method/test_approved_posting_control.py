"""Check approval scope and detect residual faults after an authorized move."""

from dataclasses import replace

from research.experiments.run_aci_authorized_posting import materialize
from research.experiments.run_aci_heldout_controls import value_guard_score
from research.experiments.run_mixed_and_flux import _eval_boundary_flux_guard
from research.faults.grammar import EditOp
from research.method.approved_posting_control import PostingApproval, approved_release_signals, release_signals
from research.method.assertion_synthesis import derive_supplemental_suite, evaluate_supplemental_sql
from research.schemas.warehouse import WarehouseSpec, build_clean_warehouse
from research.workloads.specs import WorkloadSpec


def test_posting_approval_matches_exact_row_state():
    with build_clean_warehouse(WarehouseSpec("synthetic", max_fact_rows=4)) as con:
        con.execute("SET threads=1; UPDATE FactSales SET date_key=20250201 WHERE row_id=1")
        con.execute("CREATE TEMP TABLE source_release AS SELECT * FROM FactSales")
        wl = WorkloadSpec("r1", "store_rev", "threshold_ge", 202502, 202501,
                          20250129, 20250203, 1, "S1")
        approved = PostingApproval("r1", 1, 20250201, 20250131)
        materialize(con, movements=(approved,))
        assert "boundary_count" in release_signals(con, wl, use_expected=False)
        assert approved_release_signals(con, wl, (approved,)) == []
        assert "boundary_count" in approved_release_signals(con, wl, ())
        assert approved_release_signals(con, wl, (approved, approved)) == ["duplicate_approval"]
        assert approved_release_signals(con, wl, (replace(approved, release_id="r0"),)) == ["wrong_approval_release"]
        assert approved_release_signals(con, wl, (replace(approved, old_date_key=20250130),)) == ["invalid_approval_source"]

        con.execute("UPDATE observed_release SET sales_cents=sales_cents+1 WHERE row_id=1")
        assert approved_release_signals(con, wl, (approved,)) == ["approved_row_mismatch"]
        materialize(con, movements=(approved,))
        con.execute("INSERT INTO observed_release SELECT * FROM observed_release WHERE row_id=1")
        assert approved_release_signals(con, wl, (approved,)) == ["approved_row_mismatch"]
        materialize(con, movements=(approved,))
        con.execute("DELETE FROM observed_release WHERE row_id=1")
        assert approved_release_signals(con, wl, (approved,)) == ["approved_row_mismatch"]

        materialize(con, movements=(approved,), edits=(EditOp("reassign_store", 2, new_store_key=1),))
        assert "store_month_value" in approved_release_signals(con, wl, (approved,))


def test_frozen_signals_reproduce_existing_controls():
    with build_clean_warehouse(WarehouseSpec("synthetic", max_fact_rows=8)) as con:
        con.execute("SET threads=1; UPDATE FactSales SET date_key=20250201 WHERE row_id=1")
        con.execute("CREATE TEMP TABLE source_release AS SELECT * FROM FactSales")
        wl = WorkloadSpec("r2", "store_rev", "threshold_ge", 202502, 202501,
                          20250129, 20250203, 1, "S1")
        for edits in (
            [], [EditOp("date_shift", 1, new_date_key=20250131)],
            [EditOp("reassign_store", 1, new_store_key=2)],
            [EditOp("dup_omit", 1, omit_row_id=2)],
        ):
            materialize(con, edits=edits)
            signals = set(release_signals(con, wl, use_expected=False))
            _, earlier, _ = evaluate_supplemental_sql(con, wl, derive_supplemental_suite(con, wl), edits=edits)
            boundary, _ = _eval_boundary_flux_guard(con, wl, edits=edits)
            value, _ = value_guard_score(con, edits)
            expected = {s.split(":")[0].removesuffix("_band") for s in earlier}
            if boundary:
                expected.add("boundary_count")
            if value > 0:
                expected.add("store_month_value")
            assert signals == expected
