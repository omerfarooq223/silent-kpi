"""Run extended sensitivity, optimality-gap, longitudinal, and witness experiments:
E1. Prefix multiplier sensitivity sweep (M in {1B, 2B, 4B, 8B}).
E2. Large-scale 10-seed projected optimality gap (V2 vs. V1+DepProj on 8k-34.5k rows).
E3. Adaptive rolling seasonal/IQR longitudinal store-share guard vs. static +/-2.5% band.
E4. Verbatim real-world witness case-study walkthroughs (Olist & Full 530k UCI).
"""

from __future__ import annotations

import json
import time
import uuid

import numpy as np
import pandas as pd

from research.experiments.run_benchmark import MANIFEST_DIR
from research.faults.grammar import FaultGrammar
from research.method.v2_structure_aware import run_v2_structure_aware
from research.schemas.warehouse import WarehouseSpec, build_clean_warehouse
from research.workloads.specs import WorkloadSpec, eval_kpi_sql, pick_default_months


def run_prefix_sensitivity(con_ds, con_o, m1_d, m2_d, d1_d, d2_d, top_s, sec_s, top_v) -> pd.DataFrame:
    print("[E1] Running prefix multiplier sensitivity sweep (1B, 2B, 4B, 8B)...")
    seeds = [11, 22, 33, 44, 55]
    workloads = [
        (con_ds, "tpcds", WorkloadSpec("ds_margin_tight", "store_rev", "threshold_ge", m2_d, m1_d, d1_d, d2_d, threshold_cents=int(top_v * 0.99), target_group=top_s, validation_tier="schema_balancing"), FaultGrammar(("reassign_store",), max_edit_cost=12)),
        (con_ds, "tpcds", WorkloadSpec("ds_rank_catbal", "store_rev", "pairwise_rank", m2_d, m1_d, d1_d, d2_d, target_group=top_s, compare_group=sec_s, validation_tier="schema_balancing", preserve_category_balance=True), FaultGrammar(("reassign_store",), max_edit_cost=20)),
        (con_o, "olist", WorkloadSpec("olist_rank_cat", "store_rev", "pairwise_rank", 201805, 201804, 20180401, 20180531, target_group="PR", compare_group="RJ", validation_tier="schema_balancing", preserve_category_balance=True), FaultGrammar(("reassign_store",), max_edit_cost=10)),
        (con_o, "olist", WorkloadSpec("olist_dup", "store_rev", "threshold_ge", 201805, 201804, 20180401, 20180531, threshold_cents=int(eval_kpi_sql(con_o, WorkloadSpec("t", "store_rev", "threshold_ge", 201805, 201804, 20180401, 20180531))["PR"] * 0.985), target_group="PR", validation_tier="schema_balancing"), FaultGrammar(("dup_omit",), max_edit_cost=10)),
    ]
    rows = []
    for con, bname, wl, gram in workloads:
        for mult in (1, 2, 4, 8):
            for s in seeds:
                met = {}
                out = run_v2_structure_aware(
                    con, wl, gram, seed=s, time_budget_sec=8.0,
                    metrics_out=met, prefix_mult=mult, min_pool=10,
                )
                rows.append({
                    "workload_id": wl.workload_id, "benchmark": bname,
                    "prefix_mult": mult, "seed": s,
                    "succ": bool(out.verification and out.verification.valid),
                    "total_sec": round(out.total_time_sec, 6),
                    "solver_sec": round(met.get("solver_sec", 0.0), 6),
                    "vars": int(met.get("n_solver_vars", 0)),
                    "prefix_stage": int(met.get("prefix_stage", -1)),
                    "prefix_rows": int(met.get("prefix_rows", -1)),
                    "edit_cost": int(out.verification.edit_cost) if (out.verification and out.verification.valid) else np.nan,
                })
    return pd.DataFrame(rows)


