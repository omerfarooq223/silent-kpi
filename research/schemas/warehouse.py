"""Clean star-schema warehouse builders (TPC-DS, TPC-H, and small exact grids)."""

from __future__ import annotations

from dataclasses import dataclass
import duckdb


@dataclass(frozen=True)
class WarehouseSpec:
    benchmark: str  # "tpcds", "tpch", or "synthetic"
    scale_factor: float = 0.01
    seed: int = 42
    max_fact_rows: int | None = None


def build_clean_warehouse(spec: WarehouseSpec) -> duckdb.DuckDBPyConnection:
    """Create an in-memory DuckDB connection populated with a clean star schema.

    Canonical tables:
      - DimStore(store_key INTEGER PRIMARY KEY, store_id VARCHAR, region VARCHAR)
      - DimDate(date_key INTEGER PRIMARY KEY, full_date DATE, calendar_month INTEGER, day_of_month INTEGER)
      - DimProduct(product_key INTEGER PRIMARY KEY, product_id VARCHAR, category VARCHAR)
      - FactSales(row_id BIGINT PRIMARY KEY, store_key INTEGER, date_key INTEGER,
                  product_key INTEGER, sales_cents BIGINT, quantity INTEGER)
    """
    con = duckdb.connect(":memory:")
    con.execute("SET threads=4;")

    if spec.benchmark == "tpcds":
        _populate_from_tpcds(con, spec)
    elif spec.benchmark == "tpch":
        _populate_from_tpch(con, spec)
    elif spec.benchmark == "olist":
        _populate_from_olist(con, spec)
    elif spec.benchmark == "uci_retail":
        _populate_from_uci_retail(con, spec)
    elif spec.benchmark == "nyc_tlc":
        _populate_from_nyc_tlc(con, spec)
    elif spec.benchmark == "uk_land_registry":
        _populate_from_uk_land_registry(con, spec)
    elif spec.benchmark == "synthetic":
        _populate_synthetic_small(con, spec)
    else:
        raise ValueError(f"Unsupported benchmark: {spec.benchmark}")

    _attach_scd2_dimension(con)
    return con


def _attach_scd2_dimension(con: duckdb.DuckDBPyConnection) -> None:
    """Attach DimStoreSCD2 and FactSales.store_version_key for SCD Type 2 workloads."""
    stores = con.execute("SELECT store_key, store_id, region FROM DimStore ORDER BY store_key").fetchall()
    mid_dk_row = con.execute("SELECT MEDIAN(date_key)::INTEGER FROM FactSales").fetchone()
    mid_dk = int(mid_dk_row[0]) if mid_dk_row and mid_dk_row[0] is not None else 20250131

    con.execute("""
        CREATE TABLE DimStoreSCD2(
            version_key INTEGER PRIMARY KEY,
            store_key INTEGER,
            store_id VARCHAR,
            region VARCHAR,
            tier VARCHAR,
            effective_from INTEGER,
            effective_to INTEGER,
            is_current BOOLEAN
        );
    """)

    vkey = 1
    for idx, (sk, sid, reg) in enumerate(stores):
        if idx % 2 == 0:
            # Multi-version store: transitions from Standard -> Flagship at mid_dk
            con.execute(
                "INSERT INTO DimStoreSCD2 VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [vkey, int(sk), str(sid), str(reg), "Standard", 0, mid_dk, False],
            )
            vkey += 1
            con.execute(
                "INSERT INTO DimStoreSCD2 VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [vkey, int(sk), str(sid), str(reg), "Flagship", mid_dk + 1, 99999999, True],
            )
            vkey += 1
        else:
            con.execute(
                "INSERT INTO DimStoreSCD2 VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [vkey, int(sk), str(sid), str(reg), "Standard", 0, 99999999, True],
            )
            vkey += 1

    con.execute("""
        ALTER TABLE FactSales ADD COLUMN store_version_key INTEGER;
        UPDATE FactSales AS f
        SET store_version_key = (
            SELECT scd.version_key
            FROM DimStoreSCD2 scd
            WHERE scd.store_key = f.store_key
              AND f.date_key BETWEEN scd.effective_from AND scd.effective_to
            LIMIT 1
        );
    """)


