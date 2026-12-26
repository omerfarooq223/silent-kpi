"""Workload definitions: KPI SQL, BI decision rules, reconciliations, and validation suites."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
import duckdb

KpiValue = int | float

DecisionType = Literal["threshold_ge", "pairwise_rank", "period_sign"]
ValidationTier = Literal["schema_only", "schema_balancing", "strong_subgroup"]


def integer_subgroup_bound(clean_value: int, relative_limit: float) -> int:
    """Largest integral KPI delta allowed by the subgroup check."""
    if clean_value == 0:
        return 0
    numerator, denominator = (relative_limit + 1e-9).as_integer_ratio()
    return abs(clean_value) * numerator // denominator


@dataclass(frozen=True)
class WorkloadSpec:
    workload_id: str
    query_template: Literal[
        "store_rev",
        "store_cat_rev",
        "store_cnt",
        "period_delta",
        "store_avg_ticket",
        "having_filtered_rev",
        "window_rolling_rank",
        "scd_tier_rev",
    ]
    decision_type: DecisionType
    target_month: int
    prev_month: int | None = None
    window_start_date_key: int = 0
    window_end_date_key: int = 99999999
    threshold_cents: int | None = None
    target_group: str | None = None
    compare_group: str | None = None
    eta_cents: int = 0
    validation_tier: ValidationTier = "schema_balancing"
    subgroup_max_rel_shift: float = 0.25  # used in strong_subgroup tier
    preserve_category_balance: bool = False
    preserve_store_balance: bool = False  # per-store SUM & COUNT balance (for SCD2 split)
    having_min_cnt: int | None = None
    preserve_store_month_balance: bool = False


def pick_default_months(con: duckdb.DuckDBPyConnection) -> tuple[int, int, int, int]:
    """Pick two consecutive high-density calendar months from DimDate/FactSales."""
    rows = con.execute("""
        SELECT d.calendar_month, COUNT(*) AS n, MIN(d.date_key) AS min_dk, MAX(d.date_key) AS max_dk
        FROM FactSales f
        JOIN DimDate d ON f.date_key = d.date_key
        GROUP BY d.calendar_month
        HAVING COUNT(*) >= 10
        ORDER BY COUNT(*) DESC, d.calendar_month ASC
        LIMIT 10;
    """).fetchall()
    if len(rows) < 2:
        all_m = con.execute("""
            SELECT d.calendar_month, COUNT(*) AS n, MIN(d.date_key), MAX(d.date_key)
            FROM FactSales f JOIN DimDate d ON f.date_key = d.date_key
            GROUP BY d.calendar_month ORDER BY d.calendar_month ASC;
        """).fetchall()
        m1, _, min1, _ = all_m[0]
        m2, _, _, max2 = all_m[-1]
        return int(m1), int(m2), int(min1), int(max2)

    # Find consecutive months with highest combined count
    by_m = {int(r[0]): r for r in rows}
    best_pair = None
    best_cnt = -1
    sorted_m = sorted(by_m.keys())
    for m in sorted_m:
        nxt = m + 1 if (m % 100) < 12 else (m // 100 + 1) * 100 + 1
        if nxt in by_m:
            cnt = by_m[m][1] + by_m[nxt][1]
            if cnt > best_cnt:
                best_cnt = cnt
                best_pair = (m, nxt, int(by_m[m][2]), int(by_m[nxt][3]))
    if best_pair is not None:
        return best_pair
    m1, m2 = sorted_m[0], sorted_m[1]
    return m1, m2, int(min(by_m[m1][2], by_m[m2][2])), int(max(by_m[m1][3], by_m[m2][3]))


def eval_kpi_sql(con: duckdb.DuckDBPyConnection, wl: WorkloadSpec, schema_prefix: str = "") -> dict[str, KpiValue]:
    """Return DuckDB KPI values, preserving integer totals and counts."""
    p = f"{schema_prefix}." if schema_prefix else ""
    if wl.query_template == "store_rev":
        rows = con.execute(f"""
            SELECT s.store_id AS grp, SUM(f.sales_cents) AS val
            FROM {p}FactSales f
            JOIN {p}DimStore s ON f.store_key = s.store_key
            JOIN {p}DimDate d ON f.date_key = d.date_key
            WHERE d.calendar_month = ?
            GROUP BY s.store_id
            ORDER BY s.store_id;
        """, [wl.target_month]).fetchall()
    elif wl.query_template == "store_cat_rev":
        rows = con.execute(f"""
            SELECT s.store_id || '|' || p.category AS grp, SUM(f.sales_cents) AS val
            FROM {p}FactSales f
            JOIN {p}DimStore s ON f.store_key = s.store_key
            JOIN {p}DimDate d ON f.date_key = d.date_key
            JOIN {p}DimProduct p ON f.product_key = p.product_key
            WHERE d.calendar_month = ?
            GROUP BY s.store_id, p.category
            ORDER BY grp;
        """, [wl.target_month]).fetchall()
    elif wl.query_template == "store_cnt":
        rows = con.execute(f"""
            SELECT s.store_id AS grp, COUNT(*) AS val
            FROM {p}FactSales f
            JOIN {p}DimStore s ON f.store_key = s.store_key
            JOIN {p}DimDate d ON f.date_key = d.date_key
            WHERE d.calendar_month = ?
            GROUP BY s.store_id
            ORDER BY s.store_id;
        """, [wl.target_month]).fetchall()
    elif wl.query_template == "period_delta":
        assert wl.prev_month is not None
        rows = con.execute(f"""
            SELECT s.store_id AS grp,
                   COALESCE(SUM(CASE WHEN d.calendar_month = ? THEN f.sales_cents ELSE 0 END), 0)
                   - COALESCE(SUM(CASE WHEN d.calendar_month = ? THEN f.sales_cents ELSE 0 END), 0) AS val
            FROM {p}FactSales f
            JOIN {p}DimStore s ON f.store_key = s.store_key
            JOIN {p}DimDate d ON f.date_key = d.date_key
            WHERE d.calendar_month IN (?, ?)
            GROUP BY s.store_id
            ORDER BY s.store_id;
        """, [wl.target_month, wl.prev_month, wl.prev_month, wl.target_month]).fetchall()
    elif wl.query_template == "store_avg_ticket":
        rows = con.execute(f"""
            SELECT s.store_id AS grp,
                   CAST(SUM(f.sales_cents) AS DOUBLE) / NULLIF(COUNT(*), 0) AS val
            FROM {p}FactSales f
            JOIN {p}DimStore s ON f.store_key = s.store_key
            JOIN {p}DimDate d ON f.date_key = d.date_key
            WHERE d.calendar_month = ?
            GROUP BY s.store_id
            ORDER BY s.store_id;
        """, [wl.target_month]).fetchall()
    elif wl.query_template == "having_filtered_rev":
        min_c = int(wl.having_min_cnt or 1)
        rows = con.execute(f"""
            SELECT s.store_id AS grp, SUM(f.sales_cents) AS val
            FROM {p}FactSales f
            JOIN {p}DimStore s ON f.store_key = s.store_key
            JOIN {p}DimDate d ON f.date_key = d.date_key
            WHERE d.calendar_month = ?
            GROUP BY s.store_id
            HAVING COUNT(*) >= ?
            ORDER BY s.store_id;
        """, [wl.target_month, min_c]).fetchall()
    elif wl.query_template == "window_rolling_rank":
        assert wl.prev_month is not None
        rows = con.execute(f"""
            WITH m_rev AS (
                SELECT s.store_id, d.calendar_month, SUM(f.sales_cents) AS rev
                FROM {p}FactSales f
                JOIN {p}DimStore s ON f.store_key = s.store_key
                JOIN {p}DimDate d ON f.date_key = d.date_key
                WHERE d.calendar_month IN (?, ?)
                GROUP BY s.store_id, d.calendar_month
            ),
            roll AS (
                SELECT store_id, calendar_month,
                       SUM(rev) OVER (
                           PARTITION BY store_id
                           ORDER BY calendar_month
                           ROWS BETWEEN 1 PRECEDING AND CURRENT ROW
                       ) AS rolling_rev
                FROM m_rev
            ),
            ranked AS (
                SELECT store_id,
                       RANK() OVER (ORDER BY rolling_rev DESC) AS rnk,
                       rolling_rev
                FROM roll
                WHERE calendar_month = ?
            )
            SELECT store_id AS grp, rolling_rev AS val
            FROM ranked
            ORDER BY rnk, store_id;
        """, [wl.prev_month, wl.target_month, wl.target_month]).fetchall()
    elif wl.query_template == "scd_tier_rev":
        rows = con.execute(f"""
            SELECT scd.tier AS grp, SUM(f.sales_cents) AS val
            FROM {p}FactSales f
            JOIN {p}DimStoreSCD2 scd ON f.store_version_key = scd.version_key
            JOIN {p}DimDate d ON f.date_key = d.date_key
            WHERE d.calendar_month = ?
            GROUP BY scd.tier
            ORDER BY scd.tier;
        """, [wl.target_month]).fetchall()
    else:
        raise ValueError(f"Unknown template: {wl.query_template}")

    return {str(r[0]): r[1] for r in rows if r[1] is not None}


def eval_decision(kpi: dict[str, KpiValue], wl: WorkloadSpec) -> bool | str:
    """Evaluate the declared BI decision rule f(Q(D))."""
    if wl.decision_type == "threshold_ge":
        assert wl.target_group is not None and wl.threshold_cents is not None
        val = kpi.get(wl.target_group, 0)
        return bool(val >= wl.threshold_cents)
    elif wl.decision_type == "pairwise_rank":
        assert wl.target_group is not None and wl.compare_group is not None
        v1 = kpi.get(wl.target_group, 0)
        v2 = kpi.get(wl.compare_group, 0)
        return bool(v1 > v2)
    elif wl.decision_type == "period_sign":
        assert wl.target_group is not None
        val = kpi.get(wl.target_group, 0)
        return bool(val > 0)
    raise ValueError(f"Unknown decision_type: {wl.decision_type}")


def eval_reconciliation_sql(con: duckdb.DuckDBPyConnection, wl: WorkloadSpec, schema_prefix: str = "") -> dict[str, int]:
    """Execute higher-level reconciliation queries H(D) in DuckDB."""
    p = f"{schema_prefix}." if schema_prefix else ""
    total_sum, total_cnt = con.execute(f"""
        SELECT COALESCE(SUM(f.sales_cents), 0)::BIGINT, COUNT(*)::BIGINT
        FROM {p}FactSales f
        WHERE f.date_key BETWEEN ? AND ?;
    """, [wl.window_start_date_key, wl.window_end_date_key]).fetchone()

    res: dict[str, int] = {
        "global_sum_cents": int(total_sum),
        "global_row_count": int(total_cnt),
    }
    if wl.preserve_category_balance:
        cat_rows = con.execute(f"""
            SELECT pr.category, COALESCE(SUM(f.sales_cents), 0)::BIGINT
            FROM {p}FactSales f
            JOIN {p}DimProduct pr ON f.product_key = pr.product_key
            WHERE f.date_key BETWEEN ? AND ?
            GROUP BY pr.category;
        """, [wl.window_start_date_key, wl.window_end_date_key]).fetchall()
        for cat, s in cat_rows:
            res[f"cat_sum::{cat}"] = int(s)
    if wl.preserve_store_balance:
        st_rows = con.execute(f"""
            SELECT s.store_id, COALESCE(SUM(f.sales_cents), 0)::BIGINT, COUNT(*)::BIGINT
            FROM {p}FactSales f
            JOIN {p}DimStore s ON f.store_key = s.store_key
            WHERE f.date_key BETWEEN ? AND ?
            GROUP BY s.store_id;
        """, [wl.window_start_date_key, wl.window_end_date_key]).fetchall()
        for sid, s, cnt in st_rows:
            res[f"store_sum::{sid}"] = int(s)
            res[f"store_cnt::{sid}"] = int(cnt)
    if wl.preserve_store_month_balance:
        store_month_rows = con.execute(f"""
            SELECT s.store_id, d.calendar_month, SUM(f.sales_cents), COUNT(*)
            FROM {p}FactSales f
            JOIN {p}DimStore s ON f.store_key = s.store_key
            JOIN {p}DimDate d ON f.date_key = d.date_key
            WHERE f.date_key BETWEEN ? AND ?
            GROUP BY s.store_id, d.calendar_month;
        """, [wl.window_start_date_key, wl.window_end_date_key]).fetchall()
        for sid, month, sales, count in store_month_rows:
            res[f"store_month_sum::{month}::{sid}"] = int(sales)
            res[f"store_month_cnt::{month}::{sid}"] = int(count)
    return res
