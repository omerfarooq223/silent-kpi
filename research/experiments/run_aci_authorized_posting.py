"""Run the approval-aware control comparison on fresh ACI target months."""

from __future__ import annotations

import argparse
from calendar import monthrange
from collections import Counter
from dataclasses import asdict, replace
from datetime import date, timedelta
import json
from pathlib import Path
import platform

import duckdb
import ortools

from research.experiments.run_aci_heldout_controls import (
    OPERATORS, SHARDS, SOURCES, TIME_LIMIT, digest,
)
from research.faults.grammar import EditOp, FaultGrammar
from research.method.approved_posting_control import PostingApproval, approved_release_signals, release_signals
from research.method.v2_structure_aware import run_v2_structure_aware
from research.schemas.warehouse import _attach_scd2_dimension
from research.verifier.duckdb_verifier import verify_edits_duckdb
from research.workloads.specs import WorkloadSpec, eval_kpi_sql

TARGET_MONTHS = {"registry": tuple(range(202402, 202410)), "nyc": (202610,)}


def prepare(con, source, data, nyc_context):
    locations = list(SOURCES[source])
    if source == "nyc":
        paths = [nyc_context, data / "yellow_tripdata_2026-10.parquet"]
        con.execute("""
            CREATE TEMP TABLE raw AS
            SELECT parse_filename(filename) || ':' || file_row_number AS id,
                   CAST(tpep_pickup_datetime AS DATE) AS day,
                   CAST(PULocationID AS VARCHAR) AS location,
                   COALESCE(CAST(payment_type AS VARCHAR), '?') AS category,
                   TRY_CAST(ROUND(total_amount * 100) AS BIGINT) AS amount
            FROM read_parquet(?, filename=true, file_row_number=true, union_by_name=true)
            WHERE CAST(PULocationID AS VARCHAR) IN (SELECT UNNEST(?))
              AND tpep_pickup_datetime >= DATE '2026-09-01'
              AND tpep_pickup_datetime < DATE '2026-11-01'
              AND MONTH(tpep_pickup_datetime) = CAST(regexp_extract(filename, '2026-([0-9]{2})', 1) AS INTEGER)
        """, [[str(p) for p in paths], locations])
        first_day, last_day = date(2026, 9, 1), date(2026, 10, 31)
    else:
        paths = [data / "pp-2024.csv"]
        con.execute("""
            CREATE TEMP TABLE raw AS
            SELECT column00 AS id, CAST(column02 AS TIMESTAMP)::DATE AS day,
                   UPPER(column13) AS location, column04 || ':' || column06 AS category,
                   TRY_CAST(column01 AS BIGINT) AS amount
            FROM read_csv(?, header=false, all_varchar=true)
            WHERE UPPER(column13) IN (SELECT UNNEST(?))
              AND column02 >= '2024-01-01' AND column02 < '2024-10-01'
        """, [str(paths[0]), locations])
        first_day, last_day = date(2024, 1, 1), date(2024, 9, 30)
    con.execute("""
        CREATE TEMP TABLE sampled AS
        WITH labeled AS (
            SELECT id, day, location, category, amount,
                   CAST(strftime(day, '%Y%m') AS INTEGER) AS month,
                   CAST('0x' || substr(md5(id), 1, 8) AS UBIGINT) % ? AS shard,
                   DAY(day) <= 3 OR DAY(day) >= 28 AS edge
            FROM raw WHERE amount > 0 AND category IS NOT NULL
        ), ranked AS (
            SELECT *, ROW_NUMBER() OVER (
                PARTITION BY month, location, shard, edge ORDER BY md5('sample:' || id), id
            ) AS pick
            FROM labeled
        )
        SELECT ROW_NUMBER() OVER (ORDER BY month, location, day, id) AS row_id,
               month, shard, day, location, category, amount
        FROM ranked WHERE (edge AND pick <= 24) OR (NOT edge AND pick <= 72);
    """, [SHARDS])
    con.execute("""
        DROP TABLE raw;
        CREATE TABLE DimStore AS
            SELECT ROW_NUMBER() OVER (ORDER BY location)::INTEGER AS store_key,
                   location AS store_id, 'study' AS region
            FROM (SELECT DISTINCT location FROM sampled);
        CREATE TABLE DimProduct AS
            SELECT ROW_NUMBER() OVER (ORDER BY category)::INTEGER AS product_key,
                   category AS product_id, category
            FROM (SELECT DISTINCT category FROM sampled);
    """)
    con.execute("""
        CREATE TABLE DimDate AS
        SELECT CAST(strftime(d, '%Y%m%d') AS INTEGER) AS date_key, d::DATE AS full_date,
               CAST(strftime(d, '%Y%m') AS INTEGER) AS calendar_month, DAY(d) AS day_of_month
        FROM generate_series(?::DATE, ?::DATE, INTERVAL '1 DAY') AS series(d)
    """, [first_day, last_day])
    return {p.name: digest(p) for p in paths}