def _populate_from_tpcds(con: duckdb.DuckDBPyConnection, spec: WarehouseSpec) -> None:
    con.execute("INSTALL tpcds; LOAD tpcds;")
    sf = max(1.0, float(spec.scale_factor)) if spec.scale_factor == 0.01 else float(spec.scale_factor)
    # Note: TPC-DS dsdgen emits only 1 store for sf < 1.0; use sf >= 1.0 and slice by date/rows when needed.
    con.execute(f"CALL dsdgen(sf={spec.scale_factor});")

    con.execute("""
        CREATE TABLE DimStore AS
        SELECT DISTINCT
            s_store_sk AS store_key,
            s_store_id AS store_id,
            COALESCE(s_state, 'UNK') AS region
        FROM store
        WHERE s_store_sk IS NOT NULL;
    """)

    con.execute("""
        CREATE TABLE DimDate AS
        SELECT DISTINCT
            d_date_sk AS date_key,
            d_date AS full_date,
            (d_year * 100 + d_moy) AS calendar_month,
            d_dom AS day_of_month
        FROM date_dim
        WHERE d_date_sk IS NOT NULL;
    """)

    con.execute("""
        CREATE TABLE DimProduct AS
        SELECT DISTINCT
            i_item_sk AS product_key,
            i_item_id AS product_id,
            COALESCE(i_category, 'Misc') AS category
        FROM item
        WHERE i_item_sk IS NOT NULL;
    """)

    # Slice 2 consecutive peak months deterministically so month boundaries & both months stay populated
    if spec.max_fact_rows:
        con.execute(f"""
            CREATE TABLE FactSales AS
            WITH month_counts AS (
                SELECT d.calendar_month, COUNT(*) AS cnt
                FROM store_sales ss
                JOIN DimDate d ON ss.ss_sold_date_sk = d.date_key
                GROUP BY d.calendar_month
                HAVING COUNT(*) >= 1000
            ),
            month_pairs AS (
                SELECT m1.calendar_month AS m1, m2.calendar_month AS m2, (m1.cnt + m2.cnt) AS total_cnt
                FROM month_counts m1
                JOIN month_counts m2
                  ON m2.calendar_month = CASE WHEN (m1.calendar_month % 100) = 12 THEN (m1.calendar_month // 100 + 1) * 100 + 1 ELSE m1.calendar_month + 1 END
                ORDER BY total_cnt DESC
                LIMIT 1
            ),
            sampled AS (
                SELECT
                    ss.ss_store_sk AS store_key,
                    ss.ss_sold_date_sk AS date_key,
                    ss.ss_item_sk AS product_key,
                    CAST(ROUND(ss.ss_net_paid * 100) AS BIGINT) AS sales_cents,
                    COALESCE(ss.ss_quantity, 1) AS quantity,
                    ss.ss_ticket_number AS ticket_no
                FROM store_sales ss
                JOIN DimStore s ON ss.ss_store_sk = s.store_key
                JOIN DimDate d ON ss.ss_sold_date_sk = d.date_key
                JOIN DimProduct p ON ss.ss_item_sk = p.product_key
                CROSS JOIN month_pairs mp
                WHERE d.calendar_month IN (mp.m1, mp.m2)
                  AND ss.ss_net_paid IS NOT NULL
                  AND ss.ss_net_paid > 0
                  AND ss.ss_quantity IS NOT NULL
                  AND ss.ss_quantity > 0
                ORDER BY HASH(ss.ss_ticket_number, ss.ss_item_sk, ss.ss_sold_date_sk, {int(spec.seed)})
                LIMIT {int(spec.max_fact_rows)}
            )
            SELECT
                ROW_NUMBER() OVER (ORDER BY date_key, product_key, ticket_no) AS row_id,
                store_key, date_key, product_key, sales_cents, quantity
            FROM sampled;
        """)
    else:
        con.execute("""
            CREATE TABLE FactSales AS
            SELECT
                ROW_NUMBER() OVER (ORDER BY ss.ss_sold_date_sk, ss.ss_item_sk, ss.ss_ticket_number) AS row_id,
                ss.ss_store_sk AS store_key,
                ss.ss_sold_date_sk AS date_key,
                ss.ss_item_sk AS product_key,
                CAST(ROUND(ss.ss_net_paid * 100) AS BIGINT) AS sales_cents,
                COALESCE(ss.ss_quantity, 1) AS quantity
            FROM store_sales ss
            JOIN DimStore s ON ss.ss_store_sk = s.store_key
            JOIN DimDate d ON ss.ss_sold_date_sk = d.date_key
            JOIN DimProduct p ON ss.ss_item_sk = p.product_key
            WHERE ss.ss_net_paid IS NOT NULL
              AND ss.ss_net_paid > 0
              AND ss.ss_quantity IS NOT NULL
              AND ss.ss_quantity > 0;
        """)

    # Drop raw TPC-DS staging tables to keep RAM minimal
    for tbl in (
        "call_center", "catalog_page", "catalog_returns", "catalog_sales",
        "customer", "customer_address", "customer_demographics", "date_dim",
        "household_demographics", "income_band", "inventory", "item",
        "promotion", "reason", "ship_mode", "store", "store_returns",
        "store_sales", "time_dim", "warehouse", "web_page", "web_returns",
        "web_sales", "web_site",
    ):
        con.execute(f"DROP TABLE IF EXISTS {tbl};")


