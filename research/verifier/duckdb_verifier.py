"""DuckDB SQL Witness Verifier (Gate G2 hard rule: solver SAT alone never counts)."""

from __future__ import annotations

from dataclasses import dataclass
import duckdb

from research.faults.grammar import EditOp, FaultGrammar, total_edit_cost
from research.workloads.specs import (
    KpiValue,
    WorkloadSpec,
    eval_decision,
    eval_kpi_sql,
    eval_reconciliation_sql,
    integer_subgroup_bound,
)


@dataclass
class VerificationResult:
    valid: bool
    reason: str
    edit_cost: int
    clean_decision: bool | str
    perturbed_decision: bool | str | None
    max_h_diff: int
    kpi_clean_target: KpiValue | None
    kpi_perturbed_target: KpiValue | None


def _setup_clean_baseline_tables(con: duckdb.DuckDBPyConnection, wl: WorkloadSpec) -> tuple[dict[str, KpiValue], bool | str, dict[str, int]]:
    kpi_clean = eval_kpi_sql(con, wl)
    dec_clean = eval_decision(kpi_clean, wl)
    h_clean = eval_reconciliation_sql(con, wl)
    return kpi_clean, dec_clean, h_clean


def verify_edits_duckdb(
    clean_con: duckdb.DuckDBPyConnection,
    wl: WorkloadSpec,
    grammar: FaultGrammar,
    edits: list[EditOp],
    baseline_cache: tuple[dict[str, KpiValue], bool | str, dict[str, int]] | None = None,
) -> VerificationResult:
    """Apply edits in an isolated temp schema in DuckDB and verify all 4 conditions:
      (i) D' in E(D)
      (ii) every validation check V(D') passes
      (iii) ||H(D') - H(D)||_inf <= eta (row count exact for balancing tiers)
      (iv) f(Q(D')) != f(Q(D))
    """
    if baseline_cache is None:
        kpi_clean, dec_clean, h_clean = _setup_clean_baseline_tables(clean_con, wl)
    else:
        kpi_clean, dec_clean, h_clean = baseline_cache

    cost = total_edit_cost(edits)
    if not edits:
        return VerificationResult(False, "empty_edits", 0, dec_clean, dec_clean, 0, None, None)
    if cost > grammar.max_edit_cost:
        return VerificationResult(False, "exceeds_edit_budget", cost, dec_clean, None, 0, None, None)

    for e in edits:
        if e.op_type not in grammar.allowed_ops:
            return VerificationResult(False, f"disallowed_op:{e.op_type}", cost, dec_clean, None, 0, None, None)

    window_start = wl.window_start_date_key
    window_end = wl.window_end_date_key

    # Create isolated temp tables in a scratch schema inside clean_con, then drop after verify
    clean_con.execute("CREATE SCHEMA IF NOT EXISTS cand;")
    clean_con.execute("DROP TABLE IF EXISTS cand.FactSales;")
    clean_con.execute("DROP TABLE IF EXISTS cand.DimStore;")
    clean_con.execute("DROP TABLE IF EXISTS cand.DimStoreSCD2;")
    clean_con.execute("DROP TABLE IF EXISTS cand.DimDate;")
    clean_con.execute("DROP TABLE IF EXISTS cand.DimProduct;")
    clean_con.execute("CREATE TEMP TABLE IF NOT EXISTS _noop(x INT); DROP TABLE _noop;")
    clean_con.execute("CREATE TABLE cand.DimStore AS SELECT * FROM main.DimStore;")
    clean_con.execute("CREATE TABLE cand.DimStoreSCD2 AS SELECT * FROM main.DimStoreSCD2;")
    clean_con.execute("CREATE TABLE cand.DimDate AS SELECT * FROM main.DimDate;")
    clean_con.execute("CREATE TABLE cand.DimProduct AS SELECT * FROM main.DimProduct;")
    clean_con.execute("CREATE TABLE cand.FactSales AS SELECT * FROM main.FactSales;")

    try:
        # Apply operations and check grammar admissibility E(D)
        touched_rows: set[int] = set()
        next_row_id = int(clean_con.execute("SELECT COALESCE(MAX(row_id), 0) + 1 FROM cand.FactSales").fetchone()[0])

        for e in edits:
            if e.op_type == "reassign_store":
                assert e.new_store_key is not None
                if e.row_id in touched_rows:
                    return VerificationResult(False, "duplicate_row_edit", cost, dec_clean, None, 0, None, None)
                touched_rows.add(e.row_id)
                row = clean_con.execute(
                    "SELECT store_key, date_key FROM cand.FactSales WHERE row_id = ?", [e.row_id]
                ).fetchone()
                if row is None or int(row[0]) == int(e.new_store_key):
                    return VerificationResult(False, "noop_or_missing_row", cost, dec_clean, None, 0, None, None)
                if not window_start <= row[1] <= window_end:
                    return VerificationResult(False, "reassign_outside_workload_window", cost, dec_clean, None, 0, None, None)
                if grammar.same_region_only:
                    regs = clean_con.execute(
                        "SELECT s1.region, s2.region FROM cand.DimStore s1, cand.DimStore s2 WHERE s1.store_key = ? AND s2.store_key = ?",
                        [int(row[0]), int(e.new_store_key)],
                    ).fetchone()
                    if regs is None or regs[0] != regs[1]:
                        return VerificationResult(False, "cross_region_disallowed", cost, dec_clean, None, 0, None, None)
                clean_con.execute(
                    "UPDATE cand.FactSales SET store_key = ? WHERE row_id = ?",
                    [int(e.new_store_key), int(e.row_id)],
                )

            elif e.op_type == "date_shift":
                assert e.new_date_key is not None
                if e.row_id in touched_rows:
                    return VerificationResult(False, "duplicate_row_edit", cost, dec_clean, None, 0, None, None)
                touched_rows.add(e.row_id)
                dates = clean_con.execute("""
                    SELECT d1.full_date, d2.full_date, f.date_key
                    FROM cand.FactSales f
                    JOIN cand.DimDate d1 ON f.date_key = d1.date_key
                    JOIN cand.DimDate d2 ON d2.date_key = ?
                    WHERE f.row_id = ?;
                """, [int(e.new_date_key), int(e.row_id)]).fetchone()
                if dates is None or int(dates[2]) == int(e.new_date_key):
                    return VerificationResult(False, "invalid_or_noop_date_shift", cost, dec_clean, None, 0, None, None)
                if not (window_start <= dates[2] <= window_end and window_start <= e.new_date_key <= window_end):
                    return VerificationResult(False, "date_shift_outside_workload_window", cost, dec_clean, None, 0, None, None)
                day_diff = abs((dates[1] - dates[0]).days)
                if day_diff > grammar.max_date_shift_days:
                    return VerificationResult(False, f"date_shift_exceeds_window:{day_diff}", cost, dec_clean, None, 0, None, None)
                clean_con.execute(
                    "UPDATE cand.FactSales SET date_key = ? WHERE row_id = ?",
                    [int(e.new_date_key), int(e.row_id)],
                )

            elif e.op_type == "dup_omit":
                assert e.omit_row_id is not None
                if e.row_id == e.omit_row_id or e.row_id in touched_rows or e.omit_row_id in touched_rows:
                    return VerificationResult(False, "dup_omit_conflict", cost, dec_clean, None, 0, None, None)
                touched_rows.add(e.row_id)
                touched_rows.add(e.omit_row_id)
                dup_row = clean_con.execute(
                    "SELECT store_key, date_key, product_key, sales_cents, quantity, store_version_key FROM cand.FactSales WHERE row_id = ?",
                    [int(e.row_id)],
                ).fetchone()
                omit_row = clean_con.execute(
                    "SELECT date_key FROM cand.FactSales WHERE row_id = ?", [int(e.omit_row_id)]
                ).fetchone()
                if dup_row is None or omit_row is None:
                    return VerificationResult(False, "dup_omit_missing_row", cost, dec_clean, None, 0, None, None)
                if not (window_start <= dup_row[1] <= window_end and window_start <= omit_row[0] <= window_end):
                    return VerificationResult(False, "dup_omit_outside_workload_window", cost, dec_clean, None, 0, None, None)
                clean_con.execute("DELETE FROM cand.FactSales WHERE row_id = ?", [int(e.omit_row_id)])
                clean_con.execute(
                    "INSERT INTO cand.FactSales VALUES (?, ?, ?, ?, ?, ?, ?)",
                    [next_row_id, *dup_row],
                )
                touched_rows.add(next_row_id)
                next_row_id += 1

            elif e.op_type == "scd_version_split":
                assert e.new_version_key is not None
                if e.row_id in touched_rows:
                    return VerificationResult(False, "duplicate_row_edit", cost, dec_clean, None, 0, None, None)
                touched_rows.add(e.row_id)
                cur = clean_con.execute("""
                    SELECT f.store_version_key, s1.store_id, s2.store_id, f.date_key
                    FROM cand.FactSales f
                    JOIN cand.DimStoreSCD2 s1 ON f.store_version_key = s1.version_key
                    LEFT JOIN cand.DimStoreSCD2 s2 ON s2.version_key = ?
                    WHERE f.row_id = ?;
                """, [int(e.new_version_key), int(e.row_id)]).fetchone()
                if cur is None or cur[2] is None or cur[1] != cur[2] or int(cur[0]) == int(e.new_version_key):
                    return VerificationResult(False, "invalid_scd_version_split", cost, dec_clean, None, 0, None, None)
                if not window_start <= cur[3] <= window_end:
                    return VerificationResult(False, "scd_split_outside_workload_window", cost, dec_clean, None, 0, None, None)
                clean_con.execute(
                    "UPDATE cand.FactSales SET store_version_key = ? WHERE row_id = ?",
                    [int(e.new_version_key), int(e.row_id)],
                )

        clean_count, edited_count = clean_con.execute("""
            SELECT (SELECT COUNT(*) FROM main.FactSales),
                   (SELECT COUNT(*) FROM cand.FactSales)
        """).fetchone()
        if edited_count != clean_count:
            return VerificationResult(False, "fact_count_mismatch", cost, dec_clean, None, 0, None, None)

        # (ii) Check validation suite V(D') in SQL
        v_fail = _check_validations_sql(clean_con, wl, kpi_clean)
        if v_fail is not None:
            return VerificationResult(False, v_fail, cost, dec_clean, None, 0, None, None)

        # (iii) Check reconciliation H(D') within eta
        h_pert = eval_reconciliation_sql(clean_con, wl, schema_prefix="cand")
        if wl.validation_tier in ("schema_balancing", "strong_subgroup"):
            if h_pert["global_row_count"] != h_clean["global_row_count"]:
                return VerificationResult(
                    False,
                    f"row_count_mismatch:{h_pert['global_row_count']}!={h_clean['global_row_count']}",
                    cost,
                    dec_clean,
                    None,
                    abs(h_pert["global_row_count"] - h_clean["global_row_count"]),
                    None,
                    None,
                )
            max_sum_diff = abs(h_pert["global_sum_cents"] - h_clean["global_sum_cents"])
            if max_sum_diff > wl.eta_cents:
                return VerificationResult(
                    False,
                    f"reconciliation_sum_exceeded:{max_sum_diff}>{wl.eta_cents}",
                    cost,
                    dec_clean,
                    None,
                    max_sum_diff,
                    None,
                    None,
                )
            if wl.preserve_category_balance:
                for k in sorted(h_clean.keys() | h_pert.keys()):
                    if not k.startswith("cat_sum::"):
                        continue
                    difference = abs(h_pert.get(k, 0) - h_clean.get(k, 0))
                    if difference > wl.eta_cents:
                        return VerificationResult(False, f"category_balance_failed:{k}", cost, dec_clean, None, difference, None, None)
                    max_sum_diff = max(max_sum_diff, difference)
            if wl.preserve_store_balance or wl.preserve_store_month_balance:
                for k in sorted(h_clean.keys() | h_pert.keys()):
                    kind = k.split("::", 1)[0]
                    if kind in ("store_sum", "store_month_sum"):
                        tolerance = wl.eta_cents
                    elif kind in ("store_cnt", "store_month_cnt"):
                        tolerance = 0
                    else:
                        continue
                    difference = abs(h_pert.get(k, 0) - h_clean.get(k, 0))
                    if difference > tolerance:
                        return VerificationResult(False, f"{kind}_balance_failed:{k}", cost, dec_clean, None, difference, None, None)
                    max_sum_diff = max(max_sum_diff, difference)
        else:
            max_sum_diff = abs(h_pert["global_sum_cents"] - h_clean["global_sum_cents"])

        # (iv) Evaluate KPI SQL Q(D') and BI decision f(Q(D'))
        kpi_pert = eval_kpi_sql(clean_con, wl, schema_prefix="cand")
        dec_pert = eval_decision(kpi_pert, wl)
        t_clean = kpi_clean.get(wl.target_group) if wl.target_group else None
        t_pert = kpi_pert.get(wl.target_group) if wl.target_group else None

        if dec_pert == dec_clean:
            return VerificationResult(
                False,
                "decision_unchanged",
                cost,
                dec_clean,
                dec_pert,
                max_sum_diff,
                t_clean,
                t_pert,
            )

        return VerificationResult(
            True,
            "VALID_WITNESS",
            cost,
            dec_clean,
            dec_pert,
            max_sum_diff,
            t_clean,
            t_pert,
        )
    finally:
        clean_con.execute("DROP SCHEMA IF EXISTS cand CASCADE;")


