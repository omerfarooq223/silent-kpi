"""Run the offline, time-held-out comparison in aci_heldout_protocol.md."""

from __future__ import annotations

import argparse
from calendar import monthrange
from dataclasses import asdict, replace
from datetime import date
from hashlib import file_digest
import json
from pathlib import Path
import platform
import statistics
import time

import duckdb
import numpy as np
import ortools

from research.experiments.run_mixed_and_flux import _eval_boundary_flux_guard
from research.faults.grammar import EditOp, FaultGrammar
from research.method.assertion_synthesis import derive_supplemental_suite, evaluate_supplemental_sql
from research.method.v2_structure_aware import run_v2_structure_aware
from research.schemas.warehouse import _attach_scd2_dimension
from research.verifier.duckdb_verifier import verify_edits_duckdb
from research.workloads.specs import WorkloadSpec, eval_kpi_sql

SOURCES = {
    "registry": ("GREATER LONDON", "GREATER MANCHESTER", "SURREY", "ESSEX"),
    "nyc": ("132", "138", "161", "237"),
}
CALIBRATION = (202603, 202604)
HELD_OUT = (202605, 202606, 202607, 202608, 202609)
SHARDS = 8
TIME_LIMIT = 2.0
BENIGN = ("clean_reload", "authorized_intra_month_correction", "authorized_posting_correction")
OPERATORS = ("reassign_store", "date_shift", "dup_omit")


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def prepare(con, data, source):
    locations = list(SOURCES[source])
    if source == "nyc":
        paths = [data / f"yellow_tripdata_2026-{month:02}.parquet" for month in range(2, 10)]
        # file_row_number identifies an original record even if its values repeat.
        con.execute("""
            CREATE TEMP TABLE raw AS
            SELECT parse_filename(filename) || ':' || file_row_number AS id,
                   CAST(tpep_pickup_datetime AS DATE) AS day, CAST(PULocationID AS VARCHAR) AS location,
                   COALESCE(CAST(payment_type AS VARCHAR), '?') AS category,
                   TRY_CAST(ROUND(total_amount * 100) AS BIGINT) AS amount,
                   CAST(regexp_extract(filename, '2026-([0-9]{2})', 1) AS INTEGER) AS source_month
            FROM read_parquet(?, filename=true, file_row_number=true, union_by_name=true)
            WHERE CAST(PULocationID AS VARCHAR) IN (SELECT UNNEST(?))
              AND tpep_pickup_datetime >= DATE '2026-02-01' AND tpep_pickup_datetime < DATE '2026-10-01'
        """, [[str(p) for p in paths], locations])
        con.execute("DELETE FROM raw WHERE MONTH(day) <> source_month")
    else:
        paths = [data / "pp-2026.csv"]
        con.execute("""
            CREATE TEMP TABLE raw AS
            SELECT column00 AS id, CAST(column02 AS TIMESTAMP)::DATE AS day,
                   UPPER(column13) AS location, column04 || ':' || column06 AS category,
                   TRY_CAST(column01 AS BIGINT) AS amount
            FROM read_csv(?, header=false, all_varchar=true)
            WHERE UPPER(column13) IN (SELECT UNNEST(?))
              AND column02 >= '2026-02-01' AND column02 < '2026-10-01'
        """, [str(paths[0]), locations])
    con.execute("""
        CREATE TEMP TABLE sampled AS
        WITH labeled AS (
            SELECT id, day, location, category, amount,
                   CAST(strftime(day, '%Y%m') AS INTEGER) AS month,
                   CAST('0x' || substr(md5(id), 1, 8) AS UBIGINT) % ? AS shard,
                   DAY(day) <= 3 OR DAY(day) >= 28 AS edge
            FROM raw
            WHERE amount > 0 AND category IS NOT NULL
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
               location AS store_id, 'study' AS region FROM (SELECT DISTINCT location FROM sampled);
        CREATE TABLE DimProduct AS
        SELECT ROW_NUMBER() OVER (ORDER BY category)::INTEGER AS product_key,
               category AS product_id, category FROM (SELECT DISTINCT category FROM sampled);
        CREATE TABLE DimDate AS
        SELECT CAST(strftime(d, '%Y%m%d') AS INTEGER) AS date_key, d::DATE AS full_date,
               CAST(strftime(d, '%Y%m') AS INTEGER) AS calendar_month, DAY(d) AS day_of_month
        FROM generate_series(DATE '2026-02-01', DATE '2026-09-30', INTERVAL '1 DAY') AS series(d);
    """)
    return {p.name: digest(p) for p in paths}