def _populate_from_tpch(con: duckdb.DuckDBPyConnection, spec: WarehouseSpec) -> None:
    con.execute("INSTALL tpch; LOAD tpch;")
    con.execute(f"CALL dbgen(sf={spec.scale_factor});")

    # Map TPC-H nations (0..24) to DimStore (25 clean stores across regions)
    con.execute("""
        CREATE TABLE DimStore AS
        SELECT
            n.n_nationkey + 1 AS store_key,
            'STORE_' || LPAD(CAST(n.n_nationkey + 1 AS VARCHAR), 2, '0') AS store_id,
            r.r_name AS region
        FROM nation n
        JOIN region r ON n.n_regionkey = r.r_regionkey;
    """)

    con.execute("""
        CREATE TABLE DimDate AS
        SELECT
            CAST(STRFTIME(d_val, '%Y%m%d') AS INTEGER) AS date_key,
            d_val AS full_date,
            CAST(STRFTIME(d_val, '%Y%m') AS INTEGER) AS calendar_month,
            EXTRACT(DAY FROM d_val)::INTEGER AS day_of_month
        FROM (
            SELECT DISTINCT o_orderdate AS d_val FROM orders
        ) t;
    """)

    con.execute("""
        CREATE TABLE DimProduct AS
        SELECT
            p_partkey AS product_key,
            'PART_' || CAST(p_partkey AS VARCHAR) AS product_id,
            p_type AS category
        FROM part;
    """)

    if spec.max_fact_rows:
        con.execute(f"""
            CREATE TABLE FactSales AS
            WITH month_counts AS (
                SELECT CAST(STRFTIME(o.o_orderdate, '%Y%m') AS INTEGER) AS cm, COUNT(*) AS cnt
                FROM lineitem l
                JOIN orders o ON l.l_orderkey = o.o_orderkey
                GROUP BY cm
                HAVING COUNT(*) >= 200
            ),
            month_pairs AS (
                SELECT m1.cm AS m1, m2.cm AS m2, (m1.cnt + m2.cnt) AS total_cnt
                FROM month_counts m1
                JOIN month_counts m2
                  ON m2.cm = CASE WHEN (m1.cm % 100) = 12 THEN (m1.cm // 100 + 1) * 100 + 1 ELSE m1.cm + 1 END
                ORDER BY total_cnt DESC
                LIMIT 1
            ),
            sampled AS (
                SELECT
                    (c.c_nationkey + 1) AS store_key,
                    CAST(STRFTIME(o.o_orderdate, '%Y%m%d') AS INTEGER) AS date_key,
                    l.l_partkey AS product_key,
                    CAST(ROUND(l.l_extendedprice * (1.0 - l.l_discount) * 100) AS BIGINT) AS sales_cents,
                    CAST(l.l_quantity AS INTEGER) AS quantity,
                    l.l_orderkey AS ok,
                    l.l_linenumber AS ln
                FROM lineitem l
                JOIN orders o ON l.l_orderkey = o.o_orderkey
                JOIN customer c ON o.o_custkey = c.c_custkey
                CROSS JOIN month_pairs mp
                WHERE CAST(STRFTIME(o.o_orderdate, '%Y%m') AS INTEGER) IN (mp.m1, mp.m2)
                  AND l.l_extendedprice > 0
                  AND l.l_quantity > 0
                ORDER BY HASH(l.l_orderkey, l.l_linenumber, {int(spec.seed)})
                LIMIT {int(spec.max_fact_rows)}
            )
            SELECT
                ROW_NUMBER() OVER (ORDER BY ok, ln) AS row_id,
                store_key, date_key, product_key, sales_cents, quantity
            FROM sampled;
        """)
    else:
        con.execute("""
            CREATE TABLE FactSales AS
            SELECT
                ROW_NUMBER() OVER (ORDER BY l.l_orderkey, l.l_linenumber) AS row_id,
                (c.c_nationkey + 1) AS store_key,
                CAST(STRFTIME(o.o_orderdate, '%Y%m%d') AS INTEGER) AS date_key,
                l.l_partkey AS product_key,
                CAST(ROUND(l.l_extendedprice * (1.0 - l.l_discount) * 100) AS BIGINT) AS sales_cents,
                CAST(l.l_quantity AS INTEGER) AS quantity
            FROM lineitem l
            JOIN orders o ON l.l_orderkey = o.o_orderkey
            JOIN customer c ON o.o_custkey = c.c_custkey
            WHERE l.l_extendedprice > 0
              AND l.l_quantity > 0;
        """)

    for tbl in ("lineitem", "orders", "customer", "part", "partsupp", "supplier", "nation", "region"):
        con.execute(f"DROP TABLE IF EXISTS {tbl};")


