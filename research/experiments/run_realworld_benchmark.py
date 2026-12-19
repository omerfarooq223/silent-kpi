"""Run 5-seed evaluation on real-world Olist Brazilian E-Commerce (110k rows)
and UCI Online Retail (530k rows) datasets, plus real-world RQ4 assertion checks.
"""

from __future__ import annotations

import json
import time
import uuid

import numpy as np
import pandas as pd
from scipy import stats

from research.baselines.v0_mutations import run_v0_baseline
from research.baselines.v1_generic_solver import run_v1_cpsat
from research.experiments.run_benchmark import MANIFEST_DIR, _record_row, _sys_info
from research.faults.grammar import FaultGrammar
from research.method.assertion_synthesis import derive_supplemental_suite, evaluate_supplemental_sql
from research.method.v2_structure_aware import run_v2_structure_aware
from research.schemas.warehouse import WarehouseSpec, build_clean_warehouse
from research.workloads.specs import WorkloadSpec, eval_kpi_sql


def _paired_stats(df: pd.DataFrame) -> dict:
    v1 = df[df["method"] == "v1_cpsat"].set_index(["workload_id", "seed"])
    v2 = df[df["method"] == "v2_structure"].set_index(["workload_id", "seed"])
    common = v1.index.intersection(v2.index)
    t1 = v1.loc[common, "total_time_sec"].to_numpy()
    t2 = v2.loc[common, "total_time_sec"].to_numpy()
    s1 = v1.loc[common, "sql_verified"].to_numpy()
    s2 = v2.loc[common, "sql_verified"].to_numpy()
    ratios = t1 / np.maximum(t2, 1e-6)
    _, p_val = stats.wilcoxon(t1, t2, alternative="greater")
    return {
        "n_pairs": int(len(common)),
        "v1_success_rate": float(np.mean(s1)),
        "v2_success_rate": float(np.mean(s2)),
        "v1_median_time_sec": float(np.median(t1)),
        "v1_iqr_time_sec": float(np.percentile(t1, 75) - np.percentile(t1, 25)),
        "v2_median_time_sec": float(np.median(t2)),
        "v2_iqr_time_sec": float(np.percentile(t2, 75) - np.percentile(t2, 25)),
        "median_speedup": float(np.median(ratios)),
        "iqr_speedup": float(np.percentile(ratios, 75) - np.percentile(ratios, 25)),
        "wilcoxon_p": float(p_val),
    }


