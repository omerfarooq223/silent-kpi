"""Execute R1-R5 experiments on 2025-2026 real-world commercial datasets:
  - NYC TLC Yellow Taxi Financial Ledger (Oct 2025 - Jan 2026, 200k + 1,000,000 rows)
  - UK HM Land Registry Price Paid Data (Jan - Dec 2025, full 1,004,363 rows)

Outputs compact manifests in research/experiments/manifests/:
  - recent_realworld_runs.csv / recent_realworld_runs.parquet
  - recent_opt_gap.csv
  - recent_mixed_flux.json
  - recent_longitudinal_guards.csv
  - recent_realworld_summary.json
"""

from __future__ import annotations

import json
import random
import time
import uuid

import numpy as np
import pandas as pd
from scipy import stats

from research.baselines.greedy_conserv import run_greedy_conserv
from research.baselines.v0_mutations import run_v0_baseline
from research.baselines.v1_generic_solver import run_v1_cpsat
from research.experiments.run_benchmark import MANIFEST_DIR, _record_row, _sys_info
from research.experiments.run_mixed_and_flux import (
    _eval_boundary_flux_guard,
    run_joint_v1,
    run_joint_v2,
)
from research.faults.grammar import FaultGrammar
from research.method.assertion_synthesis import derive_supplemental_suite, evaluate_supplemental_sql
from research.method.v2_structure_aware import run_v2_structure_aware
from research.schemas.warehouse import WarehouseSpec, build_clean_warehouse
from research.workloads.specs import WorkloadSpec, eval_kpi_sql


def _bootstrap_ci(vals: np.ndarray, stat_fn=np.median, n_boot: int = 2000, seed: int = 42) -> list[float]:
    rng = np.random.default_rng(seed)
    n = len(vals)
    if n == 0:
        return [0.0, 0.0]
    boots = [stat_fn(vals[rng.integers(0, n, size=n)]) for _ in range(n_boot)]
    return [round(float(np.percentile(boots, 2.5)), 4), round(float(np.percentile(boots, 97.5)), 4)]


def _mcnemar_exact(s1: np.ndarray, s2: np.ndarray) -> float:
    b01 = int(np.sum((s1 == 0) & (s2 == 1)))
    b10 = int(np.sum((s1 == 1) & (s2 == 0)))
    n_disc = b01 + b10
    if n_disc == 0:
        return 1.0
    res = stats.binomtest(min(b01, b10), n_disc, 0.5, alternative="two-sided")
    return float(res.pvalue)


def _paired_recent_stats(df: pd.DataFrame, budget: float = 8.0) -> dict:
    v1 = df[df["method"] == "v1_cpsat"].set_index(["workload_id", "seed"])
    v2 = df[df["method"] == "v2_structure"].set_index(["workload_id", "seed"])
    common = v1.index.intersection(v2.index)
    t1 = v1.loc[common, "total_time_sec"].to_numpy()
    t2 = v2.loc[common, "total_time_sec"].to_numpy()
    t1_cap = np.minimum(t1, budget)
    t2_cap = np.minimum(t2, budget)
    s1 = v1.loc[common, "sql_verified"].to_numpy().astype(int)
    s2 = v2.loc[common, "sql_verified"].to_numpy().astype(int)

    ratios_raw = t1 / np.maximum(t2, 1e-6)
    ratios_cap = t1_cap / np.maximum(t2_cap, 1e-6)
    _, p_wilcoxon = stats.wilcoxon(t1, t2, alternative="two-sided")
    n_pairs = len(common)
    # Matched-pairs rank-biserial correlation
    diff = t1 - t2
    pos = np.sum(diff > 0)
    neg = np.sum(diff < 0)
    ranks = stats.rankdata(np.abs(diff))
    r_plus = float(np.sum(ranks[diff > 0]))
    r_minus = float(np.sum(ranks[diff < 0]))
    r_rb = (r_plus - r_minus) / max(r_plus + r_minus, 1.0)

    return {
        "n_pairs": int(n_pairs),
        "v1_success_rate": round(float(np.mean(s1)), 4),
        "v1_success_count": int(np.sum(s1)),
        "v2_success_rate": round(float(np.mean(s2)), 4),
        "v2_success_count": int(np.sum(s2)),
        "mcnemar_exact_p": _mcnemar_exact(s1, s2),
        "v1_median_time_sec": round(float(np.median(t1)), 4),
        "v1_iqr_time_sec": round(float(np.percentile(t1, 75) - np.percentile(t1, 25)), 4),
        "v2_median_time_sec": round(float(np.median(t2)), 4),
        "v2_iqr_time_sec": round(float(np.percentile(t2, 75) - np.percentile(t2, 25)), 4),
        "raw_median_speedup": round(float(np.median(ratios_raw)), 2),
        "raw_speedup_ci95": _bootstrap_ci(ratios_raw, np.median),
        "capped_median_speedup": round(float(np.median(ratios_cap)), 2),
        "capped_speedup_ci95": _bootstrap_ci(ratios_cap, np.median),
        "wilcoxon_p": float(p_wilcoxon),
        "rank_biserial_r": round(float(r_rb), 4),
        "v1_wins": int(neg),
        "v2_wins": int(pos),
    }