def _populate_synthetic_small(con: duckdb.DuckDBPyConnection, spec: WarehouseSpec) -> None:
    """Deterministic micro-warehouse for exact V3 verification and unit tests."""
    import random

    rng = random.Random(spec.seed)
    n_stores = 4
    n_products = 4
    n_rows = spec.max_fact_rows or 24

    con.execute("CREATE TABLE DimStore(store_key INTEGER PRIMARY KEY, store_id VARCHAR, region VARCHAR);")
    con.execute("CREATE TABLE DimDate(date_key INTEGER PRIMARY KEY, full_date DATE, calendar_month INTEGER, day_of_month INTEGER);")
    con.execute("CREATE TABLE DimProduct(product_key INTEGER PRIMARY KEY, product_id VARCHAR, category VARCHAR);")
    con.execute("CREATE TABLE FactSales(row_id BIGINT PRIMARY KEY, store_key INTEGER, date_key INTEGER, product_key INTEGER, sales_cents BIGINT, quantity INTEGER);")

    for s in range(1, n_stores + 1):
        con.execute("INSERT INTO DimStore VALUES (?, ?, ?)", [s, f"S{s}", f"R{(s-1)//2 + 1}"])

    dates = [
        (20250129, "2025-01-29", 202501, 29),
        (20250130, "2025-01-30", 202501, 30),
        (20250131, "2025-01-31", 202501, 31),
        (20250201, "2025-02-01", 202502, 1),
        (20250202, "2025-02-02", 202502, 2),
        (20250203, "2025-02-03", 202502, 3),
    ]
    for d in dates:
        con.execute("INSERT INTO DimDate VALUES (?, CAST(? AS DATE), ?, ?)", list(d))

    cats = ["Electronics", "Apparel", "Home", "Grocery"]
    for p in range(1, n_products + 1):
        con.execute("INSERT INTO DimProduct VALUES (?, ?, ?)", [p, f"P{p}", cats[p - 1]])

    for rid in range(1, n_rows + 1):
        sk = ((rid - 1) % n_stores) + 1
        dk = dates[rng.randrange(len(dates))][0]
        pk = ((rid - 1) % n_products) + 1
        amt = rng.choice([1500, 2000, 2500, 3000, 3500, 4000, 5000])
        qty = rng.randint(1, 5)
        con.execute("INSERT INTO FactSales VALUES (?, ?, ?, ?, ?, ?)", [rid, sk, dk, pk, amt, qty])


