"""Evaluate (1) Joint Multi-Operator search {reassign_store, date_shift} vs. single-op bounds
on TPC-DS and Olist, and (2) Closing the RQ4 loop with a boundary-flux SQL guard.
"""

from __future__ import annotations

from pathlib import Path

import json
import random
import time
import duckdb
from ortools.sat.python import cp_model
import pandas as pd

from research.baselines.v0_mutations import SearchOutcome
from research.baselines.v1_generic_solver import _load_solver_rows
from research.faults.grammar import EditOp, FaultGrammar
from research.method.assertion_synthesis import derive_supplemental_suite, evaluate_supplemental_sql
from research.method.v2_structure_aware import run_v2_structure_aware
from research.schemas.warehouse import WarehouseSpec, build_clean_warehouse
from research.verifier.duckdb_verifier import _setup_clean_baseline_tables, verify_edits_duckdb
from research.workloads.specs import WorkloadSpec, eval_kpi_sql, pick_default_months


def _solve_joint_cpsat(
    rows_sub: list[tuple],
    stores: list[tuple],
    dates: list[tuple],
    wl: WorkloadSpec,
    grammar: FaultGrammar,
    kpi_clean: dict[str, float],
    dec_clean: bool | str,
    h_clean: dict[str, int],
    fixed_group_sums: dict[str, int],
    fixed_global_sum: int,
    fixed_global_cnt: int,
    seed: int,
    time_budget_sec: float,
    build_deadline: float,
) -> list[EditOp] | None:
    model = cp_model.CpModel()
    store_keys = [s[0] for s in stores]
    store_id_by_key = {s[0]: s[1] for s in stores}
    store_reg_by_key = {s[0]: s[2] for s in stores}
    date_obj_by_key = {d[0]: d[1] for d in dates}
    date_month_by_key = {d[0]: d[2] for d in dates}

    group_terms: dict[str, list] = {g: [v] for g, v in fixed_group_sums.items()}
    global_sum_terms: list = [fixed_global_sum]
    global_cnt_terms: list = [fixed_global_cnt]
    cost_terms: list = []

    store_vars: dict[tuple[int, int], cp_model.IntVar] = {}
    date_vars: dict[tuple[int, int], cp_model.IntVar] = {}

    for r_i, row in enumerate(rows_sub):
        if r_i % 500 == 0 and time.perf_counter() >= build_deadline:
            return None
        orig_sk = int(row[1])
        orig_sid = str(row[2])
        orig_reg = str(row[3])
        orig_dk = int(row[4])
        orig_d = date_obj_by_key[orig_dk]
        c_month = int(row[6])
        amt = int(row[9])

        stay = model.NewBoolVar(f"stay_{r_i}")
        alts = [stay]

        if c_month == wl.target_month:
            group_terms.setdefault(orig_sid, []).append(amt * stay)

        # Store reassignment alternatives (keeping date fixed)
        for sk in store_keys:
            if sk == orig_sk:
                continue
            if grammar.same_region_only and store_reg_by_key[sk] != orig_reg:
                continue
            v = model.NewBoolVar(f"st_{r_i}_{sk}")
            store_vars[(r_i, sk)] = v
            alts.append(v)
            cost_terms.append(v)
            if c_month == wl.target_month:
                group_terms.setdefault(store_id_by_key[sk], []).append(amt * v)

        # Date shift alternatives across months (keeping store fixed)
        for dk, d2, m2 in dates:
            if dk == orig_dk or m2 == c_month:
                continue
            if abs((d2 - orig_d).days) <= grammar.max_date_shift_days:
                v = model.NewBoolVar(f"dt_{r_i}_{dk}")
                date_vars[(r_i, dk)] = v
                alts.append(v)
                cost_terms.append(v)
                if m2 == wl.target_month:
                    group_terms.setdefault(orig_sid, []).append(amt * v)

        model.Add(sum(alts) == 1)
        global_sum_terms.append(amt)
        global_cnt_terms.append(1)

    if not cost_terms:
        return None

    total_cost = sum(cost_terms)
    model.Add(total_cost >= 1)
    model.Add(total_cost <= grammar.max_edit_cost)

    if wl.validation_tier in ("schema_balancing", "strong_subgroup"):
        model.Add(sum(global_cnt_terms) == h_clean["global_row_count"])
        g_sum = sum(global_sum_terms)
        model.Add(g_sum >= h_clean["global_sum_cents"] - wl.eta_cents)
        model.Add(g_sum <= h_clean["global_sum_cents"] + wl.eta_cents)

    if wl.validation_tier == "strong_subgroup":
        beta = wl.subgroup_max_rel_shift
        for grp, clean_val in kpi_clean.items():
            g_expr = sum(group_terms.get(grp, [0]))
            bound = int(abs(clean_val) * beta)
            model.Add(g_expr >= int(round(clean_val)) - bound)
            model.Add(g_expr <= int(round(clean_val)) + bound)

    assert wl.target_group is not None and wl.threshold_cents is not None
    t_expr = sum(group_terms.get(wl.target_group, [0]))
    model.Add(t_expr < wl.threshold_cents if dec_clean else t_expr >= wl.threshold_cents)
    model.Minimize(total_cost)

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = max(0.05, time_budget_sec)
    solver.parameters.random_seed = seed
    solver.parameters.num_workers = 1
    status = solver.Solve(model)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return None

    edits: list[EditOp] = []
    for (r_i, sk), var in store_vars.items():
        if solver.Value(var) == 1:
            edits.append(EditOp("reassign_store", int(rows_sub[r_i][0]), new_store_key=sk))
    for (r_i, dk), var in date_vars.items():
        if solver.Value(var) == 1:
            edits.append(EditOp("date_shift", int(rows_sub[r_i][0]), new_date_key=dk))
    return edits


