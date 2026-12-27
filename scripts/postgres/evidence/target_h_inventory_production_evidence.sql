-- TARGET H / Production Inventory Evidence
--
-- Read-only evidence collection. Run with psql and provide all three
-- variables: expected_database, expected_role, production_confirmation.
-- No application data or schema is modified by this script.

\set ON_ERROR_STOP on

\if :{?expected_database}
\else
    \echo 'ABORT: pass -v expected_database=<exact production database name>'
    \quit 2
\endif

\if :{?expected_role}
\else
    \echo 'ABORT: pass -v expected_role=<exact production login role>'
    \quit 2
\endif

\if :{?production_confirmation}
\else
    \echo 'ABORT: pass -v production_confirmation=PRODUCTION_READ_ONLY'
    \quit 2
\endif

BEGIN TRANSACTION READ ONLY;
SET LOCAL statement_timeout = '30s';

-- Refuse to collect inventory data unless the operator's explicit target
-- matches the actual connection identity.
SELECT
    current_database() = :'expected_database' AS database_matches,
    session_user = :'expected_role' AS login_role_matches,
    :'production_confirmation' = 'PRODUCTION_READ_ONLY' AS confirmation_matches
\gset

\if :database_matches
\else
    \echo 'ABORT: connected database does not match expected_database.'
    ROLLBACK;
    \quit 3
\endif

\if :login_role_matches
\else
    \echo 'ABORT: session_user does not match expected_role.'
    ROLLBACK;
    \quit 3
\endif

\if :confirmation_matches
\else
    \echo 'ABORT: production confirmation token is invalid.'
    ROLLBACK;
    \quit 3
\endif

\echo '===== TARGET H: CONNECTION AND SAFETY CONTEXT ====='
SELECT
    current_database() AS database_name,
    session_user AS login_role,
    current_user AS effective_role,
    inet_server_addr() AS server_address,
    inet_server_port() AS server_port,
    current_setting('server_version') AS server_version,
    current_setting('transaction_isolation') AS transaction_isolation,
    current_setting('transaction_read_only') AS transaction_read_only,
    pg_is_in_recovery() AS is_standby;

\echo '===== TARGET H: REQUIRED TABLE PREFLIGHT ====='
SELECT
    to_regclass('shop_productmodel') IS NOT NULL AS product_table_exists,
    to_regclass('order_orderitemmodel') IS NOT NULL AS order_item_table_exists,
    to_regclass('order_inventoryreservation') IS NOT NULL AS inventory_reservation_table_exists
\gset

\if :product_table_exists
\else
    \echo 'ABORT: shop_productmodel is missing from the active search_path.'
    ROLLBACK;
    \quit 4
\endif

\if :order_item_table_exists
\else
    \echo 'ABORT: order_orderitemmodel is missing from the active search_path.'
    ROLLBACK;
    \quit 4
\endif

\if :inventory_reservation_table_exists
\else
    \echo 'ABORT: order_inventoryreservation is missing from the active search_path.'
    ROLLBACK;
    \quit 4
\endif

\echo '===== QUERY 1: ROW COUNTS ====='
SELECT 'shop_productmodel' AS table_name, COUNT(*)::bigint AS row_count
FROM shop_productmodel
UNION ALL
SELECT 'order_orderitemmodel', COUNT(*)::bigint
FROM order_orderitemmodel
UNION ALL
SELECT 'order_inventoryreservation', COUNT(*)::bigint
FROM order_inventoryreservation
ORDER BY table_name;

\echo '===== QUERY 2: PRODUCT / LEGACY / ACTIVE RESERVATION SUMMARY ====='
WITH active_reservations AS (
    SELECT
        oi.product_id,
        SUM(ir.quantity)::bigint AS active_reserved
    FROM order_inventoryreservation AS ir
    INNER JOIN order_orderitemmodel AS oi
        ON oi.id = ir.order_item_id
    WHERE ir.status = 'RESERVED'
    GROUP BY oi.product_id
), inventory AS (
    SELECT
        p.id,
        p.stock,
        p.reserved_stock,
        COALESCE(ar.active_reserved, 0)::bigint AS active_reserved
    FROM shop_productmodel AS p
    LEFT JOIN active_reservations AS ar
        ON ar.product_id = p.id
)
SELECT
    COUNT(*) AS total_products,
    COUNT(*) FILTER (WHERE stock = 0) AS products_with_zero_stock,
    COUNT(*) FILTER (WHERE reserved_stock > 0) AS products_with_legacy_reserved_stock,
    COALESCE(MAX(reserved_stock), 0) AS max_legacy_reserved_stock,
    COALESCE(SUM(reserved_stock), 0) AS total_legacy_reserved_stock,
    COUNT(*) FILTER (WHERE reserved_stock > stock) AS products_legacy_reserved_gt_stock,
    COUNT(*) FILTER (WHERE active_reserved > 0) AS products_with_active_reservations,
    COALESCE(MAX(active_reserved), 0) AS max_active_reserved,
    COALESCE(SUM(active_reserved), 0) AS total_active_reserved,
    COUNT(*) FILTER (WHERE reserved_stock <> active_reserved) AS products_with_legacy_active_mismatch