def _populate_from_olist(con: duckdb.DuckDBPyConnection, spec: WarehouseSpec) -> None:
    """Build canonical star schema from the Olist Brazilian E-Commerce dataset."""
    from pathlib import Path

    data_dir = Path("research/data/olist")
    items_csv = data_dir / "olist_order_items_dataset.csv"
    orders_csv = data_dir / "olist_orders_dataset.csv"
    sellers_csv = data_dir / "olist_sellers_dataset.csv"
    products_csv = data_dir / "olist_products_dataset.csv"
    trans_csv = data_dir / "product_category_name_translation.csv"
    if not items_csv.exists():
        raise FileNotFoundError(f"Olist dataset CSV not found at {items_csv}")

    con.execute(f"""
        CREATE TEMP TABLE _olist_raw AS
        SELECT
            CAST(strftime(CAST(o.order_purchase_timestamp AS TIMESTAMP), '%Y%m%d') AS INTEGER) AS date_key,
            CAST(CAST(o.order_purchase_timestamp AS TIMESTAMP) AS DATE) AS full_date,
            CAST(strftime(CAST(o.order_purchase_timestamp AS TIMESTAMP), '%Y%m') AS INTEGER) AS calendar_month,
            DAY(CAST(o.order_purchase_timestamp AS TIMESTAMP)) AS day_of_month,
            s.seller_state AS store_id,
            CASE
                WHEN s.seller_state IN ('SP', 'RJ', 'MG', 'ES') THEN 'Southeast'
                WHEN s.seller_state IN ('PR', 'SC', 'RS') THEN 'South'
                WHEN s.seller_state IN ('BA', 'PE', 'CE', 'MA', 'RN', 'PB', 'PI', 'SE', 'AL') THEN 'Northeast'
                WHEN s.seller_state IN ('GO', 'DF', 'MT', 'MS') THEN 'CenterWest'
                ELSE 'North'
            END AS region,
            i.product_id,
            COALESCE(t.product_category_name_english, p.product_category_name, 'other') AS category,
            CAST(ROUND(i.price * 100) AS BIGINT) AS sales_cents,
            o.order_id,
            i.order_item_id
        FROM read_csv_auto('{items_csv.as_posix()}') i
        JOIN read_csv_auto('{orders_csv.as_posix()}') o ON i.order_id = o.order_id
        JOIN read_csv_auto('{sellers_csv.as_posix()}') s ON i.seller_id = s.seller_id
        JOIN read_csv_auto('{products_csv.as_posix()}') p ON i.product_id = p.product_id
        LEFT JOIN read_csv_auto('{trans_csv.as_posix()}') t ON p.product_category_name = t.product_category_name
        WHERE o.order_status = 'delivered'
          AND CAST(ROUND(i.price * 100) AS BIGINT) >= 1
          AND o.order_purchase_timestamp IS NOT NULL;
    """)

    con.execute("""
        CREATE TABLE DimStore AS
        SELECT
            ROW_NUMBER() OVER (ORDER BY store_id)::INTEGER AS store_key,
            store_id,
            MIN(region) AS region
        FROM _olist_raw
        GROUP BY store_id;
        ALTER TABLE DimStore ADD PRIMARY KEY (store_key);

        CREATE TABLE DimDate AS
        SELECT DISTINCT
            date_key,
            full_date,
            calendar_month,
            day_of_month
        FROM _olist_raw
        ORDER BY date_key;
        ALTER TABLE DimDate ADD PRIMARY KEY (date_key);

        CREATE TABLE DimProduct AS
        SELECT
            ROW_NUMBER() OVER (ORDER BY product_id)::INTEGER AS product_key,
            product_id,
            MIN(category) AS category
        FROM _olist_raw
        GROUP BY product_id;
        ALTER TABLE DimProduct ADD PRIMARY KEY (product_key);
    """)

    limit_clause = ""
    if spec.max_fact_rows is not None:
        limit_clause = f"ORDER BY r.date_key DESC, r.order_id, r.order_item_id LIMIT {int(spec.max_fact_rows)}"

    con.execute(f"""
        CREATE TABLE FactSales AS
        WITH base AS (
            SELECT
                s.store_key,
                r.date_key,
                p.product_key,
                r.sales_cents,
                1::INTEGER AS quantity,
                r.order_id,
                r.order_item_id
            FROM _olist_raw r
            JOIN DimStore s ON r.store_id = s.store_id
            JOIN DimProduct p ON r.product_id = p.product_id
            {limit_clause}
        )
        SELECT
            ROW_NUMBER() OVER (ORDER BY date_key, order_id, order_item_id) AS row_id,
            store_key,
            date_key,
            product_key,
            sales_cents,
            quantity
        FROM base;
        ALTER TABLE FactSales ADD PRIMARY KEY (row_id);
        DROP TABLE IF EXISTS _olist_raw;
    """)


