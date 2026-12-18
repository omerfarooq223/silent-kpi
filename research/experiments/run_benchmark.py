"""Full Gate G3/G4 reproducible benchmark runner and statistical aggregator."""

from __future__ import annotations

from dataclasses import asdict
import json
import os
from pathlib import Path
import platform
import random
import time
import uuid

import duckdb
import numpy as np
import ortools
import pandas as pd
from scipy import stats

from research.baselines.v0_mutations import SearchOutcome, run_v0_baseline
from research.baselines.v1_generic_solver import run_v1_cpsat
from research.baselines.v3_exact import run_v3_exact
from research.faults.grammar import FaultGrammar
from research.method.assertion_synthesis import derive_supplemental_suite, evaluate_supplemental_sql
from research.method.v2_structure_aware import run_v2_diverse_witnesses, run_v2_structure_aware
from research.schemas.warehouse import WarehouseSpec, build_clean_warehouse
from research.workloads.specs import WorkloadSpec, eval_kpi_sql, pick_default_months


MANIFEST_DIR = Path("research/experiments/manifests")


def _sys_info() -> str:
    return f"{platform.system()} {platform.machine()} | Python {platform.python_version()} | DuckDB {duckdb.__version__} | OR-Tools {ortools.__version__}"


def _record_row(
    run_id: str,
    seed: int,
    benchmark: str,
    n_rows: int,
    n_groups: int,
    wl: WorkloadSpec,
    margin_regime: str,
    fault_op: str,
    edit_budget: int,
    time_budget: float,
    out: SearchOutcome,
) -> dict:
    return {
        "run_id": run_id,
        "seed": seed,
        "benchmark": benchmark,
        "n_rows": n_rows,
        "n_groups": n_groups,
        "workload_id": wl.workload_id,
        "query_template": wl.query_template,
        "decision_type": wl.decision_type,
        "margin_regime": margin_regime,
        "fault_op": fault_op,
        "validation_tier": wl.validation_tier,
        "edit_budget": edit_budget,
        "time_budget_sec": time_budget,
        "method": out.method,
        "found": bool(out.found),
        "sql_verified": bool(out.verification.valid) if out.verification else False,
        "status": out.status,
        "time_to_first_sec": round(out.time_to_first_sec, 6) if out.time_to_first_sec is not None else np.nan,
        "total_time_sec": round(out.total_time_sec, 6),
        "edit_cost": int(out.verification.edit_cost) if (out.verification and out.verification.valid) else np.nan,
        "candidates_evaluated": int(out.candidates_evaluated),
        "duckdb_version": duckdb.__version__,
        "ortools_version": ortools.__version__,
        "system_info": _sys_info(),
    }


