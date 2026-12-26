"""Exhaustively verify bounded edits on small, explicitly enumerated warehouses."""

from __future__ import annotations

import argparse
from dataclasses import asdict, replace
from itertools import product
import json
from pathlib import Path

from research.faults.grammar import EditOp, FaultGrammar, total_edit_cost
from research.method.v2_structure_aware import run_v2_structure_aware
from research.schemas.warehouse import WarehouseSpec, build_clean_warehouse
from research.verifier.duckdb_verifier import verify_edits_duckdb
from research.workloads.specs import WorkloadSpec

PREV = 20250131
CURRENT = 20250201
NEXT_DAY = 20250202

CONTRACTS = (
    ("revenue", {}),
    ("partial_month", {"window_start_date_key": NEXT_DAY, "preserve_store_month_balance": True}),
    ("revenue_subgroup", {"validation_tier": "strong_subgroup"}),
    ("revenue_subgroup_monthly", {"validation_tier": "strong_subgroup", "preserve_store_month_balance": True}),
    ("category", {"query_template": "store_cat_rev", "target_group": "S1|Electronics", "preserve_category_balance": True}),
    ("count", {"query_template": "store_cnt", "threshold_cents": 2}),
    ("period", {"query_template": "period_delta", "decision_type": "period_sign"}),
    ("average", {"query_template": "store_avg_ticket", "threshold_cents": 5}),
    ("average_subgroup", {"query_template": "store_avg_ticket", "threshold_cents": 5,
                          "validation_tier": "strong_subgroup"}),
    ("having", {"query_template": "having_filtered_rev", "having_min_cnt": 2, "threshold_cents": 5}),
    ("having_zero", {"query_template": "having_filtered_rev", "having_min_cnt": 2, "threshold_cents": 0}),
    ("rank", {"decision_type": "pairwise_rank", "compare_group": "S2"}),
    ("rolling", {"query_template": "window_rolling_rank", "decision_type": "pairwise_rank", "compare_group": "S2"}),
    ("rolling_subgroup", {"query_template": "window_rolling_rank", "decision_type": "pairwise_rank",
                          "compare_group": "S2", "validation_tier": "strong_subgroup"}),
    ("tier", {"query_template": "scd_tier_rev", "target_group": "Standard", "threshold_cents": 5}),
)

FIXTURES = {
    "capacity": [(1, CURRENT, 8), (1, CURRENT, 2)],
    "swap": [(1, CURRENT, 6), (1, CURRENT, 4), (2, CURRENT, 5), (2, CURRENT, 5)],
    "period": [(1, CURRENT, 4), (1, CURRENT, 4), (1, PREV, 1), (2, PREV, 8)],
    "average": [(1, CURRENT, 8), (2, NEXT_DAY, 9)],
    "rolling": [(1, CURRENT, 1), (1, PREV, 10), (2, CURRENT, 2)],
    "compensation": [(1, CURRENT, 4), (1, CURRENT, 6), (2, PREV, 3), (2, NEXT_DAY, 7)],
}


def enumerate_edits(rows, versions, workload, grammar):
    """Enumerate each compatible row-action assignment up to the cost bound."""
    op = grammar.allowed_ops[0]
    eligible = [(i, store, day, version) for i, (store, day, _, version) in enumerate(rows, 1)
                if workload.window_start_date_key <= day <= workload.window_end_date_key]
    if op == "dup_omit":
        for actions in product((0, 1, -1), repeat=len(eligible)):
            donors = [row[0] for row, action in zip(eligible, actions) if action == 1]
            omissions = [row[0] for row, action in zip(eligible, actions) if action == -1]
            if 0 < len(donors) == len(omissions) and 2 * len(donors) <= grammar.max_edit_cost:
                yield [EditOp(op, i, omit_row_id=j) for i, j in zip(donors, omissions)]
        return
    choices = []
    for i, store, day, version in eligible:
        if op == "reassign_store":
            edits = [EditOp(op, i, new_store_key=3 - store)]
        elif op == "scd_version_split":
            edits = [EditOp(op, i, new_version_key=v) for v in versions[store] if v != version]
        else:
            edits = [EditOp(op, i, new_date_key=d)
                     for d in (PREV, CURRENT, NEXT_DAY)
                     if d != day and workload.window_start_date_key <= d <= workload.window_end_date_key]
        choices.append([None, *edits])
    for actions in product(*choices):
        edits = [e for e in actions if e is not None]
        if 0 < total_edit_cost(edits) <= grammar.max_edit_cost:
            yield edits