def _populate_from_uci_retail(con: duckdb.DuckDBPyConnection, spec: WarehouseSpec) -> None:
    """Build canonical star schema from the UCI Online Retail dataset (Chen et al. 2012)."""
    from pathlib import Path

    csv_path = Path("research/data/uci_retail/online-retail-dataset.csv")
    if not csv_path.exists():
        raise FileNotFoundError(f"UCI Online Retail CSV not found at {csv_path}")

    con.execute(f"""
        CREATE TEMP TABLE _uci_raw AS
        SELECT
            CAST(InvoiceNo AS VARCHAR) AS invoice_no,
            CAST(StockCode AS VARCHAR) AS product_id,
            CASE
                WHEN LEFT(UPPER(CAST(StockCode AS VARCHAR)), 1) IN ('1','2','3','4','5','6','7','8','9')
                     THEN 'Dept_' || LEFT(CAST(StockCode AS VARCHAR), 1)
                ELSE 'Specialty'
            END AS category,
            CAST(Country AS VARCHAR) AS store_id,
            CASE
                WHEN Country = 'United Kingdom' THEN 'UK'
                WHEN Country IN ('Germany', 'France', 'Netherlands', 'Belgium', 'Switzerland', 'Austria', 'Luxembourg') THEN 'WestEU'
                WHEN Country IN ('EIRE', 'Norway', 'Sweden', 'Denmark', 'Finland', 'Channel Islands', 'Iceland') THEN 'NorthEU'
                WHEN Country IN ('Spain', 'Portugal', 'Italy', 'Greece', 'Cyprus', 'Malta') THEN 'SouthEU'
                ELSE 'Global'
            END AS region,
            TRY_STRPTIME(CAST(InvoiceDate AS VARCHAR), '%m/%d/%Y %H:%M') AS ts,
            CAST(ROUND(CAST(Quantity AS DOUBLE) * CAST(UnitPrice AS DOUBLE) * 100) AS BIGINT) AS sales_cents,
            CAST(Quantity AS INTEGER) AS quantity
        FROM read_csv_auto('{csv_path.as_posix()}')
        WHERE TRY_STRPTIME(CAST(InvoiceDate AS VARCHAR), '%m/%d/%Y %H:%M') IS NOT NULL
          AND CAST(Quantity AS DOUBLE) > 0
          AND CAST(UnitPrice AS DOUBLE) > 0
          AND CAST(ROUND(CAST(Quantity AS DOUBLE) * CAST(UnitPrice AS DOUBLE) * 100) AS BIGINT) >= 1
          AND Country IS NOT NULL;
    """)

    con.execute("""
        CREATE TABLE DimStore AS
        SELECT
            ROW_NUMBER() OVER (ORDER BY store_id)::INTEGER AS store_key,
            store_id,
            MIN(region) AS region
        FROM _uci_raw
        GROUP BY store_id;
        ALTER TABLE DimStore ADD PRIMARY KEY (store_key);

        CREATE TABLE DimDate AS
        SELECT DISTINCT
            CAST(strftime(ts, '%Y%m%d') AS INTEGER) AS date_key,
            CAST(ts AS DATE) AS full_date,
            CAST(strftime(ts, '%Y%m') AS INTEGER) AS calendar_month,
            DAY(ts) AS day_of_month
        FROM _uci_raw
        ORDER BY date_key;
        ALTER TABLE DimDate ADD PRIMARY KEY (date_key);

        CREATE TABLE DimProduct AS
        SELECT
            ROW_NUMBER() OVER (ORDER BY product_id)::INTEGER AS product_key,
            product_id,
            MIN(category) AS category
        FROM _uci_raw
        GROUP BY product_id;
        ALTER TABLE DimProduct ADD PRIMARY KEY (product_key);
    """)

    limit_clause = ""
    if spec.max_fact_rows is not None:
        limit_clause = f"ORDER BY r.ts DESC, r.invoice_no, r.product_id LIMIT {int(spec.max_fact_rows)}"

    con.execute(f"""
        CREATE TABLE FactSales AS
        WITH base AS (
            SELECT
                s.store_key,
                CAST(strftime(r.ts, '%Y%m%d') AS INTEGER) AS date_key,
                p.product_key,
                r.sales_cents,
                r.quantity,
                r.ts,
                r.invoice_no,
                r.product_id
            FROM _uci_raw r
            JOIN DimStore s ON r.store_id = s.store_id
            JOIN DimProduct p ON r.product_id = p.product_id
            {limit_clause}
        )
        SELECT
            ROW_NUMBER() OVER (ORDER BY date_key, ts, invoice_no, product_id) AS row_id,
            store_key,
            date_key,
            product_key,
            sales_cents,
            quantity
        FROM base;
        ALTER TABLE FactSales ADD PRIMARY KEY (row_id);
        DROP TABLE IF EXISTS _uci_raw;
    """)


