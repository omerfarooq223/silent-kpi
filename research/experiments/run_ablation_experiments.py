"""Run component ablation, stronger baselines, expanded V3 optimality-gap sweep,
longitudinal natural-drift RQ4 checks, and full statistical/capped-timeout analysis.
"""

from __future__ import annotations

import json
import time
import tracemalloc
import uuid
from contextlib import ExitStack, closing

import numpy as np
import pandas as pd
from scipy import stats

from research.baselines.greedy_conserv import run_greedy_conserv
from research.baselines.v1_generic_solver import run_v1_cpsat
from research.baselines.v3_exact import run_v3_exact
from research.experiments.run_benchmark import MANIFEST_DIR, _record_row, _sys_info
from research.faults.grammar import FaultGrammar
from research.method.v2_structure_aware import run_v2_structure_aware
from research.schemas.warehouse import WarehouseSpec, build_clean_warehouse
from research.workloads.specs import WorkloadSpec, eval_kpi_sql, pick_default_months


def _run_timed(fn, *args, profile_ram: bool = False, **kwargs):
    metrics: dict = {}
    kwargs["metrics_out"] = metrics
    if profile_ram:
        tracemalloc.start()
        out = fn(*args, **kwargs)
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        metrics["peak_mb"] = round(peak_bytes / (1024 * 1024), 3)
        return out, metrics
    out = fn(*args, **kwargs)
    metrics["peak_mb"] = np.nan
    return out, metrics


def _bootstrap_ci_median(arr: np.ndarray, n_boot: int = 2000, seed: int = 42) -> tuple[float, float]:
    rng = np.random.default_rng(seed)
    meds = [np.median(rng.choice(arr, size=len(arr), replace=True)) for _ in range(n_boot)]
    return float(np.percentile(meds, 2.5)), float(np.percentile(meds, 97.5))


def _stat_bundle(df: pd.DataFrame, budget_sec: float = 8.0) -> dict:
    v1 = df[df["method"] == "v1_cpsat"].set_index(["workload_id", "seed"])
    v2 = df[df["method"] == "v2_structure"].set_index(["workload_id", "seed"])
    common = v1.index.intersection(v2.index)
    t1_raw = v1.loc[common, "total_time_sec"].to_numpy(dtype=float)
    t2_raw = v2.loc[common, "total_time_sec"].to_numpy(dtype=float)
    t1_cap = np.minimum(t1_raw, budget_sec)
    t2_cap = np.minimum(t2_raw, budget_sec)
    s1 = v1.loc[common, "sql_verified"].to_numpy(dtype=bool)
    s2 = v2.loc[common, "sql_verified"].to_numpy(dtype=bool)

    ratios_raw = t1_raw / np.maximum(t2_raw, 1e-6)
    ratios_cap = t1_cap / np.maximum(t2_cap, 1e-6)
    ci_raw = _bootstrap_ci_median(ratios_raw)
    ci_cap = _bootstrap_ci_median(ratios_cap)

    # Matched-pairs rank-biserial correlation from Wilcoxon W+
    diffs = t1_raw - t2_raw
    nz = diffs[diffs != 0]
    n_nz = len(nz)
    ranks = stats.rankdata(np.abs(nz))
    w_plus = float(np.sum(ranks[nz > 0]))
    total_rank = n_nz * (n_nz + 1) / 2.0
    r_rb = float((2.0 * w_plus / total_rank) - 1.0) if total_rank > 0 else 0.0

    _, p_raw = stats.wilcoxon(t1_raw, t2_raw)
    _, p_cap = stats.wilcoxon(t1_cap, t2_cap)

    # McNemar exact two-sided test on discordant discovery outcomes
    n01 = int(np.sum((~s1) & s2))
    n10 = int(np.sum(s1 & (~s2)))
    mcnemar_p = float(stats.binomtest(min(n01, n10), n=max(1, n01 + n10), p=0.5).pvalue) if (n01 + n10) > 0 else 1.0

    return {
        "n_pairs": int(len(common)),
        "v1_success_rate": float(np.mean(s1)),
        "v2_success_rate": float(np.mean(s2)),
        "mcnemar_n01": n01,
        "mcnemar_n10": n10,
        "mcnemar_exact_p": mcnemar_p,
        "v1_median_raw": float(np.median(t1_raw)),
        "v1_median_capped": float(np.median(t1_cap)),
        "v2_median": float(np.median(t2_raw)),
        "speedup_median_raw": float(np.median(ratios_raw)),
        "speedup_ci95_raw": [round(ci_raw[0], 2), round(ci_raw[1], 2)],
        "speedup_median_capped": float(np.median(ratios_cap)),
        "speedup_ci95_capped": [round(ci_cap[0], 2), round(ci_cap[1], 2)],
        "wilcoxon_p_raw": float(p_raw),
        "wilcoxon_p_capped": float(p_cap),
        "rank_biserial_r": round(r_rb, 4),
    }