def load_release(con, source, month, shard):
    previous = month - 1
    con.execute("DROP TABLE IF EXISTS FactSales; DROP TABLE IF EXISTS DimStoreSCD2;")
    con.execute("""
        CREATE TABLE FactSales AS
        SELECT a.row_id, s.store_key, d.date_key, p.product_key, a.amount AS sales_cents, 1 AS quantity
        FROM sampled a
        JOIN DimStore s ON s.store_id = a.location
        JOIN DimDate d ON d.full_date = a.day
        JOIN DimProduct p ON p.category = a.category
        WHERE a.month IN (?, ?) AND a.shard = ?
        ORDER BY a.row_id
    """, [previous, month, shard])
    _attach_scd2_dimension(con)
    target = SOURCES[source][(month + shard) % len(SOURCES[source])]
    end_day = monthrange(2026, month % 100)[1]
    contract = WorkloadSpec(
        f"{source}-{month}-{shard}", "store_rev", "threshold_ge", month, previous,
        previous * 100 + 1, month * 100 + end_day, target_group=target,
    )
    clean = eval_kpi_sql(con, contract)
    if target not in clean:
        raise RuntimeError(f"Empty prespecified target in {contract.workload_id}")
    return replace(contract, threshold_cents=clean[target] - max(1, clean[target] // 200))


def permitted_posting(con, contract):
    """Select a defined benign adjustment without reading either guard outcome."""
    last_prior_day = date(2026, contract.prev_month % 100, monthrange(2026, contract.prev_month % 100)[1])
    prior_key = int(last_prior_day.strftime("%Y%m%d"))
    current_key = contract.target_month * 100 + 1
    row = con.execute("""
        SELECT f.row_id, f.date_key FROM FactSales f
        JOIN DimStore s USING (store_key)
        WHERE s.store_id = ? AND f.date_key IN (?, ?)
        ORDER BY f.date_key DESC, f.row_id LIMIT 1
    """, [contract.target_group, prior_key, current_key]).fetchone()
    if row is None:
        return []
    return [EditOp("date_shift", row[0], new_date_key=prior_key if row[1] == current_key else current_key)]


def value_guard_score(con, edits):
    """Compare the loaded candidate's store-month totals with the source ledger."""
    started = time.perf_counter()
    con.execute("CREATE TEMP TABLE release_candidate AS SELECT * FROM FactSales")
    try:
        for edit in edits:
            if edit.op_type == "reassign_store":
                con.execute("UPDATE release_candidate SET store_key=? WHERE row_id=?",
                            [edit.new_store_key, edit.row_id])
            elif edit.op_type == "date_shift":
                con.execute("UPDATE release_candidate SET date_key=? WHERE row_id=?",
                            [edit.new_date_key, edit.row_id])
            else:
                con.execute("""
                    INSERT INTO release_candidate
                    SELECT (SELECT MAX(row_id) + 1 FROM release_candidate), store_key,
                           date_key, product_key, sales_cents, quantity, store_version_key
                    FROM release_candidate WHERE row_id = ?
                """, [edit.row_id])
                con.execute("DELETE FROM release_candidate WHERE row_id = ?", [edit.omit_row_id])
        score, = con.execute("""
            WITH reference AS (
                SELECT store_key, calendar_month, SUM(sales_cents) AS amount
                FROM FactSales JOIN DimDate USING (date_key) GROUP BY 1, 2
            ), actual AS (
                SELECT store_key, calendar_month, SUM(sales_cents) AS amount
                FROM release_candidate JOIN DimDate USING (date_key) GROUP BY 1, 2
            )
            SELECT COALESCE(MAX(ABS(COALESCE(a.amount, 0) - COALESCE(r.amount, 0))
                                / GREATEST(1, COALESCE(r.amount, 0))), 0)
            FROM reference r FULL JOIN actual a USING (store_key, calendar_month)
        """).fetchone()
        return float(score), time.perf_counter() - started
    finally:
        con.execute("DROP TABLE release_candidate")


def evaluate(con, contract, edits):
    suite = derive_supplemental_suite(con, contract)
    detected3, triggers, t3 = evaluate_supplemental_sql(
        con, contract, suite, edits=edits,
    )
    detected4, t4 = _eval_boundary_flux_guard(con, contract, edits=edits)
    value, t_value = value_guard_score(con, edits)
    return {
        "incumbent": detected3 or detected4, "triggers": triggers, "flux_triggered": detected4,
        "value_score": value, "incumbent_sec": t3 + t4, "value_sec": t_value,
    }


def benign_cases(con, contract, source, month, shard):
    interior_row = con.execute("""
        SELECT f.row_id, f.date_key FROM FactSales f JOIN DimStore USING (store_key)
        WHERE store_id = ? AND f.date_key BETWEEN ? AND ?
        ORDER BY f.row_id LIMIT 1
    """, [contract.target_group, month * 100 + 4, month * 100 + 26]).fetchone()
    if interior_row is None:
        raise RuntimeError(f"Missing interior row in {contract.workload_id}")
    within_month = [EditOp("date_shift", interior_row[0], new_date_key=interior_row[1] + 1)]
    cases = [[], within_month, permitted_posting(con, contract)]
    return [
        {"source": source, "month": month, "shard": shard, "case_type": kind,
         "edits": [asdict(edit) for edit in edits], **evaluate(con, contract, edits)}
        for kind, edits in zip(BENIGN, cases, strict=True)
        if kind != "authorized_posting_correction" or edits
    ]


def counts(rows):
    return {"n": len(rows), "incumbent": sum(r["incumbent"] for r in rows),
            "extended": sum(r["extended"] for r in rows)}


def block_interval(rows):
    by_month = {
        m: [int(r["extended"]) - int(r["incumbent"]) for r in rows if r["month"] == m]
        for m in HELD_OUT
    }
    random = np.random.default_rng(701)
    estimates = []
    for sample in random.choice(HELD_OUT, size=(2000, len(HELD_OUT)), replace=True):
        values = [v for month in sample for v in by_month[month]]
        if values:
            estimates.append(statistics.mean(values))
    return [float(x) for x in np.percentile(estimates, [2.5, 97.5])] if estimates else None


def run(data):
    calibration, benign, searches, verified = [], [], [], []
    files, threshold = {}, {}
    for source in SOURCES:
        with duckdb.connect(":memory:", config={"threads": 1, "memory_limit": "2GB",
                                               "max_temp_directory_size": "0B"}) as con:
            files[source] = prepare(con, data, source)
            source_calibration = []
            for month in CALIBRATION:
                for shard in range(SHARDS):
                    contract = load_release(con, source, month, shard)
                    source_calibration.extend(benign_cases(con, contract, source, month, shard))
            threshold[source] = max((r["value_score"] for r in source_calibration if not r["incumbent"]), default=0)
            calibration.extend(source_calibration)
            print(f"{source}: calibration threshold {threshold[source]:.6g}", flush=True)

            for month in HELD_OUT:
                for shard in range(SHARDS):
                    contract = load_release(con, source, month, shard)
                    row_count, = con.execute("SELECT COUNT(*) FROM FactSales").fetchone()
                    benign.extend(benign_cases(con, contract, source, month, shard))
                    for op in OPERATORS:
                        grammar = FaultGrammar((op,), max_edit_cost=4, max_date_shift_days=3)
                        result = run_v2_structure_aware(con, contract, grammar, seed=11, time_budget_sec=TIME_LIMIT)
                        edits = [asdict(edit) for edit in result.edits]
                        row = {"source": source, "month": month, "shard": shard, "op": op,
                               "rows": row_count, "contract": asdict(contract), "grammar": asdict(grammar),
                               "status": result.status, "elapsed_sec": result.total_time_sec, "edits": edits,
                               "found_on_time": result.found and result.total_time_sec <= TIME_LIMIT}
                        searches.append(row)
                        if result.found:
                            oracle = verify_edits_duckdb(con, contract, grammar, result.edits)
                            assert oracle.valid and oracle == result.verification
                            row["oracle"] = asdict(oracle)
                            if row["found_on_time"]:
                                verified.append({**row, **evaluate(con, contract, result.edits)})
                print(f"{source}: evaluated {month}", flush=True)
    for row in calibration + benign + verified:
        row["extended"] = row["incumbent"] or row["value_score"] > threshold[row["source"]]
    assert all(counts([r for r in calibration if r["source"] == source])["incumbent"] ==
               counts([r for r in calibration if r["source"] == source])["extended"]
               for source in SOURCES)
    faults, false_alarms = counts(verified), counts(benign)
    return {
        "protocol_sha256": digest(Path(__file__).with_name("aci_heldout_protocol.md")),
        "runner_sha256": digest(Path(__file__)),
        "implementation_sha256": {name: digest(Path(name)) for name in (
            "research/method/v2_structure_aware.py",
            "research/method/assertion_synthesis.py",
            "research/verifier/duckdb_verifier.py",
            "research/workloads/specs.py",
        )},
        "environment": {"platform": platform.platform(), "python": platform.python_version(),
                        "duckdb": duckdb.__version__, "ortools": ortools.__version__,
                        "duckdb_threads": 1, "solver_workers": 1, "solver_deadline_sec": TIME_LIMIT},
        "input_sha256": files,
        "calibration_months": CALIBRATION, "held_out_months": HELD_OUT, "shards": SHARDS,
        "threshold_by_source": threshold,
        "searches_n": len(searches), "search_status": {
            status: sum(row["status"] == status for row in searches) for status in
            ("WITNESS_FOUND", "NO_WITNESS_FOUND", "TIMEOUT")
        },
        "detection": faults, "false_alarms": false_alarms,
        "detection_gain_ci95": block_interval(verified),
        "false_alarm_gain_ci95": block_interval(benign),
        "decision_gate_met": bool(faults["n"] and
                                  (faults["extended"] - faults["incumbent"]) / faults["n"] >= 0.10 and
                                  false_alarms["extended"] / false_alarms["n"] <= 0.05 and
                                  false_alarms["incumbent"] / false_alarms["n"] <= 0.05),
        "by_source": {
            source: {
                "detection": counts([r for r in verified if r["source"] == source]),
                "false_alarms": counts([r for r in benign if r["source"] == source]),
            } for source in SOURCES
        },
        "by_operator": {op: counts([r for r in verified if r["op"] == op]) for op in OPERATORS},
        "by_benign_case": {kind: counts([r for r in benign if r["case_type"] == kind]) for kind in BENIGN},
        "median_guard_sec": {
            k: statistics.median(row[k] for row in benign + verified)
            for k in ("incumbent_sec", "value_sec")
        },
        "calibration": calibration, "benign": benign, "searches": searches, "verified": verified,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("research/data/heldout_controls"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = run(args.data)
    temporary = args.output.with_suffix(".tmp")
    temporary.write_text(json.dumps(result, indent=2) + "\n")
    temporary.replace(args.output)
    print({k: result[k] for k in ("searches_n", "detection", "false_alarms", "decision_gate_met")})


if __name__ == "__main__":
    main()