def run_joint_v1(con: duckdb.DuckDBPyConnection, wl: WorkloadSpec, grammar: FaultGrammar, seed: int, time_budget_sec: float = 8.0) -> SearchOutcome:
    t0 = time.perf_counter()
    base_cache = _setup_clean_baseline_tables(con, wl)
    kpi_clean, dec_clean, h_clean = base_cache
    stores, dates, _, rows = _load_solver_rows(con, wl)
    edits = _solve_joint_cpsat(rows, stores, dates, wl, grammar, kpi_clean, dec_clean, h_clean, {}, 0, 0, seed, max(0.05, time_budget_sec - (time.perf_counter() - t0)), t0 + time_budget_sec)
    if not edits:
        return SearchOutcome("v1_joint", False, [], None, None, time.perf_counter() - t0, 0, "TIMEOUT")
    ver = verify_edits_duckdb(con, wl, grammar, edits, baseline_cache=base_cache)
    el = time.perf_counter() - t0
    return SearchOutcome("v1_joint", ver.valid, edits, ver, el if ver.valid else None, el, 1, "WITNESS_FOUND" if ver.valid else "FAIL")


def run_joint_v2(con: duckdb.DuckDBPyConnection, wl: WorkloadSpec, grammar: FaultGrammar, seed: int, time_budget_sec: float = 8.0) -> SearchOutcome:
    t0 = time.perf_counter()
    base_cache = _setup_clean_baseline_tables(con, wl)
    kpi_clean, dec_clean, h_clean = base_cache
    stores, dates, _, rows_all = _load_solver_rows(con, wl)
    date_obj_by_key = {d[0]: d[1] for d in dates}
    shiftable_dks = {
        dk1 for dk1, d1, m1 in dates
        if any(abs((d2 - d1).days) <= grammar.max_date_shift_days and m2 != m1 for _, d2, m2 in dates)
    }
    eligible = [
        r for r in rows_all
        if int(r[6]) == wl.target_month and str(r[2]) == wl.target_group
    ]
    # Rank boundary-shiftable donors first among equal amounts, prioritizing largest impact
    ranked = sorted(eligible, key=lambda r: (int(r[9]), 1 if int(r[4]) in shiftable_dks else 0), reverse=True)

    full_grp = {}
    full_gsum = 0
    for r in rows_all:
        full_gsum += int(r[9])
        if int(r[6]) == wl.target_month:
            full_grp[str(r[2])] = full_grp.get(str(r[2]), 0) + int(r[9])

    base_k = max(25, grammar.max_edit_cost * 4)
    for w in dict.fromkeys([min(len(ranked), base_k), min(len(ranked), base_k * 4), len(ranked)]):
        rem = time_budget_sec - (time.perf_counter() - t0)
        if rem <= 0.02:
            return SearchOutcome("v2_joint", False, [], None, None, time.perf_counter() - t0, 0, "TIMEOUT")
        sub = ranked[:w]
        f_grp = dict(full_grp)
        f_gsum = full_gsum
        for r in sub:
            f_gsum -= int(r[9])
            if int(r[6]) == wl.target_month:
                f_grp[str(r[2])] -= int(r[9])
        edits = _solve_joint_cpsat(sub, stores, dates, wl, grammar, kpi_clean, dec_clean, h_clean, f_grp, f_gsum, len(rows_all) - len(sub), seed, rem, t0 + time_budget_sec)
        if edits:
            ver = verify_edits_duckdb(con, wl, grammar, edits, baseline_cache=base_cache)
            el = time.perf_counter() - t0
            if ver.valid:
                return SearchOutcome("v2_joint", True, edits, ver, el, el, 1, "WITNESS_FOUND")
    return SearchOutcome("v2_joint", False, [], None, None, time.perf_counter() - t0, 0, "INFEASIBLE")