def main() -> None:
    MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
    seeds = [11, 22, 33, 44, 55]
    time_budget = 8.0
    records: list[dict] = []
    rq4_records: list[dict] = []

    t_start = time.perf_counter()

    # ------------------------------------------------------------------
    # 1. Olist Brazilian E-Commerce (110,197 delivered order items)
    # ------------------------------------------------------------------
    print("[Real-World 1/2] Loading Olist Brazilian E-Commerce star schema...")
    con_o = build_clean_warehouse(WarehouseSpec("olist"))
    kpi_o = eval_kpi_sql(con_o, WorkloadSpec("tmp_o", "store_rev", "threshold_ge", 201805, 201804, 20180401, 20180531))
    pr_val = kpi_o["PR"]
    kpi_os = eval_kpi_sql(con_o, WorkloadSpec("tmp_os", "scd_tier_rev", "threshold_ge", 201805, 201804, 20180401, 20180531))
    win_2m_o = int(con_o.execute("SELECT COUNT(*) FROM FactSales WHERE date_key BETWEEN 20180401 AND 20180531").fetchone()[0])
    win_full_o = int(con_o.execute("SELECT COUNT(*) FROM FactSales").fetchone()[0])
    o_min_dk, o_max_dk = [int(x) for x in con_o.execute("SELECT MIN(date_key), MAX(date_key) FROM FactSales").fetchone()]

    olist_scenarios: list[tuple[WorkloadSpec, FaultGrammar, str, int]] = [
        (
            WorkloadSpec("olist_thresh", "store_rev", "threshold_ge", 201805, 201804, 20180401, 20180531,
                         threshold_cents=int(pr_val * 0.96), target_group="PR", validation_tier="schema_balancing"),
            FaultGrammar(("reassign_store",), max_edit_cost=10), "4pct_drop", win_2m_o,
        ),
        (
            WorkloadSpec("olist_rank_cat", "store_rev", "pairwise_rank", 201805, 201804, 20180401, 20180531,
                         target_group="PR", compare_group="RJ", validation_tier="schema_balancing", preserve_category_balance=True),
            FaultGrammar(("reassign_store",), max_edit_cost=10), "rank_cat74", win_2m_o,
        ),
        (
            WorkloadSpec("olist_shift", "store_rev", "threshold_ge", 201805, 201804, 20180401, 20180531,
                         threshold_cents=int(pr_val * 0.98), target_group="PR", validation_tier="schema_balancing"),
            FaultGrammar(("date_shift",), max_date_shift_days=3, max_edit_cost=12), "shift_2pct", win_2m_o,
        ),
        (
            WorkloadSpec("olist_dup", "store_rev", "threshold_ge", 201805, 201804, 20180401, 20180531,
                         threshold_cents=int(pr_val * 0.985), target_group="PR", validation_tier="schema_balancing"),
            FaultGrammar(("dup_omit",), max_edit_cost=10), "dup_1.5pct", win_2m_o,
        ),
        (
            WorkloadSpec("olist_window", "window_rolling_rank", "pairwise_rank", 201805, 201804, 20180401, 20180531,
                         target_group="RJ", compare_group="MG", validation_tier="schema_balancing"),
            FaultGrammar(("reassign_store",), max_edit_cost=16), "rolling_rank", win_2m_o,
        ),
        (
            WorkloadSpec("olist_scd2", "scd_tier_rev", "threshold_ge", 201805, 201804, 20180401, 20180531,
                         threshold_cents=int(kpi_os["Flagship"] * 0.98), target_group="Flagship",
                         validation_tier="schema_balancing", preserve_store_balance=True),
            FaultGrammar(("scd_version_split",), max_edit_cost=12), "scd2_2pct", win_2m_o,
        ),
        (
            WorkloadSpec("olist_full_110k", "store_rev", "pairwise_rank", 201805, 201804, o_min_dk, o_max_dk,
                         target_group="PR", compare_group="RJ", validation_tier="schema_balancing"),
            FaultGrammar(("reassign_store",), max_edit_cost=10), "full_110k", win_full_o,
        ),
    ]

    for wl, gram, m_reg, w_rows in olist_scenarios:
        n_grp = len(eval_kpi_sql(con_o, wl))
        for seed in seeds:
            for method_name in ("v0_random", "v0_targeted", "v1_cpsat", "v2_structure"):
                rid = uuid.uuid4().hex[:10]
                if method_name.startswith("v0_"):
                    out = run_v0_baseline(con_o, wl, gram, variant=method_name, seed=seed, time_budget_sec=time_budget, max_candidates=120)
                elif method_name == "v1_cpsat":
                    out = run_v1_cpsat(con_o, wl, gram, seed=seed, time_budget_sec=time_budget)
                else:
                    out = run_v2_structure_aware(con_o, wl, gram, seed=seed, time_budget_sec=time_budget)
                records.append(_record_row(rid, seed, "olist", w_rows, n_grp, wl, m_reg, gram.allowed_ops[0], gram.max_edit_cost, time_budget, out))

                # RQ4 fault detection on Olist V2 witnesses
                if method_name == "v2_structure" and wl.workload_id in ("olist_thresh", "olist_shift", "olist_dup") and out.found:
                    suite = derive_supplemental_suite(con_o, wl, max_store_share_rel_shift=0.025)
                    det, trigs, sec = evaluate_supplemental_sql(con_o, wl, suite, edits=out.edits)
                    rq4_records.append({
                        "dataset": "olist", "workload_id": wl.workload_id, "seed": seed,
                        "case_type": "heldout_fault", "mechanism": gram.allowed_ops[0],
                        "detected": bool(det), "triggers": "|".join(trigs), "eval_sec": round(sec, 6),
                    })
        print(f"  Completed Olist scenario: {wl.workload_id} ({w_rows} rows)")

    # RQ4 benign +/-1.5% jitter on Olist
    import random
    wl_o_rq4 = olist_scenarios[0][0]
    suite_o = derive_supplemental_suite(con_o, wl_o_rq4, max_store_share_rel_shift=0.025)
    o_stores = [r[0] for r in con_o.execute("SELECT store_id FROM DimStore").fetchall()]
    for b_seed in range(1, 11):
        rng = random.Random(3000 + b_seed)
        jitter = {s: 1.0 + rng.uniform(-0.015, 0.015) for s in o_stores}
        det, trigs, sec = evaluate_supplemental_sql(con_o, wl_o_rq4, suite_o, benign_scale_jitter=jitter)
        rq4_records.append({
            "dataset": "olist", "workload_id": "olist_benign", "seed": b_seed,
            "case_type": "benign_jitter", "mechanism": "natural_variance_1.5pct",
            "detected": bool(det), "triggers": "|".join(trigs), "eval_sec": round(sec, 6),
        })
    con_o.close()

    # ------------------------------------------------------------------
    # 2. UCI Online Retail (530,100 real retail line items across 38 countries)
    # ------------------------------------------------------------------
    print("[Real-World 2/2] Loading UCI Online Retail star schema...")
    con_u = build_clean_warehouse(WarehouseSpec("uci_retail"))
    kpi_u = eval_kpi_sql(con_u, WorkloadSpec("tmp_u", "store_rev", "threshold_ge", 201108, 201107, 20110701, 20110831))
    de_val = kpi_u["Germany"]
    win_1m_u = int(con_u.execute("SELECT COUNT(*) FROM FactSales WHERE date_key BETWEEN 20110801 AND 20110831").fetchone()[0])
    win_2m_u = int(con_u.execute("SELECT COUNT(*) FROM FactSales WHERE date_key BETWEEN 20110701 AND 20110831").fetchone()[0])
    win_full_u = int(con_u.execute("SELECT COUNT(*) FROM FactSales").fetchone()[0])
    u_min_dk, u_max_dk = [int(x) for x in con_u.execute("SELECT MIN(date_key), MAX(date_key) FROM FactSales").fetchone()]

    uci_scenarios: list[tuple[WorkloadSpec, FaultGrammar, str, int]] = [
        (
            WorkloadSpec("uci_rank_1m", "store_rev", "pairwise_rank", 201108, None, 20110801, 20110831,
                         target_group="Germany", compare_group="EIRE", validation_tier="schema_balancing"),
            FaultGrammar(("reassign_store",), max_edit_cost=10), "rank_34k", win_1m_u,
        ),
        (
            WorkloadSpec("uci_dup_1m", "store_rev", "threshold_ge", 201108, None, 20110801, 20110831,
                         threshold_cents=int(de_val * 0.985), target_group="Germany", validation_tier="schema_balancing"),
            FaultGrammar(("dup_omit",), max_edit_cost=10), "dup_34k", win_1m_u,
        ),
        (
            WorkloadSpec("uci_shift_2m", "store_rev", "threshold_ge", 201108, 201107, 20110701, 20110831,
                         threshold_cents=int(de_val * 0.99), target_group="Germany", validation_tier="schema_balancing"),
            FaultGrammar(("date_shift",), max_date_shift_days=3, max_edit_cost=10), "shift_73k", win_2m_u,
        ),
        (
            WorkloadSpec("uci_full_530k", "store_rev", "pairwise_rank", 201111, 201110, u_min_dk, u_max_dk,
                         target_group="France", compare_group="EIRE", validation_tier="schema_balancing"),
            FaultGrammar(("reassign_store",), max_edit_cost=10), "full_530k", win_full_u,
        ),
    ]

    for wl, gram, m_reg, w_rows in uci_scenarios:
        n_grp = len(eval_kpi_sql(con_u, wl))
        for seed in seeds:
            for method_name in ("v0_random", "v0_targeted", "v1_cpsat", "v2_structure"):
                rid = uuid.uuid4().hex[:10]
                if method_name.startswith("v0_"):
                    out = run_v0_baseline(con_u, wl, gram, variant=method_name, seed=seed, time_budget_sec=time_budget, max_candidates=120)
                elif method_name == "v1_cpsat":
                    out = run_v1_cpsat(con_u, wl, gram, seed=seed, time_budget_sec=time_budget)
                else:
                    out = run_v2_structure_aware(con_u, wl, gram, seed=seed, time_budget_sec=time_budget)
                records.append(_record_row(rid, seed, "uci_retail", w_rows, n_grp, wl, m_reg, gram.allowed_ops[0], gram.max_edit_cost, time_budget, out))

                # RQ4 fault detection on UCI V2 witnesses
                if method_name == "v2_structure" and wl.workload_id in ("uci_rank_1m", "uci_dup_1m", "uci_shift_2m") and out.found:
                    # Country share shift of a ~£867 swap across ~£600k monthly UK+EU total is ~0.14% globally,
                    # whereas single-country relative share change is ~4.5% for Germany (£19.2k) vs ~4.7% for EIRE (£18.3k)
                    suite_u = derive_supplemental_suite(con_u, wl, max_store_share_rel_shift=0.025)
                    det, trigs, sec = evaluate_supplemental_sql(con_u, wl, suite_u, edits=out.edits)
                    rq4_records.append({
                        "dataset": "uci_retail", "workload_id": wl.workload_id, "seed": seed,
                        "case_type": "heldout_fault", "mechanism": gram.allowed_ops[0],
                        "detected": bool(det), "triggers": "|".join(trigs), "eval_sec": round(sec, 6),
                    })
        print(f"  Completed UCI scenario: {wl.workload_id} ({w_rows} rows)")

    # RQ4 benign +/-1.5% jitter on UCI
    wl_u_rq4 = uci_scenarios[0][0]
    suite_u = derive_supplemental_suite(con_u, wl_u_rq4, max_store_share_rel_shift=0.025)
    u_stores = [r[0] for r in con_u.execute("SELECT store_id FROM DimStore").fetchall()]
    for b_seed in range(1, 11):
        rng = random.Random(4000 + b_seed)
        jitter = {s: 1.0 + rng.uniform(-0.015, 0.015) for s in u_stores}
        det, trigs, sec = evaluate_supplemental_sql(con_u, wl_u_rq4, suite_u, benign_scale_jitter=jitter)
        rq4_records.append({
            "dataset": "uci_retail", "workload_id": "uci_benign", "seed": b_seed,
            "case_type": "benign_jitter", "mechanism": "natural_variance_1.5pct",
            "detected": bool(det), "triggers": "|".join(trigs), "eval_sec": round(sec, 6),
        })
    con_u.close()

    df_runs = pd.DataFrame(records)
    df_rq4 = pd.DataFrame(rq4_records)
    df_runs.to_csv(MANIFEST_DIR / "realworld_runs.csv", index=False)
    df_runs.to_parquet(MANIFEST_DIR / "realworld_runs.parquet", index=False)
    df_rq4.to_csv(MANIFEST_DIR / "realworld_rq4.csv", index=False)

    paired = _paired_stats(df_runs)
    rq4_faults = df_rq4[df_rq4["case_type"] == "heldout_fault"]
    rq4_benign = df_rq4[df_rq4["case_type"] == "benign_jitter"]

    summary = {
        "system_info": _sys_info(),
        "total_wall_sec": round(time.perf_counter() - t_start, 2),
        "total_runs": int(len(df_runs)),
        "paired_v1_vs_v2": paired,
        "by_dataset_paired": {
            ds: _paired_stats(df_runs[df_runs["benchmark"] == ds])
            for ds in ("olist", "uci_retail")
        },
        "rq4": {
            "n_faults": int(len(rq4_faults)),
            "fault_detection_rate": float(rq4_faults["detected"].mean()),
            "by_mechanism": {
                m: {"n": int(len(g)), "detection_rate": float(g["detected"].mean())}
                for m, g in rq4_faults.groupby("mechanism")
            },
            "n_benign": int(len(rq4_benign)),
            "false_positive_rate": float(rq4_benign["detected"].mean()),
            "median_eval_sec": float(df_rq4["eval_sec"].median()),
        },
    }
    (MANIFEST_DIR / "realworld_summary.json").write_text(json.dumps(summary, indent=2))

    print(f"\nReal-world suite complete in {summary['total_wall_sec']}s. Total runs: {len(df_runs)}")
    print("Paired V1 vs V2 (Overall Real-World):", json.dumps(paired, indent=2))
    print("By Dataset:", json.dumps(summary["by_dataset_paired"], indent=2))
    print("\n=== REAL-WORLD WORKLOAD TABLE ===")
    tbl = df_runs.groupby(["benchmark", "n_rows", "workload_id", "fault_op", "method"]).agg(
        succ=("sql_verified", "mean"),
        med_t=("total_time_sec", "median"),
        iqr_t=("total_time_sec", lambda s: s.quantile(0.75) - s.quantile(0.25)),
        med_c=("edit_cost", "median"),
        statuses=("status", lambda s: ",".join(sorted(set(s)))),
    ).reset_index()
    print(tbl.to_string(index=False))
    print("\n=== REAL-WORLD RQ4 ===")
    print(json.dumps(summary["rq4"], indent=2))


if __name__ == "__main__":
    main()
