"""Reproduce the supplemental manuscript probes without replacing historical logs."""

from __future__ import annotations

import argparse
import json
from contextlib import ExitStack, closing
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

from research.baselines.v1_generic_solver import run_v1_cpsat
from research.experiments import run_extended_experiments as extended
from research.experiments.run_ablation_experiments import build_ablation_suite
from research.faults.grammar import FaultGrammar
from research.method.v2_structure_aware import run_v2_structure_aware
from research.schemas.warehouse import WarehouseSpec, build_clean_warehouse
from research.verifier import duckdb_verifier as verifier
from research.workloads.specs import WorkloadSpec, eval_kpi_sql, pick_default_months

MANIFESTS = Path(__file__).resolve().parent / "manifests"


def load_inventory():
    path = MANIFESTS / "manuscript_workload_audit.json"
    return {
        row["workload_id"]: row
        for row in json.loads(path.read_text())["configurations"]
    }


def run_model_build_probe():
    results = []
    with ExitStack() as stack:
        for con, dataset, nrows, workload, grammar, _ in build_ablation_suite(stack):
            con.execute("SET threads=1")
            for method, flags in [
                ("v1_cpsat", {}),
                ("v1_dep_proj", {"use_prefix_pool": False, "use_cap_prune": False}),
                ("v1_dep_cap", {"use_prefix_pool": False}),
                ("v1_dep_hints", {"use_prefix_pool": False, "use_hints": True}),
                ("v2_structure", {}),
            ]:
                metrics = {}
                fn = run_v1_cpsat if method == "v1_cpsat" else run_v2_structure_aware
                out = fn(
                    con,
                    workload,
                    grammar,
                    seed=11,
                    time_budget_sec=8,
                    metrics_out=metrics,
                    **flags,
                )
                results.append(
                    {
                        "workload": workload.workload_id,
                        "method": method,
                        "status": out.status,
                        "elapsed_sec": out.total_time_sec,
                        "verified": bool(out.verification and out.verification.valid),
                        "verified_edits": [asdict(e) for e in out.edits]
                        if out.verification and out.verification.valid
                        else [],
                        "metrics": metrics,
                    }
                )
            print(workload.workload_id, flush=True)
    (MANIFESTS / "manuscript_model_build_probe.json").write_text(
        json.dumps(
            {
                "seed": 11,
                "duckdb_threads": 1,
                "cp_sat_workers": 1,
                "budget_sec": 8,
                "runs": results,
            },
            indent=2,
        )
        + "\n"
    )


def shares(kpis, groups):
    total = sum(kpis.values())
    assert total > 0
    return {g: kpis.get(g, 0) / total for g in groups}


def alarm(share, median, band):
    return abs(share - median) / max(median, 1e-9) > band