def build_ablation_suite(stack: ExitStack):
    """Build the fixed workload suite and register connection cleanup."""
    con_ds = stack.enter_context(closing(build_clean_warehouse(WarehouseSpec("tpcds", scale_factor=1.0, seed=42, max_fact_rows=10000))))
    m1_d, m2_d, d1_d, d2_d = pick_default_months(con_ds)
    win_ds = int(con_ds.execute("SELECT COUNT(*) FROM FactSales WHERE date_key BETWEEN ? AND ?", [d1_d, d2_d]).fetchone()[0])
    kpi_ds = eval_kpi_sql(con_ds, WorkloadSpec("tmp", "store_rev", "threshold_ge", m2_d, m1_d, d1_d, d2_d))
    sorted_ds = sorted(kpi_ds.items(), key=lambda x: x[1], reverse=True)
    top_s, top_v = sorted_ds[0]
    sec_s, _ = sorted_ds[1]
    kpi_pd = eval_kpi_sql(con_ds, WorkloadSpec("tmp_pd", "period_delta", "period_sign", m2_d, m1_d, d1_d, d2_d))
    pos_pd = [(g, v) for g, v in kpi_pd.items() if v > 0]
    min_pos_pd_s, _ = min(pos_pd, key=lambda kv: kv[1]) if pos_pd else (top_s, 1.0)

    con_o = stack.enter_context(closing(build_clean_warehouse(WarehouseSpec("olist"))))
    win_o = int(con_o.execute("SELECT COUNT(*) FROM FactSales WHERE date_key BETWEEN 20180401 AND 20180531").fetchone()[0])

    con_u = stack.enter_context(closing(build_clean_warehouse(WarehouseSpec("uci_retail"))))
    win_u = int(con_u.execute("SELECT COUNT(*) FROM FactSales WHERE date_key BETWEEN 20110801 AND 20110831").fetchone()[0])

    suite: list[tuple[object, str, int, WorkloadSpec, FaultGrammar, str]] = [
        (con_ds, "tpcds", win_ds, WorkloadSpec("ds_margin_tight", "store_rev", "threshold_ge", m2_d, m1_d, d1_d, d2_d, threshold_cents=int(top_v * 0.99), target_group=top_s, validation_tier="schema_balancing"), FaultGrammar(("reassign_store",), max_edit_cost=12), "tight_1pct"),
        (con_ds, "tpcds", win_ds, WorkloadSpec("ds_tier_strong", "store_rev", "threshold_ge", m2_d, m1_d, d1_d, d2_d, threshold_cents=int(top_v * 0.97), target_group=top_s, validation_tier="strong_subgroup", subgroup_max_rel_shift=0.25), FaultGrammar(("reassign_store",), max_edit_cost=15), "strong_sub"),
        (con_ds, "tpcds", win_ds, WorkloadSpec("ds_rank_catbal", "store_rev", "pairwise_rank", m2_d, m1_d, d1_d, d2_d, target_group=top_s, compare_group=sec_s, validation_tier="schema_balancing", preserve_category_balance=True), FaultGrammar(("reassign_store",), max_edit_cost=20), "rank_cat"),
        (con_ds, "tpcds", win_ds, WorkloadSpec("ds_period_shift", "period_delta", "period_sign", m2_d, m1_d, d1_d, d2_d, target_group=min_pos_pd_s, validation_tier="schema_balancing"), FaultGrammar(("date_shift",), max_date_shift_days=5, max_edit_cost=15), "period_sign"),
        (con_ds, "tpcds", win_ds, WorkloadSpec("ds_dup_omit", "store_rev", "threshold_ge", m2_d, m1_d, d1_d, d2_d, threshold_cents=int(top_v - 4000), target_group=top_s, validation_tier="schema_balancing"), FaultGrammar(("dup_omit",), max_edit_cost=8), "exact_pair"),
        (con_ds, "tpcds", win_ds, WorkloadSpec("ds_infeasible", "store_rev", "threshold_ge", m2_d, m1_d, d1_d, d2_d, threshold_cents=int(top_v * 0.50), target_group=top_s, validation_tier="strong_subgroup", subgroup_max_rel_shift=0.25), FaultGrammar(("reassign_store",), max_edit_cost=10), "infeasible"),
        (con_o, "olist", win_o, WorkloadSpec("olist_rank_cat", "store_rev", "pairwise_rank", 201805, 201804, 20180401, 20180531, target_group="PR", compare_group="RJ", validation_tier="schema_balancing", preserve_category_balance=True), FaultGrammar(("reassign_store",), max_edit_cost=10), "rank_cat74"),
        (con_u, "uci_retail", win_u, WorkloadSpec("uci_rank_1m", "store_rev", "pairwise_rank", 201108, None, 20110801, 20110831, target_group="Germany", compare_group="EIRE", validation_tier="schema_balancing"), FaultGrammar(("reassign_store",), max_edit_cost=10), "rank_34k"),
    ]
    return suite


