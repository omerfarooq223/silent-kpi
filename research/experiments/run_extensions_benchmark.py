"""Run 5-seed benchmarks for HAVING, rolling-window RANK(), and SCD Type 2 extensions,
and merge them idempotently into research/experiments/manifests/runs.csv and summary_stats.json.
"""

from __future__ import annotations

import json
from pathlib import Path
import time
import uuid

import pandas as pd

from research.baselines.v0_mutations import run_v0_baseline
from research.baselines.v1_generic_solver import run_v1_cpsat
from research.experiments.run_benchmark import (
    MANIFEST_DIR,
    _record_row,
    compute_summary_stats,
)
from research.faults.grammar import FaultGrammar
from research.method.v2_structure_aware import run_v2_structure_aware
from research.schemas.warehouse import WarehouseSpec, build_clean_warehouse
from research.workloads.specs import WorkloadSpec, eval_kpi_sql, pick_default_months


def main() -> None:
    seeds = [11, 22, 33, 44, 55]
    time_budget = 8.0

    con = build_clean_warehouse(WarehouseSpec("tpcds", scale_factor=1.0, seed=42, max_fact_rows=10000))
    m1, m2, d1, d2 = pick_default_months(con)
    win_ds = int(con.execute("SELECT COUNT(*) FROM FactSales WHERE date_key BETWEEN ? AND ?", [d1, d2]).fetchone()[0])

    cnts = dict(con.execute("""
        SELECT s.store_id, COUNT(*)::INT
        FROM FactSales f
        JOIN DimStore s ON f.store_key = s.store_key
        JOIN DimDate d ON f.date_key = d.date_key
        WHERE d.calendar_month = ?
        GROUP BY s.store_id;
    """, [m2]).fetchall())
    kpi_rev = eval_kpi_sql(con, WorkloadSpec("tmp", "store_rev", "threshold_ge", m2, m1, d1, d2))
    s_hav, v_hav = max(kpi_rev.items(), key=lambda kv: kv[1])
    min_c = int(cnts[s_hav]) - 2

    kpi_win = eval_kpi_sql(con, WorkloadSpec("tmp_w", "window_rolling_rank", "pairwise_rank", m2, m1, d1, d2))
    sorted_w = sorted(kpi_win.items(), key=lambda kv: kv[1], reverse=True)
    w1, w2 = sorted_w[0][0], sorted_w[1][0]

    kpi_scd = eval_kpi_sql(con, WorkloadSpec("tmp_s", "scd_tier_rev", "threshold_ge", m2, m1, d1, d2))
    flag_val = kpi_scd["Flagship"]

    ext_scenarios: list[tuple[WorkloadSpec, FaultGrammar, str]] = [
        (
            WorkloadSpec(
                "ds_having_evict", "having_filtered_rev", "threshold_ge", m2, m1, d1, d2,
                threshold_cents=int(v_hav * 0.50), target_group=s_hav, having_min_cnt=min_c,
                validation_tier="schema_balancing",
            ),
            FaultGrammar(("reassign_store",), max_edit_cost=8),
            "having_cnt_3",
        ),
        (
            WorkloadSpec(
                "ds_window_rank", "window_rolling_rank", "pairwise_rank", m2, m1, d1, d2,
                target_group=w1, compare_group=w2, validation_tier="schema_balancing",
            ),
            FaultGrammar(("reassign_store",), max_edit_cost=20),
            "rolling_rank",
        ),
        (
            WorkloadSpec(
                "ds_scd2_split", "scd_tier_rev", "threshold_ge", m2, m1, d1, d2,
                threshold_cents=int(flag_val * 0.98), target_group="Flagship",
                validation_tier="schema_balancing", preserve_store_balance=True,
            ),
            FaultGrammar(("scd_version_split",), max_edit_cost=12),
            "scd2_2pct",
        ),
    ]

    ext_records: list[dict] = []
    t0 = time.perf_counter()
    for wl, gram, m_regime in ext_scenarios:
        n_grp = len(eval_kpi_sql(con, wl))
        for seed in seeds:
            for method_name in ("v0_random", "v0_targeted", "v1_cpsat", "v2_structure"):
                rid = uuid.uuid4().hex[:10]
                if method_name.startswith("v0_"):
                    out = run_v0_baseline(con, wl, gram, variant=method_name, seed=seed, time_budget_sec=time_budget, max_candidates=150)
                elif method_name == "v1_cpsat":
                    out = run_v1_cpsat(con, wl, gram, seed=seed, time_budget_sec=time_budget)
                else:
                    out = run_v2_structure_aware(con, wl, gram, seed=seed, time_budget_sec=time_budget)
                ext_records.append(_record_row(rid, seed, "tpcds", win_ds, n_grp, wl, m_regime, gram.allowed_ops[0], gram.max_edit_cost, time_budget, out))
    con.close()

    df_ext = pd.DataFrame(ext_records)
    df_existing = pd.read_csv(MANIFEST_DIR / "runs.csv")
    df_existing = df_existing[~df_existing["workload_id"].isin(["ds_having_evict", "ds_window_rank", "ds_scd2_split"])]
    df_all = pd.concat([df_existing, df_ext], ignore_index=True)

    df_rq4 = pd.read_csv(MANIFEST_DIR / "rq4_assertions.csv")
    summary = compute_summary_stats(df_all, df_rq4)
    summary["extensions_wall_sec"] = round(time.perf_counter() - t0, 2)

    df_all.to_csv(MANIFEST_DIR / "runs.csv", index=False)
    df_all.to_parquet(MANIFEST_DIR / "runs.parquet", index=False)
    with open(MANIFEST_DIR / "summary_stats.json", "w") as f:
        json.dump(summary, f, indent=2)

    print(f"Extensions complete in {summary['extensions_wall_sec']}s. Total main rows: {len(df_all)}")
    print("Updated Paired V1 vs V2:", json.dumps(summary["paired_v1_vs_v2"], indent=2))
    for wid in ("ds_having_evict", "ds_window_rank", "ds_scd2_split"):
        sub = df_ext[df_ext["workload_id"] == wid]
        for m in ("v0_random", "v0_targeted", "v1_cpsat", "v2_structure"):
            gm = sub[sub["method"] == m]
            succ = gm["sql_verified"].mean()
            mt = gm["total_time_sec"].median()
            iqr = gm["total_time_sec"].quantile(0.75) - gm["total_time_sec"].quantile(0.25)
            mc = gm["edit_cost"].dropna().median()
            print(f"  {wid:16s} | {m:13s} | succ={succ:.1f} | med={mt:.4f} (iqr={iqr:.4f}) | cost={mc}")


if __name__ == "__main__":
    main()