def _populate_from_nyc_tlc(con: duckdb.DuckDBPyConnection, spec: WarehouseSpec) -> None:
    """Build canonical star schema from NYC TLC Yellow Taxi financial records (Oct 2025--Jan 2026)."""
    from pathlib import Path

    data_dir = Path("research/data/nyc_tlc")
    zone_csv = data_dir / "taxi_zone_lookup.csv"
    parquets = sorted(data_dir.glob("yellow_tripdata_*.parquet"))
    if not zone_csv.exists() or not parquets:
        raise FileNotFoundError(f"NYC TLC Parquet/lookup files not found in {data_dir}")

    pq_list = "[" + ", ".join(f"'{p.as_posix()}'" for p in parquets) + "]"
    limit_n = int(spec.max_fact_rows) if spec.max_fact_rows is not None else 200_000

    con.execute(f"""
        CREATE TEMP TABLE _nyc_raw AS
        SELECT
            CAST(strftime(t.tpep_pickup_datetime, '%Y%m%d') AS INTEGER) AS date_key,
            CAST(t.tpep_pickup_datetime AS DATE) AS full_date,
            CAST(strftime(t.tpep_pickup_datetime, '%Y%m') AS INTEGER) AS calendar_month,
            DAY(t.tpep_pickup_datetime) AS day_of_month,
            printf('%03d_%s', z.LocationID, LEFT(REGEXP_REPLACE(COALESCE(z.Zone, 'Unk'), '[^A-Za-z0-9]+', '_', 'g'), 28)) AS store_id,
            z.Borough AS region,
            'V' || COALESCE(CAST(t.VendorID AS VARCHAR), '0')
                || '_RC' || COALESCE(CAST(t.RatecodeID AS VARCHAR), '99')
                || '_PT' || COALESCE(CAST(t.payment_type AS VARCHAR), '0') AS product_id,
            'RC' || COALESCE(CAST(t.RatecodeID AS VARCHAR), '99') AS category,
            CAST(ROUND(t.total_amount * 100) AS BIGINT) AS sales_cents,
            GREATEST(1, COALESCE(CAST(t.passenger_count AS INTEGER), 1))::INTEGER AS quantity,
            t.tpep_pickup_datetime AS ts,
            t.PULocationID AS pu_id,
            t.DOLocationID AS do_id
        FROM read_parquet({pq_list}) t
        JOIN read_csv_auto('{zone_csv.as_posix()}') z ON t.PULocationID = z.LocationID
        WHERE t.tpep_pickup_datetime BETWEEN TIMESTAMP '2025-10-01 00:00:00' AND TIMESTAMP '2026-01-31 23:59:59'
          AND t.total_amount > 0
          AND CAST(ROUND(t.total_amount * 100) AS BIGINT) >= 1
          AND z.Borough NOT IN ('Unknown', 'N/A')
        ORDER BY HASH(t.tpep_pickup_datetime, t.PULocationID, t.DOLocationID, CAST(ROUND(t.total_amount * 100) AS BIGINT), {int(spec.seed)})
        LIMIT {limit_n};
    """)

    con.execute("""
        CREATE TABLE DimStore AS
        SELECT
            ROW_NUMBER() OVER (ORDER BY store_id)::INTEGER AS store_key,
            store_id,
            MIN(region) AS region
        FROM _nyc_raw
        GROUP BY store_id;
        ALTER TABLE DimStore ADD PRIMARY KEY (store_key);

        CREATE TABLE DimDate AS
        SELECT DISTINCT
            date_key,
            full_date,
            calendar_month,
            day_of_month
        FROM _nyc_raw
        ORDER BY date_key;
        ALTER TABLE DimDate ADD PRIMARY KEY (date_key);

        CREATE TABLE DimProduct AS
        SELECT
            ROW_NUMBER() OVER (ORDER BY product_id)::INTEGER AS product_key,
            product_id,
            MIN(category) AS category
        FROM _nyc_raw
        GROUP BY product_id;
        ALTER TABLE DimProduct ADD PRIMARY KEY (product_key);

        CREATE TABLE FactSales AS
        SELECT
            ROW_NUMBER() OVER (ORDER BY r.date_key, r.ts, r.pu_id, r.do_id) AS row_id,
            s.store_key,
            r.date_key,
            p.product_key,
            r.sales_cents,
            r.quantity
        FROM _nyc_raw r
        JOIN DimStore s ON r.store_id = s.store_id
        JOIN DimProduct p ON r.product_id = p.product_id;
        ALTER TABLE FactSales ADD PRIMARY KEY (row_id);
        DROP TABLE IF EXISTS _nyc_raw;
    """)