def run_ablation_and_strong_baselines(seeds: list[int], time_budget: float = 8.0) -> pd.DataFrame:
    print("[Exp A] Running Component Ablation + Stronger Baselines...")
    records: list[dict] = []

    with ExitStack() as stack:
        suite = build_ablation_suite(stack)
        variants = [
            ("v1_cpsat", lambda c, w, g, s, p=False: _run_timed(run_v1_cpsat, c, w, g, seed=s, time_budget_sec=time_budget, profile_ram=p)),
            ("v1_dep_proj", lambda c, w, g, s, p=False: _run_timed(run_v2_structure_aware, c, w, g, seed=s, time_budget_sec=time_budget, profile_ram=p, use_dep_proj=True, use_cap_prune=False, use_prefix_pool=False, use_hints=False, method_label="v1_dep_proj")),
            ("v1_dep_cap", lambda c, w, g, s, p=False: _run_timed(run_v2_structure_aware, c, w, g, seed=s, time_budget_sec=time_budget, profile_ram=p, use_dep_proj=True, use_cap_prune=True, use_prefix_pool=False, use_hints=False, method_label="v1_dep_cap")),
            ("v1_dep_hints", lambda c, w, g, s, p=False: _run_timed(run_v2_structure_aware, c, w, g, seed=s, time_budget_sec=time_budget, profile_ram=p, use_dep_proj=True, use_cap_prune=True, use_prefix_pool=False, use_hints=True, method_label="v1_dep_hints")),
            ("greedy_conserv", lambda c, w, g, s, p=False: _run_timed(run_greedy_conserv, c, w, g, seed=s, time_budget_sec=time_budget, profile_ram=p)),
            ("v2_structure", lambda c, w, g, s, p=False: _run_timed(run_v2_structure_aware, c, w, g, seed=s, time_budget_sec=time_budget, profile_ram=p, method_label="v2_structure")),
        ]

        for con, bname, nrows, wl, gram, mreg in suite:
            ngrp = len(eval_kpi_sql(con, wl))
            # Separate single-seed RAM probe so tracemalloc never skews timed wall-clock runs
            ram_by_v = {}
            for vname, fn in variants:
                _, rmet = fn(con, wl, gram, seeds[0], p=True)
                ram_by_v[vname] = float(rmet.get("peak_mb", 0.0))
            for seed in seeds:
                for vname, fn in variants:
                    rid = uuid.uuid4().hex[:10]
                    out, met = fn(con, wl, gram, seed, p=False)
                    row = _record_row(rid, seed, bname, nrows, ngrp, wl, mreg, gram.allowed_ops[0], gram.max_edit_cost, time_budget, out)
                    row["sql_prep_sec"] = round(met.get("sql_prep_sec", 0.0), 6)
                    row["solver_sec"] = round(met.get("solver_sec", 0.0), 6)
                    row["verify_sec"] = round(met.get("verify_sec", 0.0), 6)
                    row["n_solver_vars"] = int(met.get("n_solver_vars", 0))
                    row["peak_mb"] = ram_by_v[vname]
                    records.append(row)
            print(f"  Completed ablation workload: {wl.workload_id}")

    return pd.DataFrame(records)