def run_scaling_and_main_suite(seeds: list[int]) -> pd.DataFrame:
    records: list[dict] = []
    time_budget = 8.0

    # 1. Scaling Sweep on TPC-DS SF=1.0 (reassign_store, tight 1.5% threshold)
    for n_rows in (2000, 5000, 10000, 20000, 35000):
        con = build_clean_warehouse(WarehouseSpec("tpcds", scale_factor=1.0, seed=42, max_fact_rows=n_rows))
        m1, m2, d1, d2 = pick_default_months(con)
        wl0 = WorkloadSpec(f"scale_{n_rows}", "store_rev", "threshold_ge", m2, m1, d1, d2)
        kpi = eval_kpi_sql(con, wl0)
        top_s, top_v = max(kpi.items(), key=lambda kv: kv[1])
        win_rows = int(con.execute("SELECT COUNT(*) FROM FactSales WHERE date_key BETWEEN ? AND ?", [d1, d2]).fetchone()[0])

        wl = WorkloadSpec(
            **{**wl0.__dict__, "target_group": top_s, "threshold_cents": int(top_v * 0.985), "validation_tier": "schema_balancing"}
        )
        gram = FaultGrammar(allowed_ops=("reassign_store",), max_edit_cost=15)

        for seed in seeds:
            for method_name in ("v0_random", "v0_stratified", "v0_targeted", "v1_cpsat", "v2_structure"):
                rid = uuid.uuid4().hex[:10]
                if method_name.startswith("v0_"):
                    out = run_v0_baseline(con, wl, gram, variant=method_name, seed=seed, time_budget_sec=time_budget, max_candidates=150)
                elif method_name == "v1_cpsat":
                    out = run_v1_cpsat(con, wl, gram, seed=seed, time_budget_sec=time_budget)
                else:
                    out = run_v2_structure_aware(con, wl, gram, seed=seed, time_budget_sec=time_budget)
                records.append(_record_row(rid, seed, "tpcds", win_rows, len(kpi), wl, "tight_1.5pct", "reassign_store", 15, time_budget, out))
        con.close()

    # 2. Multi-Mechanism, Multi-Template, Validation-Tier, and Margin Generalization (TPC-DS 10k & TPC-H 15k)
    # TPC-DS 10k slice
    con_ds = build_clean_warehouse(WarehouseSpec("tpcds", scale_factor=1.0, seed=42, max_fact_rows=10000))
    m1, m2, d1, d2 = pick_default_months(con_ds)
    win_ds = int(con_ds.execute("SELECT COUNT(*) FROM FactSales WHERE date_key BETWEEN ? AND ?", [d1, d2]).fetchone()[0])

    # Build scenario specs on TPC-DS
    kpi_rev = eval_kpi_sql(con_ds, WorkloadSpec("tmp", "store_rev", "threshold_ge", m2, m1, d1, d2))
    sorted_rev = sorted(kpi_rev.items(), key=lambda kv: kv[1], reverse=True)
    top_s, top_v = sorted_rev[0]
    sec_s, sec_v = sorted_rev[1]

    kpi_cat = eval_kpi_sql(con_ds, WorkloadSpec("tmp_cat", "store_cat_rev", "threshold_ge", m2, m1, d1, d2))
    top_cat_g, top_cat_v = max(kpi_cat.items(), key=lambda kv: kv[1])

    kpi_pd = eval_kpi_sql(con_ds, WorkloadSpec("tmp_pd", "period_delta", "period_sign", m2, m1, d1, d2))
    pos_pd = [(k, v) for k, v in kpi_pd.items() if v > 0]
    min_pos_pd_s, _ = min(pos_pd, key=lambda kv: kv[1]) if pos_pd else (top_s, 1.0)

    kpi_avg = eval_kpi_sql(con_ds, WorkloadSpec("tmp_avg", "store_avg_ticket", "threshold_ge", m2, m1, d1, d2))
    top_avg_s, top_avg_v = max(kpi_avg.items(), key=lambda kv: kv[1])

    ds_scenarios: list[tuple[WorkloadSpec, FaultGrammar, str]] = [
        # Margin sweep (tight vs medium vs infeasible) under schema_balancing
        (WorkloadSpec("ds_margin_tight", "store_rev", "threshold_ge", m2, m1, d1, d2, int(top_v * 0.99), top_s, None, 0, "schema_balancing"),
         FaultGrammar(("reassign_store",), max_edit_cost=12), "tight_1pct"),
        (WorkloadSpec("ds_margin_med", "store_rev", "threshold_ge", m2, m1, d1, d2, int(top_v * 0.96), top_s, None, 0, "schema_balancing"),
         FaultGrammar(("reassign_store",), max_edit_cost=15), "medium_4pct"),
        (WorkloadSpec("ds_infeasible", "store_rev", "threshold_ge", m2, m1, d1, d2, int(top_v * 0.50), top_s, None, 0, "strong_subgroup", 0.25),
         FaultGrammar(("reassign_store",), max_edit_cost=10), "infeasible_50pct"),
        # Validation tier comparison
        (WorkloadSpec("ds_tier_schema", "store_rev", "threshold_ge", m2, m1, d1, d2, int(top_v * 0.97), top_s, None, 0, "schema_only"),
         FaultGrammar(("reassign_store",), max_edit_cost=15), "medium_3pct"),
        (WorkloadSpec("ds_tier_strong", "store_rev", "threshold_ge", m2, m1, d1, d2, int(top_v * 0.97), top_s, None, 0, "strong_subgroup", 0.25),
         FaultGrammar(("reassign_store",), max_edit_cost=15), "medium_3pct"),
        # Pairwise rank with category balancing
        (WorkloadSpec("ds_rank_catbal", "store_rev", "pairwise_rank", m2, m1, d1, d2, None, top_s, sec_s, 0, "schema_balancing", preserve_category_balance=True),
         FaultGrammar(("reassign_store",), max_edit_cost=20), "rank_gap"),
        # Store x Category grain
        (WorkloadSpec("ds_store_cat", "store_cat_rev", "threshold_ge", m2, m1, d1, d2, int(top_cat_v * 0.96), top_cat_g, None, 0, "schema_balancing"),
         FaultGrammar(("reassign_store",), max_edit_cost=12), "medium_4pct"),
        # Period-over-period sign flip via date_shift
        (WorkloadSpec("ds_period_shift", "period_delta", "period_sign", m2, m1, d1, d2, None, min_pos_pd_s, None, 0, "schema_balancing"),
         FaultGrammar(("date_shift",), max_date_shift_days=5, max_edit_cost=15), "period_sign"),
        # Paired dup_omit under exact balancing
        (WorkloadSpec("ds_dup_omit", "store_rev", "threshold_ge", m2, m1, d1, d2, int(top_v - 4000), top_s, None, 0, "schema_balancing"),
         FaultGrammar(("dup_omit",), max_edit_cost=8), "exact_pair"),
        # Average ticket ratio
        (WorkloadSpec("ds_avg_ticket", "store_avg_ticket", "threshold_ge", m2, m1, d1, d2, int(top_avg_v * 0.995), top_avg_s, None, 0, "schema_balancing"),
         FaultGrammar(("reassign_store",), max_edit_cost=12), "ratio_0.5pct"),
    ]

    for wl, gram, m_regime in ds_scenarios:
        n_grp = len(eval_kpi_sql(con_ds, wl))
        for seed in seeds:
            for method_name in ("v0_random", "v0_targeted", "v1_cpsat", "v2_structure"):
                rid = uuid.uuid4().hex[:10]
                if method_name.startswith("v0_"):
                    out = run_v0_baseline(con_ds, wl, gram, variant=method_name, seed=seed, time_budget_sec=time_budget, max_candidates=150)
                elif method_name == "v1_cpsat":
                    out = run_v1_cpsat(con_ds, wl, gram, seed=seed, time_budget_sec=time_budget)
                else:
                    out = run_v2_structure_aware(con_ds, wl, gram, seed=seed, time_budget_sec=time_budget)
                records.append(_record_row(rid, seed, "tpcds", win_ds, n_grp, wl, m_regime, gram.allowed_ops[0], gram.max_edit_cost, time_budget, out))
    con_ds.close()

    # 3. TPC-H Cross-Schema Generalization (25 stores, same-region restriction)
    con_h = build_clean_warehouse(WarehouseSpec("tpch", scale_factor=0.05, seed=42, max_fact_rows=15000))
    m1_h, m2_h, d1_h, d2_h = pick_default_months(con_h)
    win_h = int(con_h.execute("SELECT COUNT(*) FROM FactSales WHERE date_key BETWEEN ? AND ?", [d1_h, d2_h]).fetchone()[0])
    kpi_h = eval_kpi_sql(con_h, WorkloadSpec("tmp_h", "store_rev", "threshold_ge", m2_h, m1_h, d1_h, d2_h))
    top_hs, top_hv = max(kpi_h.items(), key=lambda kv: kv[1])
    kpi_h_cnt = eval_kpi_sql(con_h, WorkloadSpec("tmp_hc", "store_cnt", "threshold_ge", m2_h, m1_h, d1_h, d2_h))
    top_hcs, top_hcv = max(kpi_h_cnt.items(), key=lambda kv: kv[1])

    tpch_scenarios = [
        (WorkloadSpec("tpch_rev_region", "store_rev", "threshold_ge", m2_h, m1_h, d1_h, d2_h, int(top_hv * 0.90), top_hs, None, 0, "strong_subgroup", 0.25),
         FaultGrammar(("reassign_store",), max_edit_cost=12, same_region_only=True), "tight_10pct"),
        (WorkloadSpec("tpch_cnt", "store_cnt", "threshold_ge", m2_h, m1_h, d1_h, d2_h, int(top_hcv - 3), top_hcs, None, 0, "schema_balancing"),
         FaultGrammar(("reassign_store",), max_edit_cost=10), "cnt_3"),
    ]
    for wl, gram, m_regime in tpch_scenarios:
        n_grp = len(eval_kpi_sql(con_h, wl))
        for seed in seeds:
            for method_name in ("v0_targeted", "v1_cpsat", "v2_structure"):
                rid = uuid.uuid4().hex[:10]
                if method_name.startswith("v0_"):
                    out = run_v0_baseline(con_h, wl, gram, variant=method_name, seed=seed, time_budget_sec=time_budget, max_candidates=150)
                elif method_name == "v1_cpsat":
                    out = run_v1_cpsat(con_h, wl, gram, seed=seed, time_budget_sec=time_budget)
                else:
                    out = run_v2_structure_aware(con_h, wl, gram, seed=seed, time_budget_sec=time_budget)
                records.append(_record_row(rid, seed, "tpch", win_h, n_grp, wl, m_regime, gram.allowed_ops[0], gram.max_edit_cost, time_budget, out))
    con_h.close()

    # 4. Exact V3 Optimality Gap Check on Small Instances (5 seeds)
    for seed in seeds:
        con_syn = build_clean_warehouse(WarehouseSpec("synthetic", seed=seed, max_fact_rows=20))
        m1_s, _, dk1_s, dk2_s = pick_default_months(con_syn)
        kpi_s = eval_kpi_sql(con_syn, WorkloadSpec("tmp_s", "store_rev", "threshold_ge", m1_s, None, dk1_s, dk2_s))
        ts, tv = max(kpi_s.items(), key=lambda kv: kv[1])
        wl_s = WorkloadSpec("syn_exact", "store_rev", "threshold_ge", m1_s, None, dk1_s, dk2_s, int(tv - 2500), ts, None, 0, "schema_balancing")
        gram_s = FaultGrammar(("reassign_store",), max_edit_cost=4)
        for fn, mname in ((run_v3_exact, "v3_exact"), (run_v1_cpsat, "v1_cpsat"), (run_v2_structure_aware, "v2_structure")):
            rid = uuid.uuid4().hex[:10]
            if mname == "v3_exact":
                out = fn(con_syn, wl_s, gram_s, max_depth=3, time_budget_sec=10.0)
            else:
                out = fn(con_syn, wl_s, gram_s, seed=seed, time_budget_sec=10.0)
            records.append(_record_row(rid, seed, "synthetic", 20, len(kpi_s), wl_s, "exact_grid", "reassign_store", 4, 10.0, out))
        con_syn.close()

    return pd.DataFrame(records)