def _eval_boundary_flux_guard(clean_con: duckdb.DuckDBPyConnection, wl: WorkloadSpec, edits: list[EditOp] | None = None, jitter: dict[str, float] | None = None) -> tuple[bool, float]:
    """Rule 4: Net edge-day row count conservation across month boundaries (d <= 3 or d >= 28)."""
    t0 = time.perf_counter()
    clean_con.execute("CREATE SCHEMA IF NOT EXISTS flx; DROP TABLE IF EXISTS flx.FactSales; CREATE TABLE flx.FactSales AS SELECT * FROM main.FactSales;")
    try:
        if edits:
            next_rid = int(clean_con.execute("SELECT COALESCE(MAX(row_id), 0) + 1 FROM flx.FactSales").fetchone()[0])
            for e in edits:
                if e.op_type == "reassign_store":
                    clean_con.execute("UPDATE flx.FactSales SET store_key = ? WHERE row_id = ?", [e.new_store_key, e.row_id])
                elif e.op_type == "date_shift":
                    clean_con.execute("UPDATE flx.FactSales SET date_key = ? WHERE row_id = ?", [e.new_date_key, e.row_id])
                elif e.op_type == "dup_omit":
                    row = clean_con.execute("SELECT store_key, date_key, product_key, sales_cents, quantity, store_version_key FROM flx.FactSales WHERE row_id = ?", [e.row_id]).fetchone()
                    if row:
                        clean_con.execute("DELETE FROM flx.FactSales WHERE row_id = ?", [e.omit_row_id])
                        clean_con.execute("INSERT INTO flx.FactSales VALUES (?, ?, ?, ?, ?, ?, ?)", [next_rid, *row])
                        next_rid += 1
        if jitter:
            for sid, fval in jitter.items():
                clean_con.execute("""
                    UPDATE flx.FactSales SET sales_cents = GREATEST(1, CAST(ROUND(sales_cents * ?) AS BIGINT))
                    WHERE store_key IN (SELECT store_key FROM main.DimStore WHERE store_id = ?) AND date_key BETWEEN ? AND ?;
                """, [fval, sid, wl.window_start_date_key, wl.window_end_date_key])

        def _edge_counts(tbl: str) -> dict[tuple[int, int], int]:
            return {
                (int(r[0]), int(r[1])): int(r[2])
                for r in clean_con.execute(f"""
                    SELECT f.store_key, d.calendar_month, COUNT(*)::INT
                    FROM {tbl} f JOIN main.DimDate d ON f.date_key = d.date_key
                    WHERE (d.day_of_month <= 3 OR d.day_of_month >= 28)
                      AND f.date_key BETWEEN ? AND ?
                    GROUP BY 1, 2;
                """, [wl.window_start_date_key, wl.window_end_date_key]).fetchall()
            }
        c_edge = _edge_counts("main.FactSales")
        p_edge = _edge_counts("flx.FactSales")
        all_k = set(c_edge) | set(p_edge)
        triggered = any(c_edge.get(k, 0) != p_edge.get(k, 0) for k in all_k)
        return triggered, time.perf_counter() - t0
    finally:
        clean_con.execute("DROP SCHEMA IF EXISTS flx CASCADE;")