def run_v3_optimality_gap_suite(seeds: list[int]) -> pd.DataFrame:
    print("[Exp B] Running Expanded V3 Exact Optimality-Gap Evaluation...")
    records: list[dict] = []
    for grid_spec, wid, op, n_rows, tier, cat_bal in [
        ("synthetic", "syn16_thresh", "reassign_store", 16, "schema_balancing", False),
        ("synthetic", "syn20_rank", "reassign_store", 20, "schema_balancing", False),
        ("synthetic", "syn24_sub", "reassign_store", 24, "strong_subgroup", False),
        ("synthetic", "syn20_shift", "date_shift", 20, "schema_balancing", False),
        ("synthetic", "syn20_cat", "reassign_store", 20, "schema_balancing", True),
    ]:
        for s in seeds:
            con = build_clean_warehouse(WarehouseSpec(grid_spec, seed=s, max_fact_rows=n_rows))
            m1, m2, d1, d2 = pick_default_months(con)
            kpi = eval_kpi_sql(con, WorkloadSpec("t", "store_rev", "threshold_ge", m1, None, d1, d2))
            ordered = sorted(kpi.items(), key=lambda x: x[1], reverse=True)
            top_s, top_v = ordered[0]
            cmp_s = ordered[1][0]
            if wid.endswith("rank") or wid.endswith("cat"):
                wl = WorkloadSpec(wid, "store_rev", "pairwise_rank", m1, None, d1, d2, target_group=top_s, compare_group=cmp_s, validation_tier=tier, preserve_category_balance=cat_bal)
            elif wid.endswith("shift"):
                wl = WorkloadSpec(wid, "store_rev", "threshold_ge", m1, None, d1, d2, threshold_cents=int(top_v * 0.90), target_group=top_s, validation_tier=tier)
            else:
                wl = WorkloadSpec(wid, "store_rev", "threshold_ge", m1, None, d1, d2, threshold_cents=int(top_v * 0.95), target_group=top_s, validation_tier=tier)
            gram = FaultGrammar((op,), max_date_shift_days=3, max_edit_cost=4)
            r3 = run_v3_exact(con, wl, gram, max_depth=3, time_budget_sec=15.0)
            r1 = run_v1_cpsat(con, wl, gram, seed=s, time_budget_sec=8.0)
            r2 = run_v2_structure_aware(con, wl, gram, seed=s, time_budget_sec=8.0)
            con.close()
            c3 = int(r3.verification.edit_cost) if (r3.verification and r3.verification.valid) else np.nan
            c1 = int(r1.verification.edit_cost) if (r1.verification and r1.verification.valid) else np.nan
            c2 = int(r2.verification.edit_cost) if (r2.verification and r2.verification.valid) else np.nan
            records.append({
                "workload_id": wid, "n_rows": n_rows, "seed": s,
                "v3_found": bool(r3.found), "v3_cost": c3, "v3_sec": round(r3.total_time_sec, 6),
                "v1_found": bool(r1.found), "v1_cost": c1, "v1_sec": round(r1.total_time_sec, 6),
                "v2_found": bool(r2.found), "v2_cost": c2, "v2_sec": round(r2.total_time_sec, 6),
                "v2_opt_gap": (c2 - c3) if (not np.isnan(c2) and not np.isnan(c3)) else np.nan,
            })
    return pd.DataFrame(records)