def run_large_projected_opt_gap(con_ds, con_o, con_u, m1_d, m2_d, d1_d, d2_d, top_s, sec_s, top_v, min_pos_pd_s) -> pd.DataFrame:
    print("[E2] Running 10-seed large-scale projected optimality gap (V2 vs. V1+DepProj)...")
    seeds10 = [11, 22, 33, 44, 55, 66, 77, 88, 99, 101]
    suite = [
        (con_ds, "tpcds", 8000, WorkloadSpec("ds_margin_tight", "store_rev", "threshold_ge", m2_d, m1_d, d1_d, d2_d, threshold_cents=int(top_v * 0.99), target_group=top_s, validation_tier="schema_balancing"), FaultGrammar(("reassign_store",), max_edit_cost=12)),
        (con_ds, "tpcds", 8000, WorkloadSpec("ds_tier_strong", "store_rev", "threshold_ge", m2_d, m1_d, d1_d, d2_d, threshold_cents=int(top_v * 0.97), target_group=top_s, validation_tier="strong_subgroup", subgroup_max_rel_shift=0.25), FaultGrammar(("reassign_store",), max_edit_cost=15)),
        (con_ds, "tpcds", 8000, WorkloadSpec("ds_rank_catbal", "store_rev", "pairwise_rank", m2_d, m1_d, d1_d, d2_d, target_group=top_s, compare_group=sec_s, validation_tier="schema_balancing", preserve_category_balance=True), FaultGrammar(("reassign_store",), max_edit_cost=20)),
        (con_ds, "tpcds", 8000, WorkloadSpec("ds_period_shift", "period_delta", "period_sign", m2_d, m1_d, d1_d, d2_d, target_group=min_pos_pd_s, validation_tier="schema_balancing"), FaultGrammar(("date_shift",), max_date_shift_days=5, max_edit_cost=15)),
        (con_o, "olist", 15637, WorkloadSpec("olist_rank_cat", "store_rev", "pairwise_rank", 201805, 201804, 20180401, 20180531, target_group="PR", compare_group="RJ", validation_tier="schema_balancing", preserve_category_balance=True), FaultGrammar(("reassign_store",), max_edit_cost=10)),
        (con_u, "uci_retail", 34483, WorkloadSpec("uci_rank_1m", "store_rev", "pairwise_rank", 201108, None, 20110801, 20110831, target_group="Germany", compare_group="EIRE", validation_tier="schema_balancing"), FaultGrammar(("reassign_store",), max_edit_cost=10)),
    ]
    rows = []
    for con, bname, nrows, wl, gram in suite:
        for s in seeds10:
            r_exact_proj = run_v2_structure_aware(
                con, wl, gram, seed=s, time_budget_sec=8.0,
                use_dep_proj=True, use_cap_prune=True, use_prefix_pool=False, method_label="v1_dep_proj",
            )
            r_v2 = run_v2_structure_aware(con, wl, gram, seed=s, time_budget_sec=8.0)
            c_ep = int(r_exact_proj.verification.edit_cost) if (r_exact_proj.verification and r_exact_proj.verification.valid) else np.nan
            c_v2 = int(r_v2.verification.edit_cost) if (r_v2.verification and r_v2.verification.valid) else np.nan
            rows.append({
                "workload_id": wl.workload_id, "benchmark": bname, "n_rows": nrows, "seed": s,
                "proj_opt_succ": bool(r_exact_proj.found), "proj_opt_sec": round(r_exact_proj.total_time_sec, 6), "proj_opt_cost": c_ep,
                "v2_succ": bool(r_v2.found), "v2_sec": round(r_v2.total_time_sec, 6), "v2_cost": c_v2,
                "gap": (c_v2 - c_ep) if (not np.isnan(c_v2) and not np.isnan(c_ep)) else np.nan,
            })
    return pd.DataFrame(rows)