FROM inventory;

\echo '===== QUERY 3: LEGACY RESERVED STOCK VS ACTIVE RESERVATION CLASSIFICATION ====='
WITH active_reservations AS (
    SELECT
        oi.product_id,
        SUM(ir.quantity)::bigint AS active_reserved
    FROM order_inventoryreservation AS ir
    INNER JOIN order_orderitemmodel AS oi
        ON oi.id = ir.order_item_id
    WHERE ir.status = 'RESERVED'
    GROUP BY oi.product_id
), inventory AS (
    SELECT
        p.id,
        p.reserved_stock,
        COALESCE(ar.active_reserved, 0)::bigint AS active_reserved
    FROM shop_productmodel AS p
    LEFT JOIN active_reservations AS ar
        ON ar.product_id = p.id
)
SELECT
    CASE
        WHEN reserved_stock = active_reserved THEN 'MATCH'
        WHEN reserved_stock = 0 AND active_reserved > 0 THEN 'LEGACY_ZERO_ACTIVE_PRESENT'
        WHEN reserved_stock > active_reserved THEN 'LEGACY_AHEAD_OF_RESERVATIONS'
        WHEN reserved_stock < active_reserved THEN 'LEGACY_BEHIND_RESERVATIONS'
        ELSE 'UNCLASSIFIED'
    END AS consistency_status,
    COUNT(*) AS product_count
FROM inventory
GROUP BY consistency_status
ORDER BY consistency_status;

\echo '===== QUERY 4: PRODUCTS WITH LEGACY / ACTIVE RESERVATION DIFFERENCES ====='
WITH active_reservations AS (
    SELECT
        oi.product_id,
        SUM(ir.quantity)::bigint AS active_reserved
    FROM order_inventoryreservation AS ir
    INNER JOIN order_orderitemmodel AS oi
        ON oi.id = ir.order_item_id
    WHERE ir.status = 'RESERVED'
    GROUP BY oi.product_id
)
SELECT
    p.id AS product_id,
    p.stock,
    p.reserved_stock AS legacy_reserved_stock,
    COALESCE(ar.active_reserved, 0) AS active_reserved_quantity
FROM shop_productmodel AS p
LEFT JOIN active_reservations AS ar
    ON ar.product_id = p.id
WHERE p.reserved_stock <> COALESCE(ar.active_reserved, 0)
   OR p.reserved_stock > p.stock
ORDER BY p.id;

\echo '===== QUERY 5: INVENTORY RESERVATION STATE COUNTS ====='
SELECT
    status,
    COUNT(*) AS reservation_count,
    COALESCE(SUM(quantity), 0)::bigint AS total_quantity
FROM order_inventoryreservation
GROUP BY status
ORDER BY status;

\echo '===== QUERY 6: RESERVATION / ORDER ITEM QUANTITY MISMATCHES ====='
SELECT
    ir.id AS reservation_id,
    ir.order_item_id,
    oi.product_id,
    ir.status,
    ir.quantity AS reserved_quantity,
    oi.quantity AS order_item_quantity
FROM order_inventoryreservation AS ir
INNER JOIN order_orderitemmodel AS oi
    ON oi.id = ir.order_item_id
WHERE ir.quantity <> oi.quantity
ORDER BY ir.id;

\echo '===== QUERY 7: RESERVATIONS WITH MISSING ORDER ITEM OR PRODUCT ====='
SELECT
    ir.id AS reservation_id,
    ir.order_item_id,
    oi.product_id,
    ir.status,
    ir.quantity
FROM order_inventoryreservation AS ir
LEFT JOIN order_orderitemmodel AS oi
    ON oi.id = ir.order_item_id
LEFT JOIN shop_productmodel AS p
    ON p.id = oi.product_id
WHERE oi.id IS NULL OR p.id IS NULL
ORDER BY ir.id;

\echo '===== QUERY 8: SHOP / ORDER MIGRATION RECORDS ====='
SELECT app, name, applied
FROM django_migrations
WHERE app IN ('shop', 'order')
ORDER BY app, applied, name;

\echo '===== TARGET H: READ-ONLY EVIDENCE COLLECTION COMPLETE ====='
COMMIT;