def run_rq4_heldout_assertions() -> pd.DataFrame:
    """Evaluate RQ4/H3: held-out silent fault detection vs benign jitter false positives."""
    con = build_clean_warehouse(WarehouseSpec("tpcds", scale_factor=1.0, seed=42, max_fact_rows=10000))
    m1, m2, d1, d2 = pick_default_months(con)
    kpi = eval_kpi_sql(con, WorkloadSpec("tmp", "store_rev", "threshold_ge", m2, m1, d1, d2))
    stores_sorted = sorted(kpi.items(), key=lambda kv: kv[1], reverse=True)

    suite = derive_supplemental_suite(con, WorkloadSpec("cal", "store_rev", "threshold_ge", m2, m1, d1, d2),
                                      max_store_share_rel_shift=0.025, max_boundary_ratio_shift=0.10, flag_new_exact_duplicates=True)

    rows_rq4: list[dict] = []

    # Generate held-out witnesses across different stores & mechanisms (held-out from suite calibration)
    for idx, (sid, s_val) in enumerate(stores_sorted[:4]):
        # Reassignment witnesses at 2.5% and 4% shift
        for pct in (0.025, 0.04):
            wl = WorkloadSpec(f"ho_reas_{idx}_{pct}", "store_rev", "threshold_ge", m2, m1, d1, d2, int(s_val * (1.0 - pct)), sid, None, 0, "schema_balancing")
            out = run_v2_structure_aware(con, wl, FaultGrammar(("reassign_store",), max_edit_cost=20), seed=100 + idx, time_budget_sec=6.0)
            if out.found:
                det, rules, dt = evaluate_supplemental_sql(con, wl, suite, edits=out.edits)
                rows_rq4.append({"case_type": "heldout_fault", "mechanism": "reassign_store", "target": sid, "detected": det, "rules": ";".join(rules), "eval_sec": round(dt, 5)})

        # Date shift witness
        wl_ds = WorkloadSpec(f"ho_ds_{idx}", "store_rev", "threshold_ge", m2, m1, d1, d2, int(s_val * 0.97), sid, None, 0, "schema_balancing")
        out_ds = run_v2_structure_aware(con, wl_ds, FaultGrammar(("date_shift",), max_date_shift_days=5, max_edit_cost=20), seed=200 + idx, time_budget_sec=6.0)
        if out_ds.found:
            det, rules, dt = evaluate_supplemental_sql(con, wl_ds, suite, edits=out_ds.edits)
            rows_rq4.append({"case_type": "heldout_fault", "mechanism": "date_shift", "target": sid, "detected": det, "rules": ";".join(rules), "eval_sec": round(dt, 5)})

        # Dup-omit witness
        wl_do = WorkloadSpec(f"ho_do_{idx}", "store_rev", "threshold_ge", m2, m1, d1, d2, int(s_val - 4000), sid, None, 0, "schema_balancing")
        out_do = run_v2_structure_aware(con, wl_do, FaultGrammar(("dup_omit",), max_edit_cost=8), seed=300 + idx, time_budget_sec=6.0)
        if out_do.found:
            det, rules, dt = evaluate_supplemental_sql(con, wl_do, suite, edits=out_do.edits)
            rows_rq4.append({"case_type": "heldout_fault", "mechanism": "dup_omit", "target": sid, "detected": det, "rules": ";".join(rules), "eval_sec": round(dt, 5)})

    # Benign natural variance (20 random +/- 1.5% store jitter scenarios -> measure false positive rate)
    wl_ref = WorkloadSpec("benign_ref", "store_rev", "threshold_ge", m2, m1, d1, d2)
    rng = random.Random(999)
    for b_idx in range(20):
        jitter = {sid: 1.0 + rng.uniform(-0.015, 0.015) for sid, _ in stores_sorted}
        det, rules, dt = evaluate_supplemental_sql(con, wl_ref, suite, benign_scale_jitter=jitter)
        rows_rq4.append({"case_type": "benign_jitter", "mechanism": "natural_variance_1.5pct", "target": f"b_{b_idx}", "detected": det, "rules": ";".join(rules), "eval_sec": round(dt, 5)})

    con.close()
    return pd.DataFrame(rows_rq4)