def run_longitudinal_adaptive_guard(con_o, con_u) -> pd.DataFrame:
    print("[E3] Evaluating static +/-2.5% vs. adaptive longitudinal share guard...")
    rows = []
    configs = [
        ("olist", con_o, [201801, 201802, 201803, 201804, 201805], ["SP", "PR", "RJ", "MG", "SC"]),
        ("uci_retail", con_u, [201106, 201107, 201108, 201109, 201110, 201111], ["United Kingdom", "Germany", "France", "EIRE", "Netherlands"]),
    ]
    for bname, con, months, top_entities in configs:
        placeholders = ",".join(str(m) for m in months)
        data = con.execute(f"""
            WITH m AS (
                SELECT d.calendar_month cm, s.store_id sid, SUM(f.sales_cents)::DOUBLE rev
                FROM FactSales f JOIN DimStore s ON f.store_key = s.store_key JOIN DimDate d ON f.date_key = d.date_key
                WHERE d.calendar_month IN ({placeholders})
                GROUP BY 1, 2
            ), tot AS (SELECT cm, SUM(rev) tr FROM m GROUP BY 1)
            SELECT m.cm, m.sid, m.rev / NULLIF(tot.tr, 0) AS sh
            FROM m JOIN tot ON m.cm = tot.cm;
        """).fetchall()
        share_map = {(int(cm), str(sid)): float(sh) for cm, sid, sh in data}

        for sid in top_entities:
            hist = [share_map.get((m, sid), 0.0) for m in months]
            for i in range(2, len(months)):
                prev_sh = hist[i - 1]
                cur_sh = hist[i]
                rel_prev = abs(cur_sh - prev_sh) / max(prev_sh, 1e-9)
                static_alarm = rel_prev > 0.025

                # Adaptive rolling baseline: trailing relative volatility sigma_rel = max(rel_diffs up to i-1) or 2.5 * MAD
                trailing = hist[:i]
                med_tr = float(np.median(trailing))
                mad_tr = float(np.median(np.abs(np.array(trailing) - med_tr)))
                rel_band = max(0.025, 3.0 * (mad_tr / max(med_tr, 1e-9)))
                rel_med = abs(cur_sh - med_tr) / max(med_tr, 1e-9)
                adaptive_alarm = rel_med > rel_band

                rows.append({
                    "benchmark": bname, "store_id": sid, "month": months[i],
                    "prev_share": round(prev_sh, 5), "cur_share": round(cur_sh, 5),
                    "rel_shift_prev": round(rel_prev, 4), "adaptive_band": round(rel_band, 4),
                    "static_fp": bool(static_alarm), "adaptive_fp": bool(adaptive_alarm),
                })
    return pd.DataFrame(rows)


