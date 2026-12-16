"""Conservation-aware greedy SQL/Python baseline (Greedy-Conserv, non-solver)."""

from __future__ import annotations

import random
import time
import duckdb

from research.baselines.v0_mutations import SearchOutcome
from research.baselines.v1_generic_solver import _load_solver_rows
from research.faults.grammar import EditOp, FaultGrammar
from research.verifier.duckdb_verifier import (
    _setup_clean_baseline_tables,
    verify_edits_duckdb,
)
from research.workloads.specs import WorkloadSpec


def run_greedy_conserv(
    con: duckdb.DuckDBPyConnection,
    wl: WorkloadSpec,
    grammar: FaultGrammar,
    seed: int = 42,
    time_budget_sec: float = 8.0,
    metrics_out: dict | None = None,
) -> SearchOutcome:
    """Constructive conservation-aware greedy search without CP-SAT.

    Scans sorted boundary/donor/amount-matched rows, tracks remaining subgroup
    slack and reconciliation invariants greedily, and checks each constructed
    edit set in DuckDB.
    """
    t0 = time.perf_counter()
    rng = random.Random(seed)
    base_cache = _setup_clean_baseline_tables(con, wl)
    kpi_clean, dec_clean, _ = base_cache
    stores, dates, scd_versions, rows = _load_solver_rows(con, wl)
    if metrics_out is not None:
        metrics_out["sql_prep_sec"] = time.perf_counter() - t0
        metrics_out["solver_sec"] = 0.0
        metrics_out["verify_sec"] = 0.0
        metrics_out["n_solver_vars"] = 0

    if not rows:
        return SearchOutcome("greedy_conserv", False, [], None, None, time.perf_counter() - t0, 0, "INFEASIBLE")

    op_type = grammar.allowed_ops[0]
    store_keys = [s[0] for s in stores]
    store_id_by_key = {s[0]: s[1] for s in stores}
    store_reg_by_key = {s[0]: s[2] for s in stores}
    date_obj_by_key = {d[0]: d[1] for d in dates}
    date_month_by_key = {d[0]: d[2] for d in dates}
    active_months = {wl.target_month} | ({wl.prev_month} if wl.prev_month is not None else set())

    beta = wl.subgroup_max_rel_shift if wl.validation_tier == "strong_subgroup" else 1e9
    slack_out = {g: int(abs(v) * beta) for g, v in kpi_clean.items()}
    slack_in = {g: int(abs(v) * beta) for g, v in kpi_clean.items()}

    candidates: list[list[EditOp]] = []

    if op_type == "reassign_store" and wl.target_group:
        if wl.decision_type == "threshold_ge" and dec_clean and wl.threshold_cents is not None:
            need = max(1, int(kpi_clean.get(wl.target_group, 0) - wl.threshold_cents + 1))
            donors = sorted(
                [r for r in rows if int(r[6]) == wl.target_month and str(r[2]) == wl.target_group],
                key=lambda r: int(r[9]),
                reverse=True,
            )
            for attempt in range(3):
                edits: list[EditOp] = []
                acc = 0
                cur_in = dict(slack_in)
                cur_out = slack_out.get(wl.target_group, 0)
                pool = list(donors) if attempt == 0 else sorted(donors, key=lambda r: int(r[9]) + rng.randint(0, 50), reverse=True)
                for r in pool:
                    if len(edits) >= grammar.max_edit_cost:
                        break
                    amt = int(r[9])
                    if wl.validation_tier == "strong_subgroup" and amt > cur_out:
                        continue
                    valid_dst = [
                        sk for sk in store_keys
                        if sk != int(r[1])
                        and (not grammar.same_region_only or store_reg_by_key[sk] == str(r[3]))
                        and (wl.validation_tier != "strong_subgroup" or cur_in.get(store_id_by_key[sk], 0) >= amt)
                    ]
                    if not valid_dst:
                        continue
                    best_sk = max(valid_dst, key=lambda sk: cur_in.get(store_id_by_key[sk], 0))
                    edits.append(EditOp("reassign_store", int(r[0]), new_store_key=best_sk))
                    cur_out -= amt
                    cur_in[store_id_by_key[best_sk]] = cur_in.get(store_id_by_key[best_sk], 0) - amt
                    acc += amt
                    if acc >= need:
                        break
                if edits and acc >= need:
                    candidates.append(edits)

        elif wl.decision_type == "pairwise_rank" and wl.compare_group:
            v1 = kpi_clean.get(wl.target_group, 0)
            v2 = kpi_clean.get(wl.compare_group, 0)
            gap = int(v1 - v2) if dec_clean else int(v2 - v1)
            need = max(1, gap + 1)
            src_grp = wl.target_group if dec_clean else wl.compare_group
            dst_grp = wl.compare_group if dec_clean else wl.target_group
            dst_keys = [s[0] for s in stores if s[1] == dst_grp]
            donors = sorted(
                [r for r in rows if int(r[6]) in active_months and str(r[2]) == src_grp],
                key=lambda r: int(r[9]),
                reverse=True,
            )
            edits = []
            acc = 0
            for r in donors:
                if len(edits) >= grammar.max_edit_cost:
                    break
                amt = int(r[9])
                valid_dst = [sk for sk in dst_keys if not grammar.same_region_only or store_reg_by_key[sk] == str(r[3])]
                if valid_dst and not wl.preserve_category_balance:
                    edits.append(EditOp("reassign_store", int(r[0]), new_store_key=valid_dst[0]))
                    acc += 2 * amt
                else:
                    oth = [sk for sk in store_keys if sk != int(r[1]) and (not grammar.same_region_only or store_reg_by_key[sk] == str(r[3]))]
                    if oth:
                        edits.append(EditOp("reassign_store", int(r[0]), new_store_key=oth[0]))
                        acc += amt
                if acc >= need:
                    break
            if edits and acc >= need:
                candidates.append(edits)

    elif op_type == "date_shift" and wl.target_group and wl.threshold_cents is not None:
        need = max(1, int(kpi_clean.get(wl.target_group, 0) - wl.threshold_cents + 1))
        boundary_donors = []
        for r in rows:
            if int(r[6]) == wl.target_month and str(r[2]) == wl.target_group:
                d1 = date_obj_by_key[int(r[4])]
                alt = [dk for dk in date_month_by_key if date_month_by_key[dk] != wl.target_month and abs((date_obj_by_key[dk] - d1).days) <= grammar.max_date_shift_days]
                if alt:
                    boundary_donors.append((int(r[9]), int(r[0]), alt[0]))
        boundary_donors.sort(reverse=True)
        edits = []
        acc = 0
        for amt, rid, alt_dk in boundary_donors:
            if len(edits) >= grammar.max_edit_cost:
                break
            edits.append(EditOp("date_shift", rid, new_date_key=alt_dk))
            acc += amt
            if acc >= need:
                break
        if edits and acc >= need:
            candidates.append(edits)

    elif op_type == "dup_omit" and wl.target_group and wl.threshold_cents is not None:
        need = max(1, int(kpi_clean.get(wl.target_group, 0) - wl.threshold_cents + 1))
        tgts = sorted([r for r in rows if int(r[6]) in active_months and str(r[2]) == wl.target_group], key=lambda r: int(r[9]), reverse=True)
        oth_by_amt: dict[int, list[tuple]] = {}
        for r in rows:
            if int(r[6]) in active_months and str(r[2]) != wl.target_group:
                oth_by_amt.setdefault(int(r[9]), []).append(r)
        edits = []
        acc = 0
        used = set()
        for r in tgts:
            if 2 * (len(edits) + 1) > grammar.max_edit_cost:
                break
            amt = int(r[9])
            matches = [o for o in oth_by_amt.get(amt, []) if int(o[0]) not in used]
            if matches:
                used.add(int(matches[0][0]))
                edits.append(EditOp("dup_omit", int(matches[0][0]), omit_row_id=int(r[0])))
                acc += amt
                if acc >= need:
                    break
        if edits and acc >= need:
            candidates.append(edits)

    evals = 0
    for edits in candidates:
        if (time.perf_counter() - t0) >= time_budget_sec:
            return SearchOutcome("greedy_conserv", False, [], None, None, time.perf_counter() - t0, evals, "TIMEOUT")
        evals += 1
        t_v0 = time.perf_counter()
        ver = verify_edits_duckdb(con, wl, grammar, edits, baseline_cache=base_cache)
        if metrics_out is not None:
            metrics_out["verify_sec"] = metrics_out.get("verify_sec", 0.0) + (time.perf_counter() - t_v0)
        elapsed = time.perf_counter() - t0
        if ver.valid:
            return SearchOutcome("greedy_conserv", True, edits, ver, elapsed, elapsed, evals, "WITNESS_FOUND")

    return SearchOutcome("greedy_conserv", False, [], None, None, time.perf_counter() - t0, evals, "BUDGET_EXHAUSTED")