def main(manifest_dir: Path = Path("research/experiments/manifests")) -> None:
    seeds = [11, 22, 33, 44, 55]

    # 1. Mixed-Op evaluation on TPC-DS and Olist
    con_ds = build_clean_warehouse(WarehouseSpec("tpcds", scale_factor=1.0, seed=42, max_fact_rows=10000))
    m1_d, m2_d, d1_d, d2_d = pick_default_months(con_ds)
    kpi_ds = eval_kpi_sql(con_ds, WorkloadSpec("tmp", "store_rev", "threshold_ge", m2_d, m1_d, d1_d, d2_d))
    top_s, top_v = max(kpi_ds.items(), key=lambda kv: kv[1])
    wl_ds = WorkloadSpec("ds_mixed", "store_rev", "threshold_ge", m2_d, m1_d, d1_d, d2_d, threshold_cents=int(top_v * 0.96), target_group=top_s, validation_tier="strong_subgroup", subgroup_max_rel_shift=0.25)

    con_o = build_clean_warehouse(WarehouseSpec("olist"))
    kpi_o = eval_kpi_sql(con_o, WorkloadSpec("tmp_o", "store_rev", "threshold_ge", 201805, 201804, 20180401, 20180531))
    # Olist PR May 2018: under same_region_only=True ("South": PR, SC, RS) + strong_subgroup (beta=0.04 on PR, ~302k out of 7.56M)
    wl_o = WorkloadSpec("olist_mixed", "store_rev", "threshold_ge", 201805, 201804, 20180401, 20180531, threshold_cents=int(kpi_o["PR"] * 0.96), target_group="PR", validation_tier="strong_subgroup", subgroup_max_rel_shift=0.05)

    mixed_rows = []
    for name, con, wl, sr_flag, b_cost in [
        ("ds_mixed", con_ds, wl_ds, False, 10),
        ("olist_mixed", con_o, wl_o, True, 8),
    ]:
        g_reass = FaultGrammar(("reassign_store",), max_edit_cost=b_cost, same_region_only=sr_flag)
        g_shift = FaultGrammar(("date_shift",), max_date_shift_days=3, max_edit_cost=b_cost)
        g_joint = FaultGrammar(("reassign_store", "date_shift"), max_date_shift_days=3, max_edit_cost=b_cost, same_region_only=sr_flag)
        for s in seeds:
            r_sr = run_v2_structure_aware(con, wl, g_reass, seed=s, time_budget_sec=8.0)
            r_ds = run_v2_structure_aware(con, wl, g_shift, seed=s, time_budget_sec=8.0)
            r_v1j = run_joint_v1(con, wl, g_joint, seed=s, time_budget_sec=8.0)
            r_v2j = run_joint_v2(con, wl, g_joint, seed=s, time_budget_sec=8.0)
            ops_used = "+".join(sorted({e.op_type for e in r_v2j.edits})) if r_v2j.found else "none"
            mixed_rows.append({
                "workload": name, "seed": s,
                "v2_reass_succ": r_sr.found, "v2_reass_c": r_sr.verification.edit_cost if r_sr.found else None,
                "v2_shift_succ": r_ds.found, "v2_shift_c": r_ds.verification.edit_cost if r_ds.found else None,
                "v1_joint_succ": r_v1j.found, "v1_joint_sec": round(r_v1j.total_time_sec, 4), "v1_joint_c": r_v1j.verification.edit_cost if r_v1j.found else None,
                "v2_joint_succ": r_v2j.found, "v2_joint_sec": round(r_v2j.total_time_sec, 4), "v2_joint_c": r_v2j.verification.edit_cost if r_v2j.found else None,
                "ops_used": ops_used,
            })

    df_mix = pd.DataFrame(mixed_rows)
    print("=== MIXED MULTI-OP RESULTS ===")
    print(df_mix.groupby("workload").agg(
        reass_succ=("v2_reass_succ", "mean"),
        shift_succ=("v2_shift_succ", "mean"),
        v1j_succ=("v1_joint_succ", "mean"), v1j_sec=("v1_joint_sec", "median"),
        v2j_succ=("v2_joint_succ", "mean"), v2j_sec=("v2_joint_sec", "median"),
        v2j_cost=("v2_joint_c", "median"),
    ).to_string())
    print("Mixed ops triggered:", df_mix.groupby(["workload", "ops_used"]).size().to_dict())
    print("Olist mixed single-op med costs:", {
        "reass": float(df_mix[df_mix["workload"] == "olist_mixed"]["v2_reass_c"].median()),
        "shift": float(df_mix[df_mix["workload"] == "olist_mixed"]["v2_shift_c"].median()),
        "joint": float(df_mix[df_mix["workload"] == "olist_mixed"]["v2_joint_c"].median()),
    })

    # 2. Closing the RQ4 Loop with Rule 4 (Boundary-Flux Conservation) on Commercial date_shift & benign jitter
    con_u = build_clean_warehouse(WarehouseSpec("uci_retail"))
    kpi_u = eval_kpi_sql(con_u, WorkloadSpec("u", "store_rev", "threshold_ge", 201108, 201107, 20110701, 20110831))
    wl_o_sh = WorkloadSpec("olist_shift", "store_rev", "threshold_ge", 201805, 201804, 20180401, 20180531, threshold_cents=int(kpi_o["PR"] * 0.98), target_group="PR", validation_tier="schema_balancing")
    wl_u_sh = WorkloadSpec("uci_shift_2m", "store_rev", "threshold_ge", 201108, 201107, 20110701, 20110831, threshold_cents=int(kpi_u["Germany"] * 0.99), target_group="Germany", validation_tier="schema_balancing")
    g_sh = FaultGrammar(("date_shift",), max_date_shift_days=3, max_edit_cost=12)

    flux_det = 0
    flux_tot = 0
    flux_times = []
    for ds_name, c_obj, w_obj in [("olist", con_o, wl_o_sh), ("uci", con_u, wl_u_sh)]:
        for s in seeds:
            out = run_v2_structure_aware(c_obj, w_obj, g_sh, seed=s, time_budget_sec=8.0)
            if out.found:
                s3 = derive_supplemental_suite(c_obj, w_obj, max_store_share_rel_shift=0.025)
                det3, _, t3 = evaluate_supplemental_sql(c_obj, w_obj, s3, edits=out.edits)
                det4, t4 = _eval_boundary_flux_guard(c_obj, w_obj, edits=out.edits)
                flux_det += int(det3 or det4)
                flux_tot += 1
                flux_times.append(t3 + t4)

    # Check benign +/-1.5% jitter zero false alarms with 4-rule suite
    benign_fp = 0
    for ds_name, c_obj, w_obj in [("olist", con_o, wl_o_sh), ("uci", con_u, wl_u_sh)]:
        stores = [r[0] for r in c_obj.execute("SELECT store_id FROM DimStore").fetchall()]
        s3 = derive_supplemental_suite(c_obj, w_obj, max_store_share_rel_shift=0.025)
        for b in range(1, 11):
            rng = random.Random(5000 + b)
            jit = {st: 1.0 + rng.uniform(-0.015, 0.015) for st in stores}
            det3, _, t3 = evaluate_supplemental_sql(c_obj, w_obj, s3, benign_scale_jitter=jit)
            det4, t4 = _eval_boundary_flux_guard(c_obj, w_obj, jitter=jit)
            benign_fp += int(det3 or det4)
            flux_times.append(t3 + t4)

    print(f"\n=== 4-RULE FLUX GUARD ON REAL DATE_SHIFT ===")
    print(f"Commercial date_shift detected: {flux_det}/{flux_tot} | Benign FPs: {benign_fp}/20 | Med 4-rule sec: {pd.Series(flux_times).median():.4f}")
    out_json = {
        "mixed": df_mix.groupby("workload").agg(
            reass_succ=("v2_reass_succ", "mean"),
            reass_med_c=("v2_reass_c", "median"),
            shift_succ=("v2_shift_succ", "mean"),
            shift_med_c=("v2_shift_c", "median"),
            v1j_succ=("v1_joint_succ", "mean"),
            v1j_med_sec=("v1_joint_sec", "median"),
            v2j_succ=("v2_joint_succ", "mean"),
            v2j_med_sec=("v2_joint_sec", "median"),
            v2j_med_c=("v2_joint_c", "median"),
        ).reset_index().to_dict(orient="records"),
        "flux_guard_rq4": {
            "commercial_date_shift_detected": int(flux_det),
            "commercial_date_shift_total": int(flux_tot),
            "commercial_benign_fp": int(benign_fp),
            "commercial_benign_total": 20,
            "median_4rule_sec": round(float(pd.Series(flux_times).median()), 6),
        },
    }
    (manifest_dir / "mixed_and_flux.json").write_text(json.dumps(out_json, indent=2))
    con_ds.close(); con_o.close(); con_u.close()


if __name__ == "__main__":
    main()