def extract_realworld_walkthroughs(con_o, con_u) -> dict:
    print("[E4] Extracting verbatim Olist and UCI 530k SQL-verified witness examples...")
    examples = {}

    # 1. Olist Apr-May 2018 rank+category balance witness
    wl_o = WorkloadSpec("olist_rank_cat", "store_rev", "pairwise_rank", 201805, 201804, 20180401, 20180531, target_group="PR", compare_group="RJ", validation_tier="schema_balancing", preserve_category_balance=True)
    clean_o = eval_kpi_sql(con_o, wl_o)
    out_o = run_v2_structure_aware(con_o, wl_o, FaultGrammar(("reassign_store",), max_edit_cost=10), seed=11, time_budget_sec=8.0)
    store_lookup_o = dict(con_o.execute("SELECT store_key, store_id FROM DimStore").fetchall())
    o_edits = []
    for e in out_o.edits:
        r = con_o.execute("""
            SELECT f.row_id, s.store_id, f.date_key, p.category, f.sales_cents
            FROM FactSales f JOIN DimStore s ON f.store_key=s.store_key JOIN DimProduct p ON f.product_key=p.product_key
            WHERE f.row_id = ?
        """, [e.row_id]).fetchone()
        o_edits.append({
            "row_id": int(r[0]), "orig_store": str(r[1]), "new_store": str(store_lookup_o[e.new_store_key]),
            "date_key": int(r[2]), "category": str(r[3]), "sales_cents": int(r[4]),
        })
    moved_o = sum(x["sales_cents"] for x in o_edits if x["orig_store"] == "PR")
    recv_rj = sum(x["sales_cents"] for x in o_edits if x["new_store"] == "RJ")
    examples["olist_rank_cat"] = {
        "clean_PR": clean_o["PR"],
        "clean_RJ": clean_o["RJ"],
        "dirty_PR": out_o.verification.kpi_perturbed_target,
        "dirty_RJ": clean_o["RJ"] + recv_rj,
        "max_h_diff": out_o.verification.max_h_diff,
        "edits": o_edits,
        "time_sec": round(out_o.total_time_sec, 4),
    }

    # 2. UCI Full 530k witness
    u_min_dk, u_max_dk = [int(x) for x in con_u.execute("SELECT MIN(date_key), MAX(date_key) FROM FactSales").fetchone()]
    wl_u = WorkloadSpec("uci_full_530k", "store_rev", "pairwise_rank", 201111, 201110, u_min_dk, u_max_dk, target_group="France", compare_group="EIRE", validation_tier="schema_balancing")
    clean_u = eval_kpi_sql(con_u, wl_u)
    out_u = run_v2_structure_aware(con_u, wl_u, FaultGrammar(("reassign_store",), max_edit_cost=10), seed=11, time_budget_sec=8.0)
    store_lookup_u = dict(con_u.execute("SELECT store_key, store_id FROM DimStore").fetchall())
    u_edits = []
    for e in out_u.edits:
        r = con_u.execute("""
            SELECT f.row_id, s.store_id, f.date_key, p.product_id, f.sales_cents
            FROM FactSales f JOIN DimStore s ON f.store_key=s.store_key JOIN DimProduct p ON f.product_key=p.product_key
            WHERE f.row_id = ?
        """, [e.row_id]).fetchone()
        u_edits.append({
            "row_id": int(r[0]), "orig_store": str(r[1]), "new_store": str(store_lookup_u[e.new_store_key]),
            "date_key": int(r[2]), "stock_code": str(r[3]), "sales_cents": int(r[4]),
        })
    recv_ei = sum(x["sales_cents"] for x in u_edits if x["new_store"] == "EIRE")
    examples["uci_full_530k"] = {
        "clean_france": clean_u["France"],
        "clean_eire": clean_u["EIRE"],
        "dirty_france": out_u.verification.kpi_perturbed_target,
        "dirty_eire": clean_u["EIRE"] + recv_ei,
        "max_h_diff": out_u.verification.max_h_diff,
        "edits": u_edits,
        "time_sec": round(out_u.total_time_sec, 4),
    }
    return examples


