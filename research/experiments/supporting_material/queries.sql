-- Bind the named workload parameters in DuckDB before running each query.
-- The boundary-flux check uses the clean and candidate schemas.

-- Monthly Store Revenue KPI Q(D)
SELECT s.store_id AS grp, SUM(f.sales_cents) AS kpi
FROM FactSales f
JOIN DimStore s ON f.store_key = s.store_key
JOIN DimDate  d ON f.date_key  = d.date_key
WHERE d.calendar_month = :target_month
GROUP BY s.store_id;

-- Window Global Reconciliation H(D)
SELECT SUM(sales_cents) AS total_rev, COUNT(*) AS row_cnt
FROM FactSales
WHERE date_key BETWEEN :d_start AND :d_end;

-- 1. HAVING-Filtered Store Revenue
SELECT s.store_id AS grp, SUM(f.sales_cents) AS val
FROM FactSales f JOIN DimStore s ON f.store_key = s.store_key
JOIN DimDate d ON f.date_key = d.date_key
WHERE d.calendar_month = :target_month
GROUP BY s.store_id HAVING COUNT(*) >= :having_min_cnt;

-- 2. Two-Month Rolling Store Revenue (window base; BI rule evaluates pairwise RANK() ordering externally)
SELECT s.store_id AS grp, SUM(f.sales_cents) AS val
FROM FactSales f JOIN DimStore s ON f.store_key = s.store_key
JOIN DimDate d ON f.date_key = d.date_key
WHERE d.calendar_month IN (:prev_month, :target_month)
GROUP BY s.store_id;

-- 3. SCD Type-2 Version Tier Revenue (with per-store SUM/COUNT preserved in H)
SELECT scd.tier AS grp, SUM(f.sales_cents) AS val
FROM FactSales f JOIN DimStoreSCD2 scd ON f.store_version_key = scd.version_key
JOIN DimDate d ON f.date_key = d.date_key
WHERE d.calendar_month = :target_month
GROUP BY scd.tier;

-- 4. Rule 4: Cross-Month Boundary-Flux Conservation Audit
WITH ref_edge AS (
  SELECT f.store_key, d.calendar_month, COUNT(*) AS cnt
  FROM main.FactSales f JOIN main.DimDate d ON f.date_key = d.date_key
  WHERE (d.day_of_month <= 3 OR d.day_of_month >= 28)
    AND f.date_key BETWEEN :d_start AND :d_end GROUP BY 1, 2
), cur_edge AS (
  SELECT f.store_key, d.calendar_month, COUNT(*) AS cnt
  FROM cand.FactSales f JOIN main.DimDate d ON f.date_key = d.date_key
  WHERE (d.day_of_month <= 3 OR d.day_of_month >= 28)
    AND f.date_key BETWEEN :d_start AND :d_end GROUP BY 1, 2
)
SELECT COUNT(*) AS flux_violations
FROM ref_edge r FULL OUTER JOIN cur_edge c
  ON r.store_key = c.store_key AND r.calendar_month = c.calendar_month
WHERE COALESCE(r.cnt, 0) <> COALESCE(c.cnt, 0);