def run():
    records = []
    with build_clean_warehouse(WarehouseSpec("synthetic", max_fact_rows=4)) as con:
        con.execute("SET threads=1")
        con.execute("DELETE FROM FactSales")
        con.execute("DELETE FROM DimStoreSCD2 WHERE store_id NOT IN ('S1','S2')")
        con.execute("DELETE FROM DimStore WHERE store_key NOT IN (1,2)")
        versions = {
            store: [v for v, in con.execute(
                "SELECT version_key FROM DimStoreSCD2 WHERE store_id=? ORDER BY version_key", [f"S{store}"]
            ).fetchall()]
            for store in (1, 2)
        }
        assert len(versions[1]) == 2 and versions[2]
        for fixture, raw_rows in FIXTURES.items():
            con.execute("DELETE FROM FactSales")
            rows = [(s, d, a, versions[s][-1 if d == NEXT_DAY else 0]) for s, d, a in raw_rows]
            con.executemany("INSERT INTO FactSales VALUES (?,?,?,?,?,1,?)", [
                (i, store, day, 1 + (i % 2), amount, version)
                for i, (store, day, amount, version) in enumerate(rows, 1)
            ])
            for name, settings in CONTRACTS:
                contract = replace(
                    WorkloadSpec(f"{fixture}:{name}", "store_rev", "threshold_ge", 202502, 202501,
                                 PREV, NEXT_DAY, 9, "S1"),
                    **settings,
                )
                for op, budget in (("reassign_store", 2), ("date_shift", 2), ("dup_omit", 4),
                                   ("scd_version_split", 2)):
                    if op == "scd_version_split" and name != "tier":
                        continue
                    if fixture == "capacity" and op == "date_shift":
                        budget = 1
                    grammar = FaultGrammar((op,), max_edit_cost=budget, max_date_shift_days=2)
                    n_edits = 0
                    optimum = None
                    for edits in enumerate_edits(rows, versions, contract, grammar):
                        n_edits += 1
                        valid = verify_edits_duckdb(con, contract, grammar, edits)
                        if valid.valid:
                            optimum = min(optimum or valid.edit_cost, valid.edit_cost)
                    results = {}
                    for label, projected in (("full", False), ("projected", True)):
                        outcome = run_v2_structure_aware(
                            con, contract, grammar, use_dep_proj=projected, use_cap_prune=projected,
                            use_prefix_pool=False, time_budget_sec=8, seed=11,
                        )
                        cost = outcome.verification.edit_cost if outcome.found else None
                        assert outcome.status != "TIMEOUT", (fixture, name, op, label)
                        assert cost == optimum, (fixture, name, op, label, cost, optimum, outcome.status)
                        results[label] = {"status": outcome.status, "cost": cost}
                    records.append({
                        "contract": asdict(contract), "grammar": asdict(grammar),
                        "candidate_assignments": n_edits, "oracle_minimum": optimum, **results,
                    })
    return {
        "fixtures": FIXTURES,
        "contracts": len(records),
        "candidate_assignments": sum(record["candidate_assignments"] for record in records),
        "feasible": sum(record["oracle_minimum"] is not None for record in records),
        "solver_checks": 2 * len(records),
        "runs": records,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = run()
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    print({k: result[k] for k in ("contracts", "candidate_assignments", "feasible", "solver_checks")})


if __name__ == "__main__":
    main()