def _longitudinal_recent_drift(con_nyc_1m, con_uk_1m) -> pd.DataFrame:
    print("[R5b] Evaluating static +/-2.5% vs adaptive MAD longitudinal guards (2025-2026)...")
    rows = []
    configs = [
        (
            "nyc_tlc",
            con_nyc_1m,
            [202510, 202511, 202512, 202601],
            ["132_JFK_Airport", "138_LaGuardia_Airport", "161_Midtown_Center", "237_Upper_East_Side_South", "230_Times_Sq_Theatre_District"],
        ),
        (
            "uk_land_registry",
            con_uk_1m,
            [202501, 202502, 202503, 202504, 202505, 202506, 202507, 202508, 202509, 202510, 202511, 202512],
            ["GREATER LONDON", "GREATER MANCHESTER", "SURREY", "ESSEX", "KENT"],
        ),
    ]
    for bname, con, months, entities in configs:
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

        for sid in entities:
            hist = [share_map.get((m, sid), 0.0) for m in months]
            for i in range(2, len(months)):
                prev_sh = hist[i - 1]
                cur_sh = hist[i]
                rel_prev = abs(cur_sh - prev_sh) / max(prev_sh, 1e-9)
                static_alarm = rel_prev > 0.025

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


def main() -> None:
    MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
    seeds = [11, 22, 33, 44, 55]
    seeds10 = [11, 22, 33, 44, 55, 66, 77, 88, 99, 101]
    time_budget = 8.0
    t_start = time.perf_counter()

    # ------------------------------------------------------------------
    # Load Recent Warehouses (NYC TLC 200k & 1M, UK Land Registry full 1M)
    # ------------------------------------------------------------------
    print("[Init] Building NYC TLC (200k, Oct 2025--Jan 2026) and UK Land Registry (1,004,363 rows, 2025)...")
    con_n200 = build_clean_warehouse(WarehouseSpec("nyc_tlc", seed=42, max_fact_rows=200_000))
    con_uk = build_clean_warehouse(WarehouseSpec("uk_land_registry"))

    kn12 = eval_kpi_sql(con_n200, WorkloadSpec("n12", "store_rev", "threshold_ge", 202512, 202511, 20251101, 20251231))
    kn01 = eval_kpi_sql(con_n200, WorkloadSpec("n01", "store_rev", "threshold_ge", 202601, 202512, 20251201, 20260131))
    kns = eval_kpi_sql(con_n200, WorkloadSpec("ns", "scd_tier_rev", "threshold_ge", 202512, 202511, 20251101, 20251231))

    ku12 = eval_kpi_sql(con_uk, WorkloadSpec("u12", "store_rev", "threshold_ge", 202512, 202511, 20251101, 20251231))
    kus = eval_kpi_sql(con_uk, WorkloadSpec("us", "scd_tier_rev", "threshold_ge", 202512, 202511, 20251101, 20251231))

    win_n2m = int(con_n200.execute("SELECT COUNT(*) FROM FactSales WHERE date_key BETWEEN 20251101 AND 20251231").fetchone()[0])
    win_ny = int(con_n200.execute("SELECT COUNT(*) FROM FactSales WHERE date_key BETWEEN 20251201 AND 20260131").fetchone()[0])
    win_uk2m = int(con_uk.execute("SELECT COUNT(*) FROM FactSales WHERE date_key BETWEEN 20251101 AND 20251231").fetchone()[0])
    win_uk_full = int(con_uk.execute("SELECT COUNT(*) FROM FactSales").fetchone()[0])

    scenarios_base: list[tuple[str, object, WorkloadSpec, FaultGrammar, str, int]] = [
        ("nyc_tlc", con_n200, WorkloadSpec("nyc_thresh", "store_rev", "threshold_ge", 202512, 202511, 20251101, 20251231, threshold_cents=int(kn12["161_Midtown_Center"] * 0.985), target_group="161_Midtown_Center", validation_tier="schema_balancing"), FaultGrammar(("reassign_store",), max_edit_cost=10), "thresh_1.5pct", win_n2m),
        ("nyc_tlc", con_n200, WorkloadSpec("nyc_rank_cat", "store_rev", "pairwise_rank", 202512, 202511, 20251101, 20251231, target_group="234_Union_Sq", compare_group="068_East_Chelsea", validation_tier="schema_balancing", preserve_category_balance=True), FaultGrammar(("reassign_store",), max_edit_cost=10), "rank_cat", win_n2m),
        ("nyc_tlc", con_n200, WorkloadSpec("nyc_shift_26", "store_rev", "threshold_ge", 202601, 202512, 20251201, 20260131, threshold_cents=int(kn01["161_Midtown_Center"] * 0.994), target_group="161_Midtown_Center", validation_tier="schema_balancing"), FaultGrammar(("date_shift",), max_date_shift_days=3, max_edit_cost=12), "ny_boundary_shift", win_ny),
        ("nyc_tlc", con_n200, WorkloadSpec("nyc_dup", "store_rev", "threshold_ge", 202512, 202511, 20251101, 20251231, threshold_cents=int(kn12["161_Midtown_Center"] * 0.992), target_group="161_Midtown_Center", validation_tier="schema_balancing"), FaultGrammar(("dup_omit",), max_edit_cost=10), "dup_0.8pct", win_n2m),
        ("nyc_tlc", con_n200, WorkloadSpec("nyc_window", "window_rolling_rank", "pairwise_rank", 202512, 202511, 20251101, 20251231, target_group="068_East_Chelsea", compare_group="163_Midtown_North", validation_tier="schema_balancing"), FaultGrammar(("reassign_store",), max_edit_cost=12), "rolling_rank", win_n2m),
        ("nyc_tlc", con_n200, WorkloadSpec("nyc_scd2", "scd_tier_rev", "threshold_ge", 202512, 202511, 20251101, 20251231, threshold_cents=int(kns["Flagship"] * 0.997), target_group="Flagship", validation_tier="schema_balancing", preserve_store_balance=True), FaultGrammar(("scd_version_split",), max_edit_cost=10), "scd2_0.3pct", win_n2m),
        ("uk_land_registry", con_uk, WorkloadSpec("uk_thresh", "store_rev", "threshold_ge", 202512, 202511, 20251101, 20251231, threshold_cents=int(ku12["SURREY"] * 0.98), target_group="SURREY", validation_tier="schema_balancing"), FaultGrammar(("reassign_store",), max_edit_cost=10), "thresh_2pct", win_uk2m),
        ("uk_land_registry", con_uk, WorkloadSpec("uk_rank_cat", "store_rev", "pairwise_rank", 202512, 202511, 20251101, 20251231, target_group="SURREY", compare_group="ESSEX", validation_tier="schema_balancing", preserve_category_balance=True), FaultGrammar(("reassign_store",), max_edit_cost=10), "rank_cat5", win_uk2m),
        ("uk_land_registry", con_uk, WorkloadSpec("uk_shift", "store_rev", "threshold_ge", 202512, 202511, 20251101, 20251231, threshold_cents=int(ku12["SURREY"] * 0.99), target_group="SURREY", validation_tier="schema_balancing"), FaultGrammar(("date_shift",), max_date_shift_days=3, max_edit_cost=12), "shift_1pct", win_uk2m),
        ("uk_land_registry", con_uk, WorkloadSpec("uk_dup", "store_rev", "threshold_ge", 202512, 202511, 20251101, 20251231, threshold_cents=int(ku12["SURREY"] * 0.995), target_group="SURREY", validation_tier="schema_balancing"), FaultGrammar(("dup_omit",), max_edit_cost=10), "dup_0.5pct", win_uk2m),
        ("uk_land_registry", con_uk, WorkloadSpec("uk_scd2", "scd_tier_rev", "threshold_ge", 202512, 202511, 20251101, 20251231, threshold_cents=int(kus["Flagship"] * 0.99), target_group="Flagship", validation_tier="schema_balancing", preserve_store_balance=True), FaultGrammar(("scd_version_split",), max_edit_cost=10), "scd2_1pct", win_uk2m),
        ("uk_land_registry", con_uk, WorkloadSpec("uk_full_1m", "store_rev", "pairwise_rank", 202512, 202511, 20250101, 20251231, target_group="SURREY", compare_group="ESSEX", validation_tier="schema_balancing"), FaultGrammar(("reassign_store",), max_edit_cost=10), "full_1004k", win_uk_full),
    ]

    records: list[dict] = []
    rq4_records: list[dict] = []

    print("[R1] Running 5-seed benchmark across NYC TLC (200k) and UK Land Registry (1,004k)...")
    for bname, con_obj, wl, gram, m_reg, w_rows in scenarios_base:
        n_grp = len(eval_kpi_sql(con_obj, wl))
        for seed in seeds:
            for method_name in ("v0_random", "v0_targeted", "greedy_conserv", "v1_cpsat", "v2_structure"):
                rid = uuid.uuid4().hex[:10]
                if method_name.startswith("v0_"):
                    out = run_v0_baseline(con_obj, wl, gram, variant=method_name, seed=seed, time_budget_sec=time_budget, max_candidates=120)
                elif method_name == "greedy_conserv":
                    out = run_greedy_conserv(con_obj, wl, gram, seed=seed, time_budget_sec=time_budget)
                elif method_name == "v1_cpsat":
                    out = run_v1_cpsat(con_obj, wl, gram, seed=seed, time_budget_sec=time_budget)
                else:
                    out = run_v2_structure_aware(con_obj, wl, gram, seed=seed, time_budget_sec=time_budget)
                records.append(_record_row(rid, seed, bname, w_rows, n_grp, wl, m_reg, gram.allowed_ops[0], gram.max_edit_cost, time_budget, out))

                # R5a: Held-out RQ4 zero-retuning guard check on V2 witnesses
                if method_name == "v2_structure" and wl.workload_id in ("nyc_thresh", "nyc_shift_26", "nyc_dup", "uk_thresh", "uk_shift", "uk_dup") and out.found:
                    s3 = derive_supplemental_suite(con_obj, wl, max_store_share_rel_shift=0.025)
                    det3, trigs3, t3 = evaluate_supplemental_sql(con_obj, wl, s3, edits=out.edits)
                    det4, t4 = _eval_boundary_flux_guard(con_obj, wl, edits=out.edits)
                    rq4_records.append({
                        "dataset": bname, "workload_id": wl.workload_id, "seed": seed,
                        "case_type": "heldout_fault", "mechanism": gram.allowed_ops[0],
                        "det_3rule": bool(det3), "det_4rule": bool(det3 or det4),
                        "triggers_3rule": "|".join(trigs3), "eval_4rule_sec": round(t3 + t4, 6),
                    })
        print(f"  Completed R1 workload: {wl.workload_id} ({w_rows:,} window rows)")

    # ------------------------------------------------------------------
    # R2: Million-Row NYC TLC (1,000,000 rows, Oct 2025--Jan 2026)
    # ------------------------------------------------------------------
    print("[R2] Building 1,000,000-row NYC TLC warehouse...")
    con_n1m = build_clean_warehouse(WarehouseSpec("nyc_tlc", seed=42, max_fact_rows=1_000_000))
    k1m_01 = eval_kpi_sql(con_n1m, WorkloadSpec("n1m01", "store_rev", "threshold_ge", 202601, 202512, 20251201, 20260131))
    win_n1m_full = int(con_n1m.execute("SELECT COUNT(*) FROM FactSales").fetchone()[0])

    scenarios_1m: list[tuple[str, object, WorkloadSpec, FaultGrammar, str, int]] = [
        ("nyc_tlc", con_n1m, WorkloadSpec("nyc_full_1m", "store_rev", "pairwise_rank", 202512, 202511, 20251001, 20260131, target_group="230_Times_Sq_Theatre_District", compare_group="236_Upper_East_Side_North", validation_tier="schema_balancing"), FaultGrammar(("reassign_store",), max_edit_cost=10), "full_1000k_rank", win_n1m_full),
        ("nyc_tlc", con_n1m, WorkloadSpec("nyc_shift_1m", "store_rev", "threshold_ge", 202601, 202512, 20251001, 20260131, threshold_cents=int(k1m_01["161_Midtown_Center"] * 0.997), target_group="161_Midtown_Center", validation_tier="schema_balancing"), FaultGrammar(("date_shift",), max_date_shift_days=3, max_edit_cost=12), "full_1000k_shift", win_n1m_full),
    ]
    for bname, con_obj, wl, gram, m_reg, w_rows in scenarios_1m:
        n_grp = len(eval_kpi_sql(con_obj, wl))
        for seed in seeds:
            for method_name in ("v0_random", "v0_targeted", "greedy_conserv", "v1_cpsat", "v2_structure"):
                rid = uuid.uuid4().hex[:10]
                if method_name.startswith("v0_"):
                    out = run_v0_baseline(con_obj, wl, gram, variant=method_name, seed=seed, time_budget_sec=time_budget, max_candidates=120)
                elif method_name == "greedy_conserv":
                    out = run_greedy_conserv(con_obj, wl, gram, seed=seed, time_budget_sec=time_budget)
                elif method_name == "v1_cpsat":
                    out = run_v1_cpsat(con_obj, wl, gram, seed=seed, time_budget_sec=time_budget)
                else:
                    out = run_v2_structure_aware(con_obj, wl, gram, seed=seed, time_budget_sec=time_budget)
                records.append(_record_row(rid, seed, bname, w_rows, n_grp, wl, m_reg, gram.allowed_ops[0], gram.max_edit_cost, time_budget, out))
        print(f"  Completed R2 1M workload: {wl.workload_id} ({w_rows:,} window rows)")

    # R5a benign +/-1.5% jitter (10 NYC + 10 UK)
    for bname, con_obj, wl_ref, seed_off in [
        ("nyc_tlc", con_n200, scenarios_base[0][2], 6000),
        ("uk_land_registry", con_uk, scenarios_base[6][2], 7000),
    ]:
        s3 = derive_supplemental_suite(con_obj, wl_ref, max_store_share_rel_shift=0.025)
        stores = [r[0] for r in con_obj.execute("SELECT store_id FROM DimStore").fetchall()]
        for b in range(1, 11):
            rng = random.Random(seed_off + b)
            jit = {st: 1.0 + rng.uniform(-0.015, 0.015) for st in stores}
            det3, trigs3, t3 = evaluate_supplemental_sql(con_obj, wl_ref, s3, benign_scale_jitter=jit)
            det4, t4 = _eval_boundary_flux_guard(con_obj, wl_ref, jitter=jit)
            rq4_records.append({
                "dataset": bname, "workload_id": f"{bname}_benign", "seed": b,
                "case_type": "benign_jitter", "mechanism": "natural_variance_1.5pct",
                "det_3rule": bool(det3), "det_4rule": bool(det3 or det4),
                "triggers_3rule": "|".join(trigs3), "eval_4rule_sec": round(t3 + t4, 6),
            })

    # ------------------------------------------------------------------
    # R3: 10-Seed Projected Optimality Gap on 2025-2026 Workloads (30 pairs)
    # ------------------------------------------------------------------
    print("[R3] Running 10-seed projected optimality gap on 2025-2026 workloads...")
    r3_suite = [
        (con_n200, "nyc_tlc", win_ny, scenarios_base[2][2], scenarios_base[2][3]),   # nyc_shift_26
        (con_uk, "uk_land_registry", win_uk2m, scenarios_base[8][2], scenarios_base[8][3]),  # uk_shift
        (con_uk, "uk_land_registry", win_uk2m, scenarios_base[10][2], scenarios_base[10][3]),  # uk_scd2
    ]
    opt_rows = []
    for con_obj, bname, nrows, wl, gram in r3_suite:
        for s in seeds10:
            r_ep = run_v2_structure_aware(con_obj, wl, gram, seed=s, time_budget_sec=8.0, use_dep_proj=True, use_cap_prune=True, use_prefix_pool=False, method_label="v1_dep_proj")
            r_v2 = run_v2_structure_aware(con_obj, wl, gram, seed=s, time_budget_sec=8.0)
            c_ep = int(r_ep.verification.edit_cost) if (r_ep.verification and r_ep.verification.valid) else np.nan
            c_v2 = int(r_v2.verification.edit_cost) if (r_v2.verification and r_v2.verification.valid) else np.nan
            opt_rows.append({
                "workload_id": wl.workload_id, "benchmark": bname, "n_rows": nrows, "seed": s,
                "proj_opt_succ": bool(r_ep.found), "proj_opt_sec": round(r_ep.total_time_sec, 6), "proj_opt_cost": c_ep,
                "v2_succ": bool(r_v2.found), "v2_sec": round(r_v2.total_time_sec, 6), "v2_cost": c_v2,
                "gap": (c_v2 - c_ep) if (not np.isnan(c_v2) and not np.isnan(c_ep)) else np.nan,
            })

    # ------------------------------------------------------------------
    # R4: Joint Multi-Operator Search {reassign_store, date_shift} (2025-2026)
    # ------------------------------------------------------------------
    print("[R4] Running 5-seed joint multi-operator composition on NYC & UK...")
    mixed_configs = [
        ("nyc_mixed", con_n200, WorkloadSpec("nyc_mixed", "store_rev", "threshold_ge", 202601, 202512, 20251201, 20260131, threshold_cents=int(kn01["161_Midtown_Center"] * 0.992), target_group="161_Midtown_Center", validation_tier="strong_subgroup", subgroup_max_rel_shift=0.015), 10),
        ("uk_mixed", con_uk, WorkloadSpec("uk_mixed", "store_rev", "threshold_ge", 202512, 202511, 20251101, 20251231, threshold_cents=int(ku12["SURREY"] * 0.985), target_group="SURREY", validation_tier="strong_subgroup", subgroup_max_rel_shift=0.02), 10),
    ]
    mixed_rows = []
    for name, con_obj, wl, b_cost in mixed_configs:
        g_re = FaultGrammar(("reassign_store",), max_edit_cost=b_cost, same_region_only=True)
        g_sh = FaultGrammar(("date_shift",), max_date_shift_days=3, max_edit_cost=b_cost)
        g_jt = FaultGrammar(("reassign_store", "date_shift"), max_date_shift_days=3, max_edit_cost=b_cost, same_region_only=True)
        for s in seeds:
            r_sr = run_v2_structure_aware(con_obj, wl, g_re, seed=s, time_budget_sec=8.0)
            r_ds = run_v2_structure_aware(con_obj, wl, g_sh, seed=s, time_budget_sec=8.0)
            r_v1j = run_joint_v1(con_obj, wl, g_jt, seed=s, time_budget_sec=8.0)
            r_v2j = run_joint_v2(con_obj, wl, g_jt, seed=s, time_budget_sec=8.0)
            mixed_rows.append({
                "workload": name, "seed": s,
                "v2_reass_succ": bool(r_sr.found), "v2_reass_c": r_sr.verification.edit_cost if r_sr.found else None,
                "v2_shift_succ": bool(r_ds.found), "v2_shift_c": r_ds.verification.edit_cost if r_ds.found else None,
                "v1_joint_succ": bool(r_v1j.found), "v1_joint_sec": round(r_v1j.total_time_sec, 4), "v1_joint_c": r_v1j.verification.edit_cost if r_v1j.found else None,
                "v2_joint_succ": bool(r_v2j.found), "v2_joint_sec": round(r_v2j.total_time_sec, 4), "v2_joint_c": r_v2j.verification.edit_cost if r_v2j.found else None,
                "ops_used": "+".join(sorted({e.op_type for e in r_v2j.edits})) if r_v2j.found else "none",
            })

    # ------------------------------------------------------------------
    # R5b: Longitudinal Multi-Month Drift on Full 2025-2026 Warehouses
    # ------------------------------------------------------------------
    df_long = _longitudinal_recent_drift(con_n1m, con_uk)

    # ------------------------------------------------------------------
    # Extract Verbatim 1M-Row Witness Case Studies (NYC 1M & UK 1.004M)
    # ------------------------------------------------------------------
    walkthroughs = {}
    for label, con_obj, wl_obj in [
        ("nyc_full_1m", con_n1m, scenarios_1m[0][2]),
        ("uk_full_1m", con_uk, scenarios_base[11][2]),
    ]:
        clean_k = eval_kpi_sql(con_obj, wl_obj)
        out_w = run_v2_structure_aware(con_obj, wl_obj, FaultGrammar(("reassign_store",), max_edit_cost=10), seed=11, time_budget_sec=8.0)
        slookup = dict(con_obj.execute("SELECT store_key, store_id FROM DimStore").fetchall())
        edits_info = []
        for e in out_w.edits:
            r = con_obj.execute("""
                SELECT f.row_id, s.store_id, f.date_key, p.category, f.sales_cents
                FROM FactSales f JOIN DimStore s ON f.store_key=s.store_key JOIN DimProduct p ON f.product_key=p.product_key
                WHERE f.row_id = ?
            """, [e.row_id]).fetchone()
            edits_info.append({
                "row_id": int(r[0]), "orig_store": str(r[1]), "new_store": str(slookup[e.new_store_key]),
                "date_key": int(r[2]), "category": str(r[3]), "sales_cents": int(r[4]),
            })
        recv = sum(x["sales_cents"] for x in edits_info if x["new_store"] == wl_obj.compare_group)
        walkthroughs[label] = {
            "target_group": wl_obj.target_group,
            "compare_group": wl_obj.compare_group,
            "clean_target": clean_k[wl_obj.target_group],
            "clean_compare": clean_k[wl_obj.compare_group],
            "dirty_target": out_w.verification.kpi_perturbed_target if out_w.found else None,
            "dirty_compare": clean_k[wl_obj.compare_group] + recv if out_w.found else None,
            "max_h_diff": out_w.verification.max_h_diff if out_w.found else None,
            "solve_sec": round(out_w.total_time_sec, 4),
            "edit_cost": out_w.verification.edit_cost if out_w.found else None,
            "edits": edits_info,
        }

    con_n200.close(); con_n1m.close(); con_uk.close()

    # Persist all compact manifests
    df_runs = pd.DataFrame(records)
    df_runs.to_csv(MANIFEST_DIR / "recent_realworld_runs.csv", index=False)
    df_runs.to_parquet(MANIFEST_DIR / "recent_realworld_runs.parquet", index=False)

    df_opt = pd.DataFrame(opt_rows)
    df_opt.to_csv(MANIFEST_DIR / "recent_opt_gap.csv", index=False)

    df_rq4 = pd.DataFrame(rq4_records)
    df_long.to_csv(MANIFEST_DIR / "recent_longitudinal_guards.csv", index=False)

    df_mix = pd.DataFrame(mixed_rows)
    mixed_flux_out = {
        "mixed": df_mix.groupby("workload").agg(
            reass_succ=("v2_reass_succ", "mean"), reass_med_c=("v2_reass_c", "median"),
            shift_succ=("v2_shift_succ", "mean"), shift_med_c=("v2_shift_c", "median"),
            v1j_succ=("v1_joint_succ", "mean"), v1j_med_sec=("v1_joint_sec", "median"),
            v2j_succ=("v2_joint_succ", "mean"), v2j_med_sec=("v2_joint_sec", "median"),
            v2j_med_c=("v2_joint_c", "median"),
        ).reset_index().to_dict(orient="records"),
        "mixed_ops_used": df_mix.groupby(["workload", "ops_used"]).size().to_dict(),
        "rq4_zero_retune": {
            "n_faults": int((df_rq4["case_type"] == "heldout_fault").sum()),
            "det_3rule_count": int(df_rq4[df_rq4["case_type"] == "heldout_fault"]["det_3rule"].sum()),
            "det_4rule_count": int(df_rq4[df_rq4["case_type"] == "heldout_fault"]["det_4rule"].sum()),
            "by_mechanism": {
                m: {
                    "n": int(len(g)),
                    "det_3rule": int(g["det_3rule"].sum()),
                    "det_4rule": int(g["det_4rule"].sum()),
                }
                for m, g in df_rq4[df_rq4["case_type"] == "heldout_fault"].groupby("mechanism")
            },
            "n_benign": int((df_rq4["case_type"] == "benign_jitter").sum()),
            "fp_3rule_count": int(df_rq4[df_rq4["case_type"] == "benign_jitter"]["det_3rule"].sum()),
            "fp_4rule_count": int(df_rq4[df_rq4["case_type"] == "benign_jitter"]["det_4rule"].sum()),
            "median_4rule_sec": round(float(df_rq4["eval_4rule_sec"].median()), 6),
        },
    }
    # Convert tuple dict keys to strings for JSON serialization
    mixed_flux_out["mixed_ops_used"] = {f"{k[0]}|{k[1]}": int(v) for k, v in mixed_flux_out["mixed_ops_used"].items()}
    (MANIFEST_DIR / "recent_mixed_flux.json").write_text(json.dumps(mixed_flux_out, indent=2))

    paired_overall = _paired_recent_stats(df_runs, budget=time_budget)
    summary = {
        "system_info": _sys_info(),
        "total_wall_sec": round(time.perf_counter() - t_start, 2),
        "total_main_runs": int(len(df_runs)),
        "paired_v1_vs_v2": paired_overall,
        "by_dataset_paired": {
            ds: _paired_recent_stats(df_runs[df_runs["benchmark"] == ds], budget=time_budget)
            for ds in ("nyc_tlc", "uk_land_registry")
        },
        "r3_opt_gap": df_opt.groupby("workload_id").agg(
            n_rows=("n_rows", "first"),
            n_pairs=("seed", "count"),
            proj_succ=("proj_opt_succ", "sum"),
            v2_succ=("v2_succ", "sum"),
            zero_gap_count=("gap", lambda s: int((s == 0).sum())),
            max_gap=("gap", "max"),
            proj_med_sec=("proj_opt_sec", "median"),
            v2_med_sec=("v2_sec", "median"),
            med_cost=("v2_cost", "median"),
        ).reset_index().to_dict(orient="records"),
        "r5_longitudinal": df_long.groupby("benchmark").agg(
            n_transitions=("month", "count"),
            static_fp_rate=("static_fp", "mean"),
            static_fp_count=("static_fp", "sum"),
            adaptive_fp_rate=("adaptive_fp", "mean"),
            adaptive_fp_count=("adaptive_fp", "sum"),
            median_rel_shift=("rel_shift_prev", "median"),
            max_rel_shift=("rel_shift_prev", "max"),
            median_adaptive_band=("adaptive_band", "median"),
        ).reset_index().to_dict(orient="records"),
        "walkthroughs": walkthroughs,
    }
    (MANIFEST_DIR / "recent_realworld_summary.json").write_text(json.dumps(summary, indent=2))

    print(f"\n=== ALL RECENT 2025-2026 EXPERIMENTS COMPLETE IN {summary['total_wall_sec']}s ===")
    print("Paired Overall V1 vs V2:", json.dumps(paired_overall, indent=2))
    print("\nBy Workload:")
    tbl = df_runs.groupby(["benchmark", "n_rows", "workload_id", "fault_op", "method"]).agg(
        succ=("sql_verified", "mean"),
        med_t=("total_time_sec", "median"),
        iqr_t=("total_time_sec", lambda s: s.quantile(0.75) - s.quantile(0.25)),
        med_c=("edit_cost", "median"),
    ).reset_index()
    print(tbl.to_string(index=False))
    print("\nR3 Opt Gap:", json.dumps(summary["r3_opt_gap"], indent=2))
    print("\nR4 Mixed & R5 RQ4:", json.dumps(mixed_flux_out, indent=2))
    print("\nR5 Longitudinal:", json.dumps(summary["r5_longitudinal"], indent=2))
    print("\nWalkthroughs:", json.dumps(walkthroughs, indent=2))


if __name__ == "__main__":
    main()
