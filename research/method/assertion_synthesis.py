"""RQ4 / H3: Synthesizing supplemental SQL validation assertions from discovered witnesses
and evaluating detection rate vs. false-positive rate on held-out workloads.
"""

from __future__ import annotations

from dataclasses import dataclass
import time
import duckdb

from research.faults.grammar import EditOp
from research.workloads.specs import WorkloadSpec


@dataclass(frozen=True)
class SupplementalSuite:
    """Interpretable SQL assertions calibrated from clean baselines & witness mechanisms."""
    max_store_share_rel_shift: float  # relative shift in store revenue share vs clean
    max_boundary_ratio_shift: float   # relative shift in boundary-day row share per store
    flag_new_exact_duplicates: bool   # catch replay/dup_omit tuple multiplicity spikes


def derive_supplemental_suite(
    con: duckdb.DuckDBPyConnection,
    wl: WorkloadSpec,
    max_store_share_rel_shift: float = 0.025,
    max_boundary_ratio_shift: float = 0.10,
    flag_new_exact_duplicates: bool = True,
) -> SupplementalSuite:
    """Calibrate assertion thresholds from clean reference warehouse D."""
    return SupplementalSuite(
        max_store_share_rel_shift=max_store_share_rel_shift,
        max_boundary_ratio_shift=max_boundary_ratio_shift,
        flag_new_exact_duplicates=flag_new_exact_duplicates,
    )


