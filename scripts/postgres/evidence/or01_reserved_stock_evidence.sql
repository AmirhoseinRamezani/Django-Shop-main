-- ============================================================
-- OR-01 / 11.1 Production reserved_stock Evidence
-- Read-only session. No writes possible.
-- ============================================================
BEGIN TRANSACTION READ ONLY;
SET LOCAL statement_timeout = '30s';

-- ------------------------------------------------------------
-- Query 1: Overall summary
-- ------------------------------------------------------------
\echo '===== QUERY 1: OVERALL SUMMARY ====='
WITH active_reservations AS (
    SELECT
        oi.product_id,
        SUM(ir.quantity)::bigint AS active_reserved
    FROM order_inventoryreservation AS ir
    INNER JOIN order_orderitemmodel AS oi
        ON oi.id = ir.order_item_id
    WHERE ir.status = 'RESERVED'
    GROUP BY oi.product_id
),
inventory AS (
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
    COUNT(*) FILTER (WHERE reserved_stock > 0) AS products_with_legacy_reserved_stock,
    COALESCE(MAX(reserved_stock), 0) AS max_reserved_stock,
    COALESCE(SUM(reserved_stock), 0) AS total_reserved_stock,
    COUNT(*) FILTER (WHERE reserved_stock > stock) AS products_legacy_reserved_gt_stock,
    COUNT(*) FILTER (WHERE active_reserved > 0) AS products_with_active_reservations,
    COALESCE(MAX(active_reserved), 0) AS max_active_reserved,
    COALESCE(SUM(active_reserved), 0) AS total_active_reserved,
    COUNT(*) FILTER (WHERE reserved_stock <> active_reserved) AS products_with_legacy_mismatch
FROM inventory;

-- ------------------------------------------------------------
-- Query 2: Mismatch distribution
-- ------------------------------------------------------------
\echo '===== QUERY 2: MISMATCH DISTRIBUTION ====='
WITH active_reservations AS (
    SELECT
        oi.product_id,
        SUM(ir.quantity)::bigint AS active_reserved
    FROM order_inventoryreservation AS ir
    INNER JOIN order_orderitemmodel AS oi
        ON oi.id = ir.order_item_id
    WHERE ir.status = 'RESERVED'
    GROUP BY oi.product_id
),
inventory AS (
    SELECT
        p.id,
        p.stock,
        p.reserved_stock,
        COALESCE(ar.active_reserved, 0)::bigint AS active_reserved
    FROM shop_productmodel AS p
    LEFT JOIN active_reservations AS ar
        ON ar.product_id = p.id
),
classified AS (
    SELECT
        CASE
            WHEN reserved_stock = active_reserved THEN 'MATCH'
            WHEN reserved_stock = 0 AND active_reserved > 0 THEN 'LEGACY_ZERO_ACTIVE_PRESENT'
            WHEN reserved_stock > active_reserved THEN 'LEGACY_AHEAD_OF_RESERVATIONS'
            WHEN reserved_stock < active_reserved THEN 'LEGACY_BEHIND_RESERVATIONS'
            ELSE 'UNCLASSIFIED'
        END AS consistency_status
    FROM inventory
)
SELECT
    consistency_status,
    COUNT(*) AS product_count
FROM classified
GROUP BY consistency_status
ORDER BY consistency_status;

-- ------------------------------------------------------------
-- Query 3: Mismatched product IDs
-- ------------------------------------------------------------
\echo '===== QUERY 3: MISMATCHED PRODUCT IDS ====='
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
    p.id,
    p.stock,
    p.reserved_stock,
    COALESCE(ar.active_reserved, 0) AS active_reserved
FROM shop_productmodel AS p
LEFT JOIN active_reservations AS ar
    ON ar.product_id = p.id
WHERE
    p.reserved_stock <> COALESCE(ar.active_reserved, 0)
    OR p.reserved_stock > p.stock
ORDER BY p.id;

COMMIT;