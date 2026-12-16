"""V3: Exact small-instance enumerator to establish true minimal edit cost and completeness."""

from __future__ import annotations

import itertools
import time
import duckdb

from research.baselines.v0_mutations import SearchOutcome
from research.faults.grammar import EditOp, FaultGrammar
from research.verifier.duckdb_verifier import (
    _setup_clean_baseline_tables,
    verify_edits_duckdb,
)
from research.workloads.specs import WorkloadSpec


def run_v3_exact(
    con: duckdb.DuckDBPyConnection,
    wl: WorkloadSpec,
    grammar: FaultGrammar,
    max_depth: int = 3,
    time_budget_sec: float = 15.0,
) -> SearchOutcome:
    """Iterative-deepening exact search on small instances (V3 oracle)."""
    t0 = time.perf_counter()
    base_cache = _setup_clean_baseline_tables(con, wl)
    stores = [
        (int(r[0]), str(r[1]), str(r[2]))
        for r in con.execute("SELECT store_key, store_id, region FROM DimStore ORDER BY store_key").fetchall()
    ]
    dates = [
        (int(r[0]), r[1], int(r[2]))
        for r in con.execute(
            "SELECT date_key, full_date, calendar_month FROM DimDate WHERE date_key BETWEEN ? AND ? ORDER BY date_key",
            [wl.window_start_date_key, wl.window_end_date_key],
        ).fetchall()
    ]
    rows = con.execute("""
        SELECT f.row_id, f.store_key, s.store_id, s.region, f.date_key, d.full_date, d.calendar_month,
               f.product_key, p.category, f.sales_cents
        FROM FactSales f
        JOIN DimStore s ON f.store_key = s.store_key
        JOIN DimDate d ON f.date_key = d.date_key
        JOIN DimProduct p ON f.product_key = p.product_key
        WHERE f.date_key BETWEEN ? AND ?
        ORDER BY f.row_id;
    """, [wl.window_start_date_key, wl.window_end_date_key]).fetchall()

    op_type = grammar.allowed_ops[0]
    date_obj = {d[0]: d[1] for d in dates}
    evals = 0

    if op_type == "reassign_store":
        # Per-row atomic edit choices
        row_choices: list[list[EditOp]] = []
        for row in rows:
            rid, orig_sk, _, orig_reg = int(row[0]), int(row[1]), str(row[2]), str(row[3])
            opts = [
                EditOp("reassign_store", rid, new_store_key=sk)
                for sk, _, reg in stores
                if sk != orig_sk and (not grammar.same_region_only or reg == orig_reg)
            ]
            if opts:
                row_choices.append(opts)

        for k in range(1, min(max_depth, grammar.max_edit_cost) + 1):
            for combo_rows in itertools.combinations(row_choices, k):
                for edits_tuple in itertools.product(*combo_rows):
                    if time.perf_counter() - t0 >= time_budget_sec:
                        return SearchOutcome("v3_exact", False, [], None, None, time.perf_counter() - t0, evals, "TIMEOUT")
                    evals += 1
                    edits = list(edits_tuple)
                    ver = verify_edits_duckdb(con, wl, grammar, edits, baseline_cache=base_cache)
                    if ver.valid:
                        elapsed = time.perf_counter() - t0
                        return SearchOutcome("v3_exact", True, edits, ver, elapsed, elapsed, evals, "WITNESS_FOUND")

    elif op_type == "date_shift":
        row_choices = []
        for row in rows:
            rid, orig_dk = int(row[0]), int(row[4])
            d1 = date_obj[orig_dk]
            opts = [
                EditOp("date_shift", rid, new_date_key=dk)
                for dk, d2, _ in dates
                if dk != orig_dk and abs((d2 - d1).days) <= grammar.max_date_shift_days
            ]
            if opts:
                row_choices.append(opts)
        for k in range(1, min(max_depth, grammar.max_edit_cost) + 1):
            for combo_rows in itertools.combinations(row_choices, k):
                for edits_tuple in itertools.product(*combo_rows):
                    if time.perf_counter() - t0 >= time_budget_sec:
                        return SearchOutcome("v3_exact", False, [], None, None, time.perf_counter() - t0, evals, "TIMEOUT")
                    evals += 1
                    edits = list(edits_tuple)
                    ver = verify_edits_duckdb(con, wl, grammar, edits, baseline_cache=base_cache)
                    if ver.valid:
                        elapsed = time.perf_counter() - t0
                        return SearchOutcome("v3_exact", True, edits, ver, elapsed, elapsed, evals, "WITNESS_FOUND")

    elif op_type == "dup_omit":
        # 1 pair (cost 2) exact search
        if grammar.max_edit_cost >= 2:
            for r_dup in rows:
                for r_omit in rows:
                    if r_dup[0] == r_omit[0]:
                        continue
                    if time.perf_counter() - t0 >= time_budget_sec:
                        return SearchOutcome("v3_exact", False, [], None, None, time.perf_counter() - t0, evals, "TIMEOUT")
                    evals += 1
                    edits = [EditOp("dup_omit", int(r_dup[0]), omit_row_id=int(r_omit[0]))]
                    ver = verify_edits_duckdb(con, wl, grammar, edits, baseline_cache=base_cache)
                    if ver.valid:
                        elapsed = time.perf_counter() - t0
                        return SearchOutcome("v3_exact", True, edits, ver, elapsed, elapsed, evals, "WITNESS_FOUND")

    return SearchOutcome("v3_exact", False, [], None, None, time.perf_counter() - t0, evals, "INFEASIBLE")
