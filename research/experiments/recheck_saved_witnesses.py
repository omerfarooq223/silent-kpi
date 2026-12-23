"""Replay the row-level witnesses retained in the experiment manifests."""

import json
from contextlib import closing
from dataclasses import asdict, replace
from pathlib import Path

from research.experiments.run_mixed_and_flux import _eval_boundary_flux_guard
from research.faults.grammar import EditOp, FaultGrammar
from research.method.assertion_synthesis import derive_supplemental_suite, evaluate_supplemental_sql
from research.schemas.warehouse import WarehouseSpec, build_clean_warehouse
from research.verifier.duckdb_verifier import verify_edits_duckdb
from research.workloads.specs import WorkloadSpec, eval_kpi_sql


MANIFESTS = Path(__file__).with_name("manifests")


def load_manifest(name):
    return json.loads((MANIFESTS / name).read_text())


def replay_rank(con, workload, saved, expected_kpis):
    stores = dict(con.execute("SELECT store_id, store_key FROM DimStore").fetchall())
    edits = []
    for item in saved["edits"]:
        row = con.execute("""
            SELECT s.store_id, f.date_key, f.sales_cents
            FROM FactSales f JOIN DimStore s USING (store_key)
            WHERE f.row_id = ?
        """, [item["row_id"]]).fetchone()
        expected_row = (item["orig_store"], item["date_key"], item["sales_cents"])
        if row != expected_row:
            raise ValueError(f"{workload.workload_id}: saved row {item['row_id']} differs from snapshot")
        edits.append(EditOp("reassign_store", item["row_id"], new_store_key=stores[item["new_store"]]))

    result = verify_edits_duckdb(con, workload, FaultGrammar(("reassign_store",), max_edit_cost=10), edits)
    clean = eval_kpi_sql(con, workload)
    con.execute("BEGIN")
    try:
        for edit in edits:
            con.execute("UPDATE FactSales SET store_key = ? WHERE row_id = ?", [edit.new_store_key, edit.row_id])
        edited = eval_kpi_sql(con, workload)
    finally:
        con.execute("ROLLBACK")
    groups = (workload.target_group, workload.compare_group)
    actual = tuple(kpi[group] for kpi in (clean, edited) for group in groups)
    if not result.valid or actual != expected_kpis or result.max_h_diff != saved["max_h_diff"]:
        raise ValueError(f"{workload.workload_id}: {result}, KPI values {actual}, expected {expected_kpis}")
    return asdict(result) | {"clean_compare": actual[1], "perturbed_compare": actual[3]}


def replay_swap(con, saved):
    high = saved["hi_jan_row"]
    low = saved["lo_dec_row"]
    group = "161_Midtown_Center"
    for item in (high, low):
        row = con.execute("""
            SELECT s.store_id, f.date_key, f.sales_cents
            FROM FactSales f JOIN DimStore s USING (store_key)
            WHERE f.row_id = ?
        """, [item["row_id"]]).fetchone()
        if row != (group, item["date_key"], item["sales_cents"]):
            raise ValueError(f"Saved boundary row {item['row_id']} differs from snapshot")
    workload = WorkloadSpec(
        "nyc_1m_count_preserving_swap", "store_rev", "threshold_ge",
        202601, 202512, 20251201, 20260131, target_group=group,
    )
    drop = high["sales_cents"] - low["sales_cents"]
    threshold = eval_kpi_sql(con, workload)[group] - drop + 1
    workload = replace(workload, threshold_cents=threshold)
    edits = [
        EditOp("date_shift", high["row_id"], new_date_key=low["date_key"]),
        EditOp("date_shift", low["row_id"], new_date_key=high["date_key"]),
    ]
    grammar = FaultGrammar(("date_shift",), max_date_shift_days=3, max_edit_cost=4)
    result = verify_edits_duckdb(con, workload, grammar, edits)
    suite = derive_supplemental_suite(con, workload, max_store_share_rel_shift=0.025)
    detected, _, _ = evaluate_supplemental_sql(con, workload, suite, edits=edits)
    flux_detected, _ = _eval_boundary_flux_guard(con, workload, edits=edits)
    if (
        not result.valid
        or result.kpi_clean_target - result.kpi_perturbed_target != saved["net_jan_revenue_drop_cents"]
        or result.max_h_diff != saved["max_h_diff"]
        or detected != saved["det_3rule"]
        or flux_detected != saved["det_4rule_flux"]
    ):
        raise ValueError(f"{workload.workload_id}: {result}, alerts: {detected}, {flux_detected}")
    return asdict(result) | {"det_3rule": detected, "det_4rule_flux": flux_detected}


def main():
    retail = load_manifest("extended_experiments.json")["j4_walkthroughs"]
    recent = load_manifest("recent_realworld_summary.json")["walkthroughs"]
    swap = load_manifest("scalability_baselines.json")["count_preserving_swap"]
    results = {}
    with closing(build_clean_warehouse(WarehouseSpec("olist"))) as con:
        workload = WorkloadSpec(
            "olist_rank_cat", "store_rev", "pairwise_rank", 201805, 201804, 20180401, 20180531,
            target_group="PR", compare_group="RJ", preserve_category_balance=True,
        )
        saved = retail[workload.workload_id]
        results[workload.workload_id] = replay_rank(
            con, workload, saved, tuple(saved[key] for key in ("clean_PR", "clean_RJ", "dirty_PR", "dirty_RJ"))
        )
    with closing(build_clean_warehouse(WarehouseSpec("uci_retail"))) as con:
        start, end = con.execute("SELECT MIN(date_key), MAX(date_key) FROM FactSales").fetchone()
        workload = WorkloadSpec(
            "uci_full_530k", "store_rev", "pairwise_rank", 201111, 201110, start, end,
            target_group="France", compare_group="EIRE",
        )
        saved = retail[workload.workload_id]
        results[workload.workload_id] = replay_rank(
            con, workload, saved,
            tuple(saved[key] for key in ("clean_france", "clean_eire", "dirty_france", "dirty_eire")),
        )

    for spec, label, start, end in (
        (WarehouseSpec("nyc_tlc", seed=42, max_fact_rows=1_000_000), "nyc_full_1m", 20251001, 20260131),
        (WarehouseSpec("uk_land_registry"), "uk_full_1m", 20250101, 20251231),
    ):
        with closing(build_clean_warehouse(spec)) as con:
            saved = recent[label]
            workload = WorkloadSpec(
                label, "store_rev", "pairwise_rank", 202512, 202511, start, end,
                target_group=saved["target_group"], compare_group=saved["compare_group"],
            )
            results[label] = replay_rank(
                con, workload, saved,
                tuple(saved[key] for key in ("clean_target", "clean_compare", "dirty_target", "dirty_compare")),
            )
            if label == "nyc_full_1m":
                results["nyc_1m_count_preserving_swap"] = replay_swap(con, swap)

    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