def run_adaptive_fault_probe():
    configs = {
        "olist": (
            ["olist_thresh", "olist_shift", "olist_dup"],
            201801,
            ["SP", "PR", "RJ", "MG", "SC"],
        ),
        "uci_retail": (
            ["uci_rank_1m", "uci_shift_2m", "uci_dup_1m"],
            201106,
            ["United Kingdom", "Germany", "France", "EIRE", "Netherlands"],
        ),
        "nyc_tlc": (
            ["nyc_thresh", "nyc_shift_26", "nyc_dup"],
            202510,
            [
                "132_JFK_Airport",
                "138_LaGuardia_Airport",
                "161_Midtown_Center",
                "237_Upper_East_Side_South",
                "230_Times_Sq_Theatre_District",
            ],
        ),
        "uk_land_registry": (
            ["uk_thresh", "uk_shift", "uk_dup"],
            202501,
            ["GREATER LONDON", "GREATER MANCHESTER", "SURREY", "ESSEX", "KENT"],
        ),
    }
    inventory = load_inventory()

    results = []
    for name, (ids, first, groups) in configs.items():
        with closing(
            build_clean_warehouse(
                WarehouseSpec(
                    name, seed=42, max_fact_rows=200000 if name == "nyc_tlc" else None
                )
            )
        ) as con:
            con.execute("SET threads=1")
            for wid in ids:
                row = inventory[wid]
                wl = WorkloadSpec(
                    **{k: row[k] for k in WorkloadSpec.__dataclass_fields__ if k in row}
                )
                grammar = FaultGrammar(
                    **{k: row[k] for k in FaultGrammar.__dataclass_fields__}
                )
                months = con.execute(
                    "SELECT DISTINCT d.calendar_month FROM FactSales f JOIN DimDate d USING (date_key) WHERE d.calendar_month>=? AND d.calendar_month<? ORDER BY 1",
                    [first, wl.target_month],
                ).fetchall()
                assert len(months) >= 2
                previous = [
                    shares(
                        eval_kpi_sql(
                            con, replace(wl, query_template="store_rev", target_month=m)
                        ),
                        groups,
                    )
                    for (m,) in months
                ]
                bands = {}
                for group in groups:
                    history = np.array([sample[group] for sample in previous])
                    median = float(np.median(history))
                    band = max(
                        0.025,
                        3 * float(np.median(abs(history - median))) / max(median, 1e-9),
                    )
                    bands[group] = [median, band]
                clean = shares(
                    eval_kpi_sql(con, replace(wl, query_template="store_rev")), groups
                )
                clean_alarms = [g for g in groups if alarm(clean[g], *bands[g])]
                for seed in [11, 22, 33, 44, 55]:
                    out = run_v2_structure_aware(
                        con, wl, grammar, seed=seed, time_budget_sec=8.0
                    )
                    record = {
                        "dataset": name,
                        "workload": wid,
                        "seed": seed,
                        "month": wl.target_month,
                        "calibration_months": [m for (m,) in months],
                        "verified": bool(out.verification and out.verification.valid),
                        "clean_shares": clean,
                        "clean_alert_groups": clean_alarms,
                        "adaptive_bands": bands,
                    }
                    if record["verified"]:
                        perturbed = {}

                        def kpi_and_capture(
                            conn,
                            workload,
                            schema_prefix="",
                            *,
                            perturbed=perturbed,
                            groups=groups,
                        ):
                            values = eval_kpi_sql(conn, workload, schema_prefix)
                            if schema_prefix == "cand":
                                perturbed.update(
                                    shares(
                                        eval_kpi_sql(
                                            conn,
                                            replace(
                                                workload, query_template="store_rev"
                                            ),
                                            schema_prefix,
                                        ),
                                        groups,
                                    )
                                )
                            return values

                        with patch.object(verifier, "eval_kpi_sql", kpi_and_capture):
                            replay = verifier.verify_edits_duckdb(
                                con, wl, grammar, out.edits
                            )
                        assert replay.valid and perturbed
                        alerts = [g for g in groups if alarm(perturbed[g], *bands[g])]
                        record.update(
                            candidate_shares=perturbed,
                            candidate_alert_groups=alerts,
                            newly_alerting_groups=[
                                g for g in alerts if g not in clean_alarms
                            ],
                            edits=[asdict(e) for e in out.edits],
                        )
                    results.append(record)
                print(wid, flush=True)
    assert len(results) == 60
    verified = [r for r in results if r["verified"]]
    summary = {}
    for name in configs:
        rows = [a for a in verified if a["dataset"] == name]
        summary[name] = {
            "verified": len(rows),
            "clean_alerts": sum(bool(a["clean_alert_groups"]) for a in rows),
            "candidate_alerts": sum(bool(a["candidate_alert_groups"]) for a in rows),
            "new_alerts": sum(bool(a["newly_alerting_groups"]) for a in rows),
        }
    print(summary)
    (MANIFESTS / "manuscript_adaptive_fault_probe.json").write_text(
        json.dumps(
            {
                "source_configuration": "manuscript_workload_audit.json",
                "duckdb_threads": 1,
                "cp_sat_workers": 1,
                "time_budget_sec": 8,
                "summary": summary,
                "runs": results,
            },
            indent=2,
        )
        + "\n"
    )