def main() -> None:
    MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()

    con_ds = build_clean_warehouse(WarehouseSpec("tpcds", scale_factor=1.0, seed=42, max_fact_rows=10000))
    m1_d, m2_d, d1_d, d2_d = pick_default_months(con_ds)
    kpi_ds = eval_kpi_sql(con_ds, WorkloadSpec("tmp", "store_rev", "threshold_ge", m2_d, m1_d, d1_d, d2_d))
    sorted_ds = sorted(kpi_ds.items(), key=lambda x: x[1], reverse=True)
    top_s, top_v = sorted_ds[0]
    sec_s, _ = sorted_ds[1]
    kpi_pd = eval_kpi_sql(con_ds, WorkloadSpec("tmp_pd", "period_delta", "period_sign", m2_d, m1_d, d1_d, d2_d))
    pos_pd = [(g, v) for g, v in kpi_pd.items() if v > 0]
    min_pos_pd_s, _ = min(pos_pd, key=lambda kv: kv[1]) if pos_pd else (top_s, 1.0)

    con_o = build_clean_warehouse(WarehouseSpec("olist"))
    con_u = build_clean_warehouse(WarehouseSpec("uci_retail"))

    df_j1 = run_prefix_sensitivity(con_ds, con_o, m1_d, m2_d, d1_d, d2_d, top_s, sec_s, top_v)
    df_j1.to_csv(MANIFEST_DIR / "sensitivity_runs.csv", index=False)

    df_j2 = run_large_projected_opt_gap(con_ds, con_o, con_u, m1_d, m2_d, d1_d, d2_d, top_s, sec_s, top_v, min_pos_pd_s)
    df_j2.to_csv(MANIFEST_DIR / "large_opt_gap.csv", index=False)

    df_j3 = run_longitudinal_adaptive_guard(con_o, con_u)
    df_j3.to_csv(MANIFEST_DIR / "longitudinal_guards.csv", index=False)

    ex_j4 = extract_realworld_walkthroughs(con_o, con_u)

    con_ds.close()
    con_o.close()
    con_u.close()

    summary = {
        "wall_sec": round(time.perf_counter() - t0, 2),
        "j1_sensitivity": df_j1.groupby(["prefix_mult"]).agg(
            succ=("succ", "mean"),
            med_sec=("total_sec", "median"),
            med_vars=("vars", "median"),
            stage1_rate=("prefix_stage", lambda s: float((s == 1).mean())),
            med_cost=("edit_cost", "median"),
        ).reset_index().to_dict(orient="records"),
        "j1_by_workload": df_j1.groupby(["workload_id", "prefix_mult"]).agg(
            succ=("succ", "mean"),
            med_sec=("total_sec", "median"),
            med_vars=("vars", "median"),
            stage=("prefix_stage", "median"),
            med_cost=("edit_cost", "median"),
        ).reset_index().to_dict(orient="records"),
        "j2_large_opt_gap": {
            "total_pairs": int(len(df_j2)),
            "both_solved": int((df_j2["proj_opt_succ"] & df_j2["v2_succ"]).sum()),
            "zero_gap_count": int((df_j2["gap"] == 0).sum()),
            "max_gap": float(df_j2["gap"].max()) if df_j2["gap"].notna().any() else None,
            "by_workload": df_j2.groupby("workload_id").agg(
                n=("seed", "count"),
                proj_succ=("proj_opt_succ", "mean"),
                v2_succ=("v2_succ", "mean"),
                zero_gap=("gap", lambda s: int((s == 0).sum())),
                proj_med_sec=("proj_opt_sec", "median"),
                v2_med_sec=("v2_sec", "median"),
                med_cost=("v2_cost", "median"),
            ).reset_index().to_dict(orient="records"),
        },
        "j3_longitudinal": df_j3.groupby("benchmark").agg(
            transitions=("month", "count"),
            static_fp_count=("static_fp", "sum"),
            static_fp_rate=("static_fp", "mean"),
            adaptive_fp_count=("adaptive_fp", "sum"),
            adaptive_fp_rate=("adaptive_fp", "mean"),
            med_adaptive_band=("adaptive_band", "median"),
        ).reset_index().to_dict(orient="records"),
        "j4_walkthroughs": ex_j4,
    }
    (MANIFEST_DIR / "extended_experiments.json").write_text(json.dumps(summary, indent=2))

    print("\n=== E1 SENSITIVITY ===")
    print(pd.DataFrame(summary["j1_sensitivity"]).to_string(index=False))
    print("\n=== E2 LARGE-SCALE OPTIMALITY GAP (10 SEEDS) ===")
    print(json.dumps(summary["j2_large_opt_gap"], indent=2))
    print("\n=== E3 LONGITUDINAL GUARDS ===")
    print(pd.DataFrame(summary["j3_longitudinal"]).to_string(index=False))
    print("\n=== E4 REAL-WORLD WALKTHROUGHS ===")
    print("Olist edits:", ex_j4["olist_rank_cat"]["edits"])
    print("UCI 530k edits:", ex_j4["uci_full_530k"]["edits"])


if __name__ == "__main__":
    main()