def _populate_from_uk_land_registry(con: duckdb.DuckDBPyConnection, spec: WarehouseSpec) -> None:
    """Build canonical star schema from UK HM Land Registry Price Paid Data (2025)."""
    from pathlib import Path

    csv_path = Path("research/data/uk_land_registry/pp-2025.csv")
    if not csv_path.exists():
        raise FileNotFoundError(f"UK Land Registry CSV not found at {csv_path}")

    limit_clause = ""
    if spec.max_fact_rows is not None:
        limit_clause = f"ORDER BY r.date_key DESC, r.tx_id LIMIT {int(spec.max_fact_rows)}"

    con.execute(f"""
        CREATE TEMP TABLE _uk_raw AS
        SELECT
            CAST(tx_id AS VARCHAR) AS tx_id,
            CAST(strftime(CAST(transfer_date AS TIMESTAMP), '%Y%m%d') AS INTEGER) AS date_key,
            CAST(CAST(transfer_date AS TIMESTAMP) AS DATE) AS full_date,
            CAST(strftime(CAST(transfer_date AS TIMESTAMP), '%Y%m') AS INTEGER) AS calendar_month,
            DAY(CAST(transfer_date AS TIMESTAMP)) AS day_of_month,
            TRIM(CAST(county AS VARCHAR)) AS store_id,
            CASE
                WHEN TRIM(CAST(county AS VARCHAR)) IN (
                    'GREATER LONDON','SURREY','ESSEX','KENT','HAMPSHIRE','HERTFORDSHIRE',
                    'WEST SUSSEX','EAST SUSSEX','BERKSHIRE','BUCKINGHAMSHIRE','OXFORDSHIRE',
                    'BEDFORDSHIRE','MEDWAY','BRIGHTON AND HOVE','MILTON KEYNES','WINDSOR AND MAIDENHEAD',
                    'WOKINGHAM','READING','SLOUGH','BRACKNELL FOREST','WEST BERKSHIRE','LUTON',
                    'CENTRAL BEDFORDSHIRE','THURROCK','SOUTHEND-ON-SEA','PORTSMOUTH','SOUTHAMPTON','ISLE OF WIGHT'
                ) THEN 'London_SE'
                WHEN TRIM(CAST(county AS VARCHAR)) IN (
                    'WEST MIDLANDS','NOTTINGHAMSHIRE','LEICESTERSHIRE','DERBYSHIRE','STAFFORDSHIRE',
                    'WARWICKSHIRE','NORTHAMPTONSHIRE','LINCOLNSHIRE','CAMBRIDGESHIRE','NORFOLK',
                    'SUFFOLK','WORCESTERSHIRE','SHROPSHIRE','HEREFORDSHIRE','CITY OF DERBY',
                    'CITY OF NOTTINGHAM','LEICESTER','STOKE-ON-TRENT','PETERBOROUGH'
                ) THEN 'Midlands_East'
                WHEN TRIM(CAST(county AS VARCHAR)) IN (
                    'GREATER MANCHESTER','WEST YORKSHIRE','LANCASHIRE','SOUTH YORKSHIRE','MERSEYSIDE',
                    'NORTH YORKSHIRE','TYNE AND WEAR','CHESHIRE EAST','CHESHIRE WEST AND CHESTER',
                    'COUNTY DURHAM','CUMBRIA','EAST RIDING OF YORKSHIRE','NORTHUMBERLAND','YORK'
                ) THEN 'North'
                ELSE 'SouthWest_Wales'
            END AS region,
            COALESCE(prop_type, 'O') || '_' || COALESCE(duration, 'F') || '_' || COALESCE(old_new, 'N') || '_' || COALESCE(ppd_cat, 'A') AS product_id,
            CASE COALESCE(prop_type, 'O')
                WHEN 'D' THEN 'Detached'
                WHEN 'S' THEN 'SemiDetached'
                WHEN 'T' THEN 'Terraced'
                WHEN 'F' THEN 'Flat'
                ELSE 'Other'
            END AS category,
            CAST(price AS BIGINT) AS sales_cents
        FROM read_csv(
            '{csv_path.as_posix()}',
            header=false,
            names=['tx_id','price','transfer_date','postcode','prop_type','old_new','duration',
                   'paon','saon','street','locality','town_city','district','county','ppd_cat','record_status']
        )
        WHERE price >= 1
          AND transfer_date IS NOT NULL
          AND county IS NOT NULL
          AND TRIM(CAST(county AS VARCHAR)) <> '';
    """)

    con.execute("""
        CREATE TABLE DimStore AS
        SELECT
            ROW_NUMBER() OVER (ORDER BY store_id)::INTEGER AS store_key,
            store_id,
            MIN(region) AS region
        FROM _uk_raw
        GROUP BY store_id;
        ALTER TABLE DimStore ADD PRIMARY KEY (store_key);

        CREATE TABLE DimDate AS
        SELECT DISTINCT
            date_key,
            full_date,
            calendar_month,
            day_of_month
        FROM _uk_raw
        ORDER BY date_key;
        ALTER TABLE DimDate ADD PRIMARY KEY (date_key);

        CREATE TABLE DimProduct AS
        SELECT
            ROW_NUMBER() OVER (ORDER BY product_id)::INTEGER AS product_key,
            product_id,
            MIN(category) AS category
        FROM _uk_raw
        GROUP BY product_id;
        ALTER TABLE DimProduct ADD PRIMARY KEY (product_key);
    """)

    con.execute(f"""
        CREATE TABLE FactSales AS
        WITH base AS (
            SELECT
                s.store_key,
                r.date_key,
                p.product_key,
                r.sales_cents,
                1::INTEGER AS quantity,
                r.tx_id
            FROM _uk_raw r
            JOIN DimStore s ON r.store_id = s.store_id
            JOIN DimProduct p ON r.product_id = p.product_id
            {limit_clause}
        )
        SELECT
            ROW_NUMBER() OVER (ORDER BY date_key, tx_id) AS row_id,
            store_key,
            date_key,
            product_key,
            sales_cents,
            quantity
        FROM base;
        ALTER TABLE FactSales ADD PRIMARY KEY (row_id);
        DROP TABLE IF EXISTS _uk_raw;
    """)