def compute_summary_stats(df: pd.DataFrame, df_rq4: pd.DataFrame) -> dict:
    summary: dict = {"system_info": _sys_info()}

    # Scaling summary (tpcds scale_* workloads)
    sc = df[df["workload_id"].str.startswith("scale_")].copy()
    scale_rows = []
    for (n_rows, method), g in sc.groupby(["n_rows", "method"]):
        t_vals = g["total_time_sec"].dropna()
        c_vals = g["edit_cost"].dropna()
        scale_rows.append({
            "n_rows": int(n_rows),
            "method": method,
            "success_rate": float(g["sql_verified"].mean()),
            "median_time_sec": float(t_vals.median()),
            "iqr_time_sec": float(t_vals.quantile(0.75) - t_vals.quantile(0.25)),
            "median_cost": float(c_vals.median()) if len(c_vals) else None,
        })
    summary["scaling"] = scale_rows

    # Paired V1 vs V2 comparison across all feasible runs where V1 and V2 ran
    v1 = df[(df["method"] == "v1_cpsat") & (df["margin_regime"] != "infeasible_50pct")].set_index(["workload_id", "seed"])
    v2 = df[(df["method"] == "v2_structure") & (df["margin_regime"] != "infeasible_50pct")].set_index(["workload_id", "seed"])
    common_idx = v1.index.intersection(v2.index)
    t1 = v1.loc[common_idx, "total_time_sec"].values
    t2 = v2.loc[common_idx, "total_time_sec"].values
    speedups = t1 / np.maximum(t2, 1e-6)
    wilcoxon_p = float(stats.wilcoxon(t1, t2).pvalue) if len(t1) >= 5 else None
    summary["paired_v1_vs_v2"] = {
        "n_pairs": int(len(common_idx)),
        "v1_success_rate": float(v1.loc[common_idx, "sql_verified"].mean()),
        "v2_success_rate": float(v2.loc[common_idx, "sql_verified"].mean()),
        "v1_median_time_sec": float(np.median(t1)),
        "v1_iqr_time_sec": float(np.percentile(t1, 75) - np.percentile(t1, 25)),
        "v2_median_time_sec": float(np.median(t2)),
        "v2_iqr_time_sec": float(np.percentile(t2, 75) - np.percentile(t2, 25)),
        "median_speedup": float(np.median(speedups)),
        "iqr_speedup": float(np.percentile(speedups, 75) - np.percentile(speedups, 25)),
        "wilcoxon_p": wilcoxon_p,
    }

    # Per-workload summary
    wl_rows = []
    for (wl_id, method), g in df[~df["workload_id"].str.startswith("scale_")].groupby(["workload_id", "method"]):
        wl_rows.append({
            "workload_id": wl_id,
            "method": method,
            "n_runs": int(len(g)),
            "success_rate": float(g["sql_verified"].mean()),
            "median_time_sec": float(g["total_time_sec"].median()),
            "iqr_time_sec": float(g["total_time_sec"].quantile(0.75) - g["total_time_sec"].quantile(0.25)),
            "median_cost": float(g["edit_cost"].dropna().median()) if len(g["edit_cost"].dropna()) else None,
        })
    summary["workloads"] = wl_rows

    # RQ4 stats
    faults = df_rq4[df_rq4["case_type"] == "heldout_fault"]
    benign = df_rq4[df_rq4["case_type"] == "benign_jitter"]
    summary["rq4"] = {
        "n_faults": int(len(faults)),
        "fault_detection_rate": float(faults["detected"].mean()) if len(faults) else 0.0,
        "by_mechanism": {
            m: {"n": int(len(g)), "detection_rate": float(g["detected"].mean())}
            for m, g in faults.groupby("mechanism")
        },
        "n_benign": int(len(benign)),
        "false_positive_rate": float(benign["detected"].mean()) if len(benign) else 0.0,
        "median_eval_sec": float(df_rq4["eval_sec"].median()),
    }
    return summary


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--rq4-only", action="store_true")
    args = ap.parse_args()

    MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
    seeds = [11, 22, 33, 44, 55]
    t0 = time.perf_counter()
    if args.rq4_only and (MANIFEST_DIR / "runs.csv").exists():
        df = pd.read_csv(MANIFEST_DIR / "runs.csv")
    else:
        df = run_scaling_and_main_suite(seeds)
        df.to_csv(MANIFEST_DIR / "runs.csv", index=False)
        df.to_parquet(MANIFEST_DIR / "runs.parquet", index=False)

    df_rq4 = run_rq4_heldout_assertions()
    summary = compute_summary_stats(df, df_rq4)
    summary["total_wall_sec"] = round(time.perf_counter() - t0, 2)

    df_rq4.to_csv(MANIFEST_DIR / "rq4_assertions.csv", index=False)
    with open(MANIFEST_DIR / "summary_stats.json", "w") as f:
        json.dump(summary, f, indent=2)

    print(f"Benchmark complete in {summary['total_wall_sec']}s. Rows logged: {len(df)} main, {len(df_rq4)} RQ4.")
    print("Paired V1 vs V2:", json.dumps(summary["paired_v1_vs_v2"], indent=2))
    print("RQ4:", json.dumps(summary["rq4"], indent=2))


if __name__ == "__main__":
    main()