def load_release(con, source, month, shard):
    con.execute("DROP TABLE IF EXISTS FactSales; DROP TABLE IF EXISTS DimStoreSCD2; DROP TABLE IF EXISTS source_release")
    con.execute("""
        CREATE TABLE FactSales AS
        SELECT a.row_id, s.store_key, d.date_key, p.product_key, a.amount AS sales_cents, 1 AS quantity
        FROM sampled a
        JOIN DimStore s ON s.store_id = a.location
        JOIN DimDate d ON d.full_date = a.day
        JOIN DimProduct p ON p.category = a.category
        WHERE a.month IN (?, ?) AND a.shard = ?
        ORDER BY a.row_id
    """, [month - 1, month, shard])
    _attach_scd2_dimension(con)
    con.execute("CREATE TEMP TABLE source_release AS SELECT * FROM FactSales")
    target = SOURCES[source][(month + shard) % len(SOURCES[source])]
    end = monthrange(month // 100, month % 100)[1]
    return WorkloadSpec(f"{source}-{month}-{shard}", "store_rev", "threshold_ge",
                        month, month - 1, (month - 1) * 100 + 1, month * 100 + end,
                        target_group=target)


def posting_approval(con, contract, cross_month):
    month = contract.target_month
    target_first = date(month // 100, month % 100, 1)
    previous_last = target_first - timedelta(days=1)
    first_key = int(target_first.strftime("%Y%m%d"))
    previous_key = int(previous_last.strftime("%Y%m%d"))
    if cross_month:
        row = con.execute("""
            SELECT row_id, date_key FROM FactSales JOIN DimStore USING (store_key)
            WHERE date_key IN (?, ?)
            ORDER BY (store_id = ?) DESC, date_key DESC, store_id, row_id LIMIT 1
        """, [first_key, previous_key, contract.target_group]).fetchone()
        if row is None:
            return None
        row_id, old = row
        new = previous_key if old == first_key else first_key
    else:
        row = con.execute("""
            SELECT row_id, date_key FROM FactSales JOIN DimStore USING (store_key)
            WHERE store_id=? AND date_key BETWEEN ? AND ? ORDER BY row_id LIMIT 1
        """, [contract.target_group, month * 100 + 4, month * 100 + 26]).fetchone()
        if row is None:
            raise ValueError(f"No interior row in planned release {contract.workload_id}")
        row_id, old = row
        new = old + 1
    return PostingApproval(contract.workload_id, row_id, old, new)


def materialize(con, *, movements=(), edits=()):
    con.execute("DROP TABLE IF EXISTS observed_release; CREATE TEMP TABLE observed_release AS SELECT * FROM source_release")
    for move in movements:
        con.execute("UPDATE observed_release SET date_key=? WHERE row_id=?", [move.new_date_key, move.row_id])
    next_id, = con.execute("SELECT MAX(row_id)+1 FROM observed_release").fetchone()
    for edit in edits:
        if edit.op_type == "reassign_store":
            con.execute("UPDATE observed_release SET store_key=? WHERE row_id=?", [edit.new_store_key, edit.row_id])
        elif edit.op_type == "date_shift":
            con.execute("UPDATE observed_release SET date_key=? WHERE row_id=?", [edit.new_date_key, edit.row_id])
        elif edit.op_type == "dup_omit":
            con.execute("""
                INSERT INTO observed_release
                SELECT ?, store_key, date_key, product_key, sales_cents, quantity, store_version_key
                FROM observed_release WHERE row_id=?
            """, [next_id, edit.row_id])
            con.execute("DELETE FROM observed_release WHERE row_id=?", [edit.omit_row_id])
            next_id += 1
        else:
            raise ValueError(f"Out-of-study edit {edit.op_type}")


def evaluate(con, workload, approvals):
    return {
        "frozen_signals": release_signals(con, workload, use_expected=False),
        "approval_aware_signals": approved_release_signals(con, workload, approvals),
    }


def rows_summary(rows):
    outcomes = [(bool(row["frozen_signals"]), bool(row["approval_aware_signals"])) for row in rows]
    return {
        "cases": len(rows),
        "frozen_alerts": sum(left for left, _ in outcomes),
        "approval_aware_alerts": sum(right for _, right in outcomes),
        "frozen_only": sum(left and not right for left, right in outcomes),
        "approval_aware_only": sum(right and not left for left, right in outcomes),
    }


def study(data, context):
    files, searches, faults, benign, challenges, missing_boundary = {}, [], [], [], [], []
    for source, months in TARGET_MONTHS.items():
        with duckdb.connect(":memory:", config={"threads": 1, "memory_limit": "2GB",
                                               "max_temp_directory_size": "0B"}) as con:
            files[source] = prepare(con, source, data, context)
            for month in months:
                for shard in range(SHARDS):
                    workload = load_release(con, source, month, shard)
                    across = posting_approval(con, workload, cross_month=True)
                    within = posting_approval(con, workload, cross_month=False)
                    identifier = {"source": source, "month": month, "shard": shard,
                                  "release_id": workload.workload_id}
                    cases = [("clean", ()), ("approved_within", (within,))]
                    if across is not None:
                        cases.append(("approved_across", (across,)))
                    else:
                        missing_boundary.append(identifier)
                    for name, approvals in cases:
                        materialize(con, movements=approvals)
                        benign.append({**identifier, "case": name, "approvals": [asdict(a) for a in approvals],
                                       **evaluate(con, workload, approvals)})
                    if across is not None:
                        other_key = across.old_date_key + (1 if across.old_date_key % 100 == 1 else -1)
                        for name, observed, approvals in (
                            ("unapproved_cross", across, ()),
                            ("approved_wrong_date", replace(across, new_date_key=other_key), (across,)),
                        ):
                            materialize(con, movements=(observed,))
                            challenges.append({**identifier, "case": name, "observed_move": asdict(observed),
                                               "approvals": [asdict(a) for a in approvals],
                                               **evaluate(con, workload, approvals)})
                    for approvals in ([(), (across,)] if across is not None else [()]):
                        if approvals:
                            con.execute("UPDATE FactSales SET date_key=? WHERE row_id=?", [across.new_date_key, across.row_id])
                        clean = eval_kpi_sql(con, workload)[workload.target_group]
                        contract = replace(workload, threshold_cents=clean - max(1, clean // 200))
                        row_count, = con.execute("SELECT COUNT(*) FROM FactSales").fetchone()
                        for op in OPERATORS:
                            grammar = FaultGrammar((op,), max_edit_cost=4, max_date_shift_days=3)
                            result = run_v2_structure_aware(con, contract, grammar, seed=11, time_budget_sec=TIME_LIMIT)
                            on_time = result.found and result.total_time_sec <= TIME_LIMIT
                            row = {**identifier, "op": op, "rows": row_count, "status": result.status,
                                   "on_time": on_time, "elapsed_sec": result.total_time_sec,
                                   "contract": asdict(contract), "grammar": asdict(grammar),
                                   "approvals": [asdict(a) for a in approvals],
                                   "edits": [asdict(e) for e in result.edits]}
                            searches.append(row)
                            if result.found:
                                # Search uses the approved source as its clean snapshot.
                                oracle = verify_edits_duckdb(con, contract, grammar, result.edits)
                                assert oracle.valid and oracle == result.verification
                                row["oracle"] = asdict(oracle)
                                if on_time:
                                    materialize(con, movements=approvals, edits=result.edits)
                                    faults.append({**row, **evaluate(con, contract, approvals)})
                print(f"{source} {month}: completed {SHARDS} releases", flush=True)
    sensitivity = rows_summary(faults)
    false_alarms = rows_summary(benign)
    return {
        "protocol_sha256": digest(Path(__file__).with_name("aci_authorized_posting_protocol.md")),
        "runner_sha256": digest(Path(__file__)),
        "control_sha256": digest(Path("research/method/approved_posting_control.py")),
        "environment": {"platform": platform.platform(), "python": platform.python_version(),
                        "duckdb": duckdb.__version__, "ortools": ortools.__version__,
                        "duckdb_threads": 1, "solver_workers": 1, "deadline_sec": TIME_LIMIT},
        "target_months": TARGET_MONTHS, "shards": SHARDS, "input_sha256": files,
        "searches_n": len(searches), "search_statuses": dict(Counter(row["status"] for row in searches)),
        "detection": sensitivity, "false_alarms": false_alarms,
        "gate": {"observed_false_alarm_limit": 0.05, "allowed_detection_losses": 0,
                 "met": bool(faults) and sensitivity["frozen_only"] == 0 and
                        false_alarms["approval_aware_alerts"] / false_alarms["cases"] < 0.05},
        "by_source": {source: {"detection": rows_summary([r for r in faults if r["source"] == source]),
                               "false_alarms": rows_summary([r for r in benign if r["source"] == source])}
                      for source in TARGET_MONTHS},
        "by_operator": {op: rows_summary([r for r in faults if r["op"] == op]) for op in OPERATORS},
        "faults_with_approval": rows_summary([r for r in faults if r["approvals"]]),
        "faults_without_approval": rows_summary([r for r in faults if not r["approvals"]]),
        "by_benign_case": {k: rows_summary([r for r in benign if r["case"] == k])
                           for k in ("clean", "approved_within", "approved_across")},
        "by_challenge": {k: rows_summary([r for r in challenges if r["case"] == k])
                         for k in ("unapproved_cross", "approved_wrong_date")},
        "missing_boundary_release_ids": missing_boundary,
        "benign": benign, "searches": searches, "faults": faults, "challenges": challenges,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("research/data/authorized_controls"))
    parser.add_argument("--nyc-context", type=Path,
                        default=Path("research/data/heldout_controls/yellow_tripdata_2026-09.parquet"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    summary = study(args.data, args.nyc_context)
    stage = args.output.with_suffix(".tmp")
    stage.write_text(json.dumps(summary, indent=2) + "\n")
    stage.replace(args.output)
    print({key: summary[key] for key in ("searches_n", "detection", "false_alarms", "gate")})


if __name__ == "__main__":
    main()