def run_projection_objective_probe():
    inventory = load_inventory()
    runs = []

    def capture(con, wl, grammar, **options):
        metrics = {}
        out = run_v2_structure_aware(con, wl, grammar, metrics_out=metrics, **options)
        verified = bool(out.verification and out.verification.valid)
        runs.append(
            {
                "workload": asdict(wl),
                "grammar": asdict(grammar),
                "seed": options["seed"],
                "method": out.method,
                "status": out.status,
                "verified": verified,
                "cost": out.verification.edit_cost if verified else None,
                "elapsed_sec": out.total_time_sec,
                "cp_sat_attempts": metrics.get("cp_sat_attempts", []),
                "verified_edits": [asdict(e) for e in out.edits] if verified else [],
            }
        )
        return out

    with ExitStack() as stack:

        def build(spec):
            con = stack.enter_context(closing(build_clean_warehouse(spec)))
            con.execute("SET threads=1")
            return con

        ds = build(
            WarehouseSpec("tpcds", scale_factor=1.0, seed=42, max_fact_rows=10000)
        )
        olist = build(WarehouseSpec("olist"))
        uci = build(WarehouseSpec("uci_retail"))
        m1, m2, d1, d2 = pick_default_months(ds)
        kpi = eval_kpi_sql(
            ds, WorkloadSpec("tmp", "store_rev", "threshold_ge", m2, m1, d1, d2)
        )
        [(top_s, top_v), (sec_s, _)] = sorted(
            kpi.items(), key=lambda pair: pair[1], reverse=True
        )[:2]
        delta = eval_kpi_sql(
            ds, WorkloadSpec("tmp", "period_delta", "period_sign", m2, m1, d1, d2)
        )
        min_pos = min(
            ((k, v) for k, v in delta.items() if v > 0),
            key=lambda pair: pair[1],
            default=(top_s, 1.0),
        )[0]
        with patch.object(extended, "run_v2_structure_aware", capture):
            extended.run_large_projected_opt_gap(
                ds, olist, uci, m1, m2, d1, d2, top_s, sec_s, top_v, min_pos
            )
        print("Benchmark and retail projections complete", flush=True)
        ds.close()
        olist.close()
        uci.close()
        for name, ids in [
            ("nyc_tlc", ["nyc_shift_26"]),
            ("uk_land_registry", ["uk_shift", "uk_scd2"]),
        ]:
            con = build(
                WarehouseSpec(
                    name, seed=42, max_fact_rows=200_000 if name == "nyc_tlc" else None
                )
            )
            for wid in ids:
                row = inventory[wid]
                wl = WorkloadSpec(
                    **{k: row[k] for k in WorkloadSpec.__dataclass_fields__ if k in row}
                )
                grammar = FaultGrammar(
                    **{k: row[k] for k in FaultGrammar.__dataclass_fields__}
                )
                seeds = (
                    pd.read_csv(MANIFESTS / "recent_opt_gap.csv")
                    .query("workload_id==@wid")
                    .seed.tolist()
                )
                for seed in seeds:
                    capture(
                        con,
                        wl,
                        grammar,
                        seed=seed,
                        time_budget_sec=8,
                        use_prefix_pool=False,
                        method_label="v1_dep_proj",
                    )
                    capture(con, wl, grammar, seed=seed, time_budget_sec=8)
            print(name, "complete", flush=True)
            con.close()
    assert len(runs) == 180
    pairs = {}
    for item in runs:
        pairs.setdefault((item["workload"]["workload_id"], item["seed"]), []).append(
            item
        )
    assert len(pairs) == 90 and all(len(a) == 2 for a in pairs.values())
    matches = projected_certified = bound_certified = prefix_verified = (
        projection_verified
    ) = 0
    for projection, prefix in pairs.values():
        assert (
            projection["method"] == "v1_dep_proj" and prefix["method"] == "v2_structure"
        )
        prefix_verified += prefix["verified"]
        projection_verified += projection["verified"]
        if projection["verified"]:
            step = projection["cp_sat_attempts"][-1]
            projected_certified += step["status"] == "OPTIMAL"
            if prefix["verified"] and prefix["cost"] == projection["cost"]:
                matches += 1
                bound_certified += step["objective_bound"] == prefix["cost"]
    summary = {
        "pairs": len(pairs),
        "prefix_verified": prefix_verified,
        "projection_verified": projection_verified,
        "costs_matched": matches,
        "projection_status_optimal": projected_certified,
        "ranked_cost_at_projection_bound": bound_certified,
    }
    print(summary)
    (MANIFESTS / "manuscript_projection_objective_probe.json").write_text(
        json.dumps(
            {
                "budget_sec": 8,
                "duckdb_threads": 1,
                "cp_sat_workers": 1,
                "summary": summary,
                "runs": runs,
            },
            indent=2,
        )
        + "\n"
    )


def main():
    probes = {
        "model-build": run_model_build_probe,
        "adaptive-faults": run_adaptive_fault_probe,
        "projected-objectives": run_projection_objective_probe,
    }
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("probe", choices=probes)
    args = parser.parse_args()
    probes[args.probe]()


if __name__ == "__main__":
    main()