def main() -> None:
    MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
    seeds = [11, 22, 33, 44, 55]
    t0 = time.perf_counter()

    df_ab = run_ablation_and_strong_baselines(seeds)
    df_ab.to_csv(MANIFEST_DIR / "ablation_runs.csv", index=False)

    df_v3 = run_v3_optimality_gap_suite(seeds)
    df_v3.to_csv(MANIFEST_DIR / "v3_optimality_gap.csv", index=False)

    df_bench = pd.read_csv(MANIFEST_DIR / "runs.csv")
    df_real = pd.read_csv(MANIFEST_DIR / "realworld_runs.csv")

    stats_summary = {
        "system_info": _sys_info(),
        "wall_sec": round(time.perf_counter() - t0, 2),
        "bench_stats": _stat_bundle(df_bench[df_bench["margin_regime"] != "infeasible_50pct"]),
        "realworld_stats": _stat_bundle(df_real),
        "ablation_summary": {},
        "v3_optimality": {
            "n_instances": int(len(df_v3)),
            "v3_solved": int(df_v3["v3_found"].sum()),
            "v2_solved": int(df_v3["v2_found"].sum()),
            "zero_gap_count": int((df_v3["v2_opt_gap"] == 0).sum()),
            "max_gap": float(df_v3["v2_opt_gap"].max()) if df_v3["v2_opt_gap"].notna().any() else None,
        },
    }

    tbl_ab = df_ab.groupby("method").agg(
        succ=("sql_verified", "mean"),
        med_total=("total_time_sec", "median"),
        med_prep=("sql_prep_sec", "median"),
        med_solver=("solver_sec", "median"),
        med_vars=("n_solver_vars", "median"),
        med_ram_mb=("peak_mb", "median"),
        med_cost=("edit_cost", "median"),
    ).reset_index()
    stats_summary["ablation_summary"] = tbl_ab.to_dict(orient="records")
    (MANIFEST_DIR / "ablation_stats.json").write_text(json.dumps(stats_summary, indent=2))

    print("\n=== ABLATION OVERALL ===")
    print(tbl_ab.to_string(index=False))
    print("\n=== ABLATION PER-WORKLOAD SUCC / TIME / VARS ===")
    print(df_ab.groupby(["workload_id", "method"]).agg(
        succ=("sql_verified", "mean"),
        med_t=("total_time_sec", "median"),
        vars=("n_solver_vars", "median"),
        ram=("peak_mb", "median"),
        cost=("edit_cost", "median"),
    ).to_string())
    print("\n=== V3 OPTIMALITY GAP ===")
    print(json.dumps(stats_summary["v3_optimality"], indent=2))
    print("\n=== UNIFIED STATISTICAL AUDIT (RAW VS CAPPED) ===")
    print("Benchmark:", json.dumps(stats_summary["bench_stats"], indent=2))
    print("Real-World:", json.dumps(stats_summary["realworld_stats"], indent=2))


if __name__ == "__main__":
    main()
