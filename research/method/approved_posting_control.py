"""Release checks against a trusted posting correction list."""

from __future__ import annotations

from dataclasses import dataclass

import duckdb

from research.workloads.specs import WorkloadSpec


@dataclass(frozen=True)
class PostingApproval:
    release_id: str
    row_id: int
    old_date_key: int
    new_date_key: int


def _summarize(rows):
    totals, edge, flux = {}, {}, {}
    for store, month, sum_value, count, boundary_count in rows:
        key = store, month
        totals[key] = sum_value
        edge[key] = boundary_count / count
        flux[key] = boundary_count
    return totals, edge, {k: n for k, n in flux.items() if n}


def release_signals(con: duckdb.DuckDBPyConnection, wl: WorkloadSpec, *, use_expected: bool) -> list[str]:
    """Evaluate the earlier five guards from states alone, without known edits."""
    reference = "expected_release" if use_expected else "source_release"
    states = []
    for name in (reference, "observed_release"):
        rows = con.execute(f"""
            SELECT store_key, calendar_month, SUM(sales_cents), COUNT(*),
                   COUNT(*) FILTER (WHERE day_of_month <= 3 OR day_of_month >= 28)
            FROM {name} JOIN DimDate USING (date_key)
            WHERE date_key BETWEEN ? AND ?
            GROUP BY store_key, calendar_month
        """, [wl.window_start_date_key, wl.window_end_date_key]).fetchall()
        duplicate_excess, = con.execute(f"""
            SELECT COALESCE(SUM(n-1),0)
            FROM (
                SELECT COUNT(*) AS n FROM {name}
                WHERE date_key BETWEEN ? AND ?
                GROUP BY store_key, date_key, product_key, sales_cents, quantity
                HAVING COUNT(*) > 1
            )
        """, [wl.window_start_date_key, wl.window_end_date_key]).fetchone()
        states.append((*_summarize(rows), duplicate_excess))

    old, new = states
    old_sums, old_density, old_flux, old_duplicates = old
    new_sums, new_density, new_flux, new_duplicates = new
    old_total = sum(amount for (_, month), amount in old_sums.items() if month == wl.target_month)
    new_total = sum(amount for (_, month), amount in new_sums.items() if month == wl.target_month)
    signals = []
    for key, old_sum in old_sums.items():
        if key[1] != wl.target_month:
            continue
        old_share = old_sum / old_total
        new_share = new_sums.get(key, 0) / new_total if new_total else 0
        if old_share and abs(new_share - old_share) / old_share > 0.025:
            signals.append("store_share")
            break
    for key, density in old_density.items():
        if key[1] == wl.target_month and density and abs(new_density.get(key, 0) - density) / density > 0.10:
            signals.append("boundary_density")
            break
    if new_duplicates > old_duplicates:
        signals.append("replay_dup_spike")
    if old_flux != new_flux:
        signals.append("boundary_count")
    if old_sums != new_sums:
        signals.append("store_month_value")
    return signals


def approved_release_signals(
    con: duckdb.DuckDBPyConnection,
    wl: WorkloadSpec,
    approvals: tuple[PostingApproval, ...],
) -> list[str]:
    """Check an observed release using approval records supplied outside the candidate."""
    con.execute("CREATE TEMP TABLE expected_release AS SELECT * FROM source_release")
    seen = set()
    try:
        for approval in approvals:
            if approval.release_id != wl.workload_id:
                return ["wrong_approval_release"]
            if approval.row_id in seen:
                return ["duplicate_approval"]
            seen.add(approval.row_id)
            match = con.execute("""
                SELECT COUNT(*)
                FROM source_release f
                JOIN DimDate prior ON prior.date_key = f.date_key
                JOIN DimDate next ON next.date_key = ?
                WHERE f.row_id = ? AND f.date_key = ?
                  AND prior.date_key BETWEEN ? AND ? AND next.date_key BETWEEN ? AND ?
                  AND ABS(DATE_DIFF('day', prior.full_date, next.full_date)) = 1
            """, [approval.new_date_key, approval.row_id, approval.old_date_key,
                  wl.window_start_date_key, wl.window_end_date_key,
                  wl.window_start_date_key, wl.window_end_date_key]).fetchone()[0]
            if match != 1:
                return ["invalid_approval_source"]
            con.execute("UPDATE expected_release SET date_key=? WHERE row_id=?",
                        [approval.new_date_key, approval.row_id])
            observed = con.execute("""
                SELECT COUNT(*), COUNT(*) FILTER (
                    WHERE o.date_key = e.date_key AND o.store_key = e.store_key
                      AND o.product_key = e.product_key AND o.sales_cents = e.sales_cents
                      AND o.quantity = e.quantity AND o.store_version_key = e.store_version_key
                )
                FROM observed_release o JOIN expected_release e USING (row_id)
                WHERE o.row_id = ?
            """, [approval.row_id]).fetchone()
            if observed != (1, 1):
                return ["approved_row_mismatch"]
        return release_signals(con, wl, use_expected=True)
    finally:
        con.execute("DROP TABLE expected_release")
