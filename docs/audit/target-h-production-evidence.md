# TARGET H — Production Inventory Evidence Runbook

## Purpose

This runbook collects read-only evidence for the production-data portion of
TARGET H, specifically the relationship between:

- `shop_productmodel.stock`;
- legacy `shop_productmodel.reserved_stock`;
- active `order_inventoryreservation` rows (`status = 'RESERVED'`);
- `order_orderitemmodel` quantities and product references.

It does not change application code, schema, inventory, reservations, or
migration state.

## Current evidence boundary

The previously supplied evidence was collected from `django_shop_dev`, where
`shop_productmodel`, `order_orderitemmodel`, and
`order_inventoryreservation` each contained zero rows. That proves only that
the inspected Development database was empty at collection time. It is not
Production evidence and must not be used to close the Production-data gate.

TARGET H remains open for Production evidence until this runbook is executed
against the explicitly identified Production database and the resulting output
is reviewed.

## Safety properties

The script at
`scripts/postgres/evidence/target_h_inventory_production_evidence.sql`:

1. requires an explicit expected database name, login role, and confirmation
   token;
2. starts `BEGIN TRANSACTION READ ONLY` and sets a 30-second statement timeout;
3. aborts before inventory queries if the connected database or login role
   differs from the operator-supplied values;
4. checks that the three required tables are visible on the active `search_path`;
5. performs only `SELECT` statements inside the read-only transaction;
6. commits the read-only transaction after evidence collection.

The script expects the Django tables to be visible through the connection's
`search_path` (normally `public`). It does not change `search_path`.

## Operator preflight

Before execution, independently confirm the Production endpoint and intended
role through the approved deployment/operations configuration. Do not infer
the Production database from a local `.env`, a development Compose service, or
a familiar database name.

Set the connection variables using the approved secret mechanism. Do not put
passwords in command-line arguments or commit them to the repository.

PowerShell example (replace the placeholders only after independently
confirming the Production target):

$env:PGHOST = "<production-host>"
$env:PGPORT = "5432"
$env:PGDATABASE = "<production-database>"
$env:PGUSER = "<read-only-production-role>"
$env:EXPECTED_PRODUCTION_DB = "<exact-production-database>"
$env:EXPECTED_PRODUCTION_ROLE = "<exact-production-login-role>"

psql --no-psqlrc --set ON_ERROR_STOP=1 `
    --username "$env:PGUSER" `
    --dbname "$env:PGDATABASE" `
    --set expected_database="$env:EXPECTED_PRODUCTION_DB" `
    --set expected_role="$env:EXPECTED_PRODUCTION_ROLE" `
    --set production_confirmation=PRODUCTION_READ_ONLY `
    --file .\scripts\postgres\evidence\target_h_inventory_production_evidence.sql `
    --output .\target-h-production-evidence.txt

Use the organization's approved TLS and credential configuration. If the
Production database is not directly reachable from the workstation, run the
same script from the approved administrative environment with equivalent
read-only credentials. Do not weaken network or database access controls to
make the command work.

The script compares `session_user` with `expected_role`; a connection that
uses `SET ROLE` may therefore need an approved login role rather than an
assumed effective role. Both `session_user` and `current_user` are included in
the output for review.

## Evidence to retain and review

Retain the complete output file with its collection timestamp and the
repository commit against which the script was run. Review at least:

- database name, server address/port, server version, login/effective role,
  standby status, and `transaction_read_only`;
- row counts for Product, OrderItem, and InventoryReservation;
- aggregate stock and legacy/active reservation counts;
- legacy-versus-active reservation classification and product-level rows;
- reservation lifecycle counts and quantity totals;
- reservation-to-OrderItem quantity mismatches;
- orphaned reservation references;
- applied `shop` and `order` migration records.

A difference between `reserved_stock` and the sum of active reservations is a
reported diagnostic, not automatically a confirmed defect: `reserved_stock`
is retained as a legacy/conservative guard and is not currently maintained as
the source of truth by the reservation service. Interpret the output against
the accepted Option D semantics and the actual production records. Do not
repair or normalize data as part of evidence collection.

If any required table is missing, the script aborts. Treat that as a schema or
connection-context investigation; do not modify Production to make the script
pass.

## Acceptance boundary

Production evidence can be marked reviewed only after the output is confirmed
to originate from the intended Production database. An empty Development
result, a local test database, or a successful script exit without verified
connection identity is insufficient.

This patch adds evidence collection and its runbook only. It does not change
`Product.stock`, `reserved_stock`, `available_stock`, reservation lifecycle,
InventoryAdjustment, Payment, Refund, migrations, or Production data.