def _check_validations_sql(
    con: duckdb.DuckDBPyConnection,
    wl: WorkloadSpec,
    kpi_clean: dict[str, KpiValue],
) -> str | None:
    """Run SQL validation rules V(D') on cand.*; return failure reason or None."""
    # Schema, nullability, positivity, uniqueness, referential integrity
    bad_null_pos = con.execute("""
        SELECT COUNT(*) FROM cand.FactSales
        WHERE row_id IS NULL OR store_key IS NULL OR date_key IS NULL
           OR product_key IS NULL OR sales_cents IS NULL OR sales_cents <= 0
           OR quantity IS NULL OR quantity <= 0;
    """).fetchone()[0]
    if bad_null_pos > 0:
        return "validation_null_or_nonpositive"

    dup_pk = con.execute("""
        SELECT COUNT(*) - COUNT(DISTINCT row_id) FROM cand.FactSales;
    """).fetchone()[0]
    if dup_pk > 0:
        return "validation_duplicate_pk"

    fk_fail = con.execute("""
        SELECT COUNT(*) FROM cand.FactSales f
        LEFT JOIN cand.DimStore s ON f.store_key = s.store_key
        LEFT JOIN cand.DimStoreSCD2 scd ON f.store_version_key = scd.version_key
        LEFT JOIN cand.DimDate d ON f.date_key = d.date_key
        LEFT JOIN cand.DimProduct p ON f.product_key = p.product_key
        WHERE s.store_key IS NULL OR scd.version_key IS NULL OR d.date_key IS NULL OR p.product_key IS NULL;
    """).fetchone()[0]
    if fk_fail > 0:
        return "validation_fk_violation"

    if wl.validation_tier == "strong_subgroup":
        # Subgroup semantic assertion: no store KPI deviates by more than subgroup_max_rel_shift
        kpi_pert = eval_kpi_sql(con, wl, schema_prefix="cand")
        for grp, clean_v in kpi_clean.items():
            pert_v = kpi_pert.get(grp, 0)
            if isinstance(clean_v, int):
                if abs(pert_v - clean_v) > integer_subgroup_bound(clean_v, wl.subgroup_max_rel_shift):
                    return f"validation_subgroup_shift:{grp}"
            elif abs(clean_v) > 1e-9:
                rel = abs(pert_v - clean_v) / abs(clean_v)
                if rel > wl.subgroup_max_rel_shift + 1e-9:
                    return f"validation_subgroup_shift:{grp}:{rel:.3f}"
            elif abs(pert_v) > 0:
                return f"validation_subgroup_shift:{grp}:inf"
    return None