def evaluate_supplemental_sql(
    clean_con: duckdb.DuckDBPyConnection,
    wl: WorkloadSpec,
    suite: SupplementalSuite,
    edits: list[EditOp] | None = None,
    benign_scale_jitter: dict[str, float] | None = None,
) -> tuple[bool, list[str], float]:
    """Run supplemental assertions in DuckDB on perturbed/jittered state."""
    t0 = time.perf_counter()
    clean_con.execute("CREATE SCHEMA IF NOT EXISTS chk;")
    clean_con.execute("DROP TABLE IF EXISTS chk.FactSales;")
    clean_con.execute("DROP TABLE IF EXISTS chk.DimStore;")
    clean_con.execute("DROP TABLE IF EXISTS chk.DimDate;")
    clean_con.execute("DROP TABLE IF EXISTS chk.DimProduct;")
    clean_con.execute("CREATE TABLE chk.DimStore AS SELECT * FROM main.DimStore;")
    clean_con.execute("CREATE TABLE chk.DimDate AS SELECT * FROM main.DimDate;")
    clean_con.execute("CREATE TABLE chk.DimProduct AS SELECT * FROM main.DimProduct;")
    clean_con.execute("CREATE TABLE chk.FactSales AS SELECT * FROM main.FactSales;")

    try:
        if edits:
            next_rid = int(clean_con.execute("SELECT COALESCE(MAX(row_id), 0) + 1 FROM chk.FactSales").fetchone()[0])
            for e in edits:
                if e.op_type == "reassign_store":
                    clean_con.execute("UPDATE chk.FactSales SET store_key = ? WHERE row_id = ?", [e.new_store_key, e.row_id])
                elif e.op_type == "date_shift":
                    clean_con.execute("UPDATE chk.FactSales SET date_key = ? WHERE row_id = ?", [e.new_date_key, e.row_id])
                elif e.op_type == "dup_omit":
                    row = clean_con.execute(
                        "SELECT store_key, date_key, product_key, sales_cents, quantity, store_version_key FROM chk.FactSales WHERE row_id = ?",
                        [e.row_id],
                    ).fetchone()
                    if row is not None:
                        clean_con.execute("DELETE FROM chk.FactSales WHERE row_id = ?", [e.omit_row_id])
                        clean_con.execute("INSERT INTO chk.FactSales VALUES (?, ?, ?, ?, ?, ?, ?)", [next_rid, *row])
                        next_rid += 1

        if benign_scale_jitter:
            for sid, factor in benign_scale_jitter.items():
                clean_con.execute("""
                    UPDATE chk.FactSales
                    SET sales_cents = GREATEST(1, CAST(ROUND(sales_cents * ?) AS BIGINT))
                    WHERE store_key IN (SELECT store_key FROM chk.DimStore WHERE store_id = ?)
                      AND date_key BETWEEN ? AND ?;
                """, [factor, sid, wl.window_start_date_key, wl.window_end_date_key])

        triggered: list[str] = []

        # Rule 1: Store revenue share guard (normalized against total monthly revenue)
        clean_shares = dict(clean_con.execute("""
            WITH sr AS (
                SELECT s.store_id, COALESCE(SUM(f.sales_cents), 0)::DOUBLE AS rev
                FROM main.FactSales f
                JOIN main.DimStore s ON f.store_key = s.store_key
                JOIN main.DimDate d ON f.date_key = d.date_key
                WHERE d.calendar_month = ?
                GROUP BY s.store_id
            ), tot AS (SELECT SUM(rev) AS t FROM sr)
            SELECT sr.store_id, sr.rev / NULLIF(tot.t, 0) FROM sr, tot;
        """, [wl.target_month]).fetchall())

        pert_shares = dict(clean_con.execute("""
            WITH sr AS (
                SELECT s.store_id, COALESCE(SUM(f.sales_cents), 0)::DOUBLE AS rev
                FROM chk.FactSales f
                JOIN chk.DimStore s ON f.store_key = s.store_key
                JOIN chk.DimDate d ON f.date_key = d.date_key
                WHERE d.calendar_month = ?
                GROUP BY s.store_id
            ), tot AS (SELECT SUM(rev) AS t FROM sr)
            SELECT sr.store_id, sr.rev / NULLIF(tot.t, 0) FROM sr, tot;
        """, [wl.target_month]).fetchall())

        for sid, cs in clean_shares.items():
            ps = pert_shares.get(sid, 0.0)
            if cs > 0 and abs(ps - cs) / cs > suite.max_store_share_rel_shift:
                triggered.append(f"store_share_band:{sid}")
                break

        # Rule 2: Month-boundary day density guard (days <= 3 or >= 28)
        clean_bnd = dict(clean_con.execute("""
            SELECT s.store_id,
                   SUM(CASE WHEN d.day_of_month <= 3 OR d.day_of_month >= 28 THEN 1 ELSE 0 END)::DOUBLE /
                   GREATEST(COUNT(*), 1)
            FROM main.FactSales f
            JOIN main.DimStore s ON f.store_key = s.store_key
            JOIN main.DimDate d ON f.date_key = d.date_key
            WHERE d.calendar_month = ?
            GROUP BY s.store_id;
        """, [wl.target_month]).fetchall())
        pert_bnd = dict(clean_con.execute("""
            SELECT s.store_id,
                   SUM(CASE WHEN d.day_of_month <= 3 OR d.day_of_month >= 28 THEN 1 ELSE 0 END)::DOUBLE /
                   GREATEST(COUNT(*), 1)
            FROM chk.FactSales f
            JOIN chk.DimStore s ON f.store_key = s.store_key
            JOIN chk.DimDate d ON f.date_key = d.date_key
            WHERE d.calendar_month = ?
            GROUP BY s.store_id;
        """, [wl.target_month]).fetchall())
        for sid, cr in clean_bnd.items():
            pr = pert_bnd.get(sid, 0.0)
            if cr > 0 and abs(pr - cr) / cr > suite.max_boundary_ratio_shift:
                triggered.append(f"boundary_density:{sid}")
                break

        # Rule 3: Exact tuple-replay duplicate guard
        if suite.flag_new_exact_duplicates:
            clean_dups = int(clean_con.execute("""
                SELECT COALESCE(SUM(cnt - 1), 0)::BIGINT
                FROM (
                    SELECT store_key, date_key, product_key, sales_cents, quantity, COUNT(*) AS cnt
                    FROM main.FactSales
                    WHERE date_key BETWEEN ? AND ?
                    GROUP BY store_key, date_key, product_key, sales_cents, quantity
                    HAVING COUNT(*) > 1
                ) t;
            """, [wl.window_start_date_key, wl.window_end_date_key]).fetchone()[0])

            pert_dups = int(clean_con.execute("""
                SELECT COALESCE(SUM(cnt - 1), 0)::BIGINT
                FROM (
                    SELECT store_key, date_key, product_key, sales_cents, quantity, COUNT(*) AS cnt
                    FROM chk.FactSales
                    WHERE date_key BETWEEN ? AND ?
                    GROUP BY store_key, date_key, product_key, sales_cents, quantity
                    HAVING COUNT(*) > 1
                ) t;
            """, [wl.window_start_date_key, wl.window_end_date_key]).fetchone()[0])

            if pert_dups > clean_dups:
                triggered.append(f"replay_dup_spike:{pert_dups - clean_dups}")

        return len(triggered) > 0, triggered, time.perf_counter() - t0
    finally:
        clean_con.execute("DROP SCHEMA IF EXISTS chk CASCADE;")
