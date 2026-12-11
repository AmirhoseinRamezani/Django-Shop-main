from __future__ import annotations

import os
from pathlib import Path

import psycopg
from psycopg import sql
import pytest
from django.db import DatabaseError, connection, transaction

from payment.models import PaymentModel
from tests.factories.order import OrderFactory
from tests.factories.payment import PaymentFactory, PaymentAttemptFactory


pytestmark = [
    pytest.mark.django_db,
    pytest.mark.security,
]

RUNTIME_ROLE = os.environ.get("PGDB_RUNTIME_ROLE", "django_runtime")
MIGRATOR_ROLE = "django_migrator"


def _security_runtime_connection():
    """Connect to an isolated PostgreSQL security DB using the runtime secret."""
    settings = connection.settings_dict
    password = os.environ.get("PGDB_RUNTIME_PASSWORD")
    if password is None:
        password_file = os.environ.get("PGDB_RUNTIME_PASSWORD_FILE")
        if not password_file:
            raise RuntimeError(
                "PGDB_RUNTIME_PASSWORD or PGDB_RUNTIME_PASSWORD_FILE "
                "is required for J-03 tests."
            )
        password = Path(password_file).read_text(encoding="utf-8").rstrip("\r\n")

    connection_options = {
        "dbname": os.environ.get(
            "PGDB_SECURITY_TEST_NAME",
            f"security_{os.environ['PGDB_NAME']}",
        ),
        "user": os.environ.get("PGDB_RUNTIME_USER", RUNTIME_ROLE),
        "password": password,
        "host": os.environ.get("PGDB_HOST", settings.get("HOST", "db")),
        "port": int(os.environ.get("PGDB_PORT", settings.get("PORT", 5432))),
        "connect_timeout": 5,
        "application_name": "j03-security-tests",
        "sslmode": os.environ.get("PGDB_SSLMODE", "prefer"),
    }
    sslrootcert = os.environ.get("PGDB_SSLROOTCERT")
    if sslrootcert:
        connection_options["sslrootcert"] = sslrootcert
    return psycopg.connect(**connection_options)


def _assert_security_statement_denied(
    sql,
    params=None,
    *,
    allowed_sqlstates=("42501",),
) -> None:
    # DDL and role changes are transactional in PostgreSQL. Always rollback,
    # including the unexpected-success branch, so the isolated security DB is unchanged.
    with _security_runtime_connection() as conn:
        try:
            conn.execute(sql, params or ())
        except psycopg.Error as exc:
            conn.rollback()
            if exc.sqlstate not in allowed_sqlstates:
                pytest.fail(
                    "Expected a denied privileged statement with SQLSTATE "
                    f"in {allowed_sqlstates}, got {exc.sqlstate}: {sql}"
                )
            return
        conn.rollback()
        pytest.fail(f"Runtime role unexpectedly executed privileged SQL: {sql}")


def _assert_test_statement_denied(sql: str, params=None) -> None:
    with transaction.atomic():
        try:
            with connection.cursor() as cursor:
                cursor.execute(sql, params or [])
        except DatabaseError as exc:
            transaction.set_rollback(True)
            sqlstate = getattr(exc.__cause__, "sqlstate", None)
            if sqlstate != "23514":
                pytest.fail(
                    f"Expected financial trigger check_violation (23514), got {sqlstate}: {sql}"
                )
            return
        transaction.set_rollback(True)
        pytest.fail(f"Runtime role unexpectedly executed protected SQL: {sql}")


def test_connection_uses_restricted_runtime_role():
    with _security_runtime_connection() as conn:
        row = conn.execute(
            """
            SELECT current_user, session_user, current_database(),
                   rol.rolsuper, rol.rolcreatedb, rol.rolcreaterole,
                   rol.rolreplication, rol.rolbypassrls, rol.rolinherit,
                   rol.rolconfig
            FROM pg_roles AS rol
            WHERE rol.rolname = current_user
            """
        ).fetchone()

    assert row is not None
    current_user, session_user, _, *role_state = row
    flags, role_config = role_state[:-1], role_state[-1]
    assert current_user == RUNTIME_ROLE
    assert session_user == RUNTIME_ROLE
    assert flags == [False, False, False, False, False, False]
    assert role_config is not None
    assert any(value.startswith("search_path=pg_catalog, public") for value in role_config)


def test_runtime_is_not_member_of_migrator_or_bootstrap_roles():
    with _security_runtime_connection() as conn:
        migrator_member, has_any_membership = conn.execute(
            """
            SELECT pg_has_role(current_user, %s, 'MEMBER'),
                   EXISTS (
                       SELECT 1
                       FROM pg_auth_members membership
                       WHERE membership.member = (SELECT oid FROM pg_roles WHERE rolname = current_user)
                          OR membership.roleid = (SELECT oid FROM pg_roles WHERE rolname = current_user)
                   )
            """,
            (MIGRATOR_ROLE,),
        ).fetchone()

    assert migrator_member is False
    assert has_any_membership is False


def test_runtime_does_not_own_financial_tables_or_have_ddl_privileges():
    financial_tables = (
        "order_ordermodel",
        "payment_paymentmodel",
        "payment_paymentattempt",
        "payment_refund",
    )
    with _security_runtime_connection() as conn:
        rows = conn.execute(
            """
            SELECT c.relname, pg_get_userbyid(c.relowner),
                   has_table_privilege(current_user, c.oid, 'TRUNCATE'),
                   has_table_privilege(current_user, c.oid, 'TRIGGER')
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relname = ANY(%s)
            """,
            (list(financial_tables),),
        ).fetchall()
        schema_create = conn.execute(
            "SELECT has_schema_privilege(current_user, 'public', 'CREATE')"
        ).fetchone()[0]
        database_create = conn.execute(
            "SELECT has_database_privilege(current_user, current_database(), 'CREATE')"
        ).fetchone()[0]
        database_temp = conn.execute(
            "SELECT has_database_privilege(current_user, current_database(), 'TEMP')"
        ).fetchone()[0]
        writable_schemas = conn.execute(
            """
            SELECT n.nspname
            FROM pg_namespace n
            WHERE n.nspname NOT LIKE 'pg_%'
              AND n.nspname <> 'information_schema'
              AND has_schema_privilege(current_user, n.oid, 'CREATE')
            """
        ).fetchall()
        trigger_function_count = conn.execute(
            """
            SELECT count(*)
            FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'public'
              AND p.proname IN (
                  'payment_guard_order_financial_snapshot',
                  'payment_validate_order_financial_snapshot',
                  'payment_guard_immutable_financial_identity'
              )
            """
        ).fetchone()[0]
        trigger_functions = conn.execute(
            """
            SELECT count(*)
            FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'public'
              AND p.proname IN (
                  'payment_guard_order_financial_snapshot',
                  'payment_validate_order_financial_snapshot',
                  'payment_guard_immutable_financial_identity'
              )
              AND (p.prosecdef OR pg_get_userbyid(p.proowner) <> %s)
            """,
            (MIGRATOR_ROLE,),
        ).fetchone()[0]
        financial_trigger_count = conn.execute(
            """
            SELECT count(*)
            FROM pg_trigger t
            JOIN pg_class c ON c.oid = t.tgrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public'
              AND NOT t.tgisinternal
              AND t.tgname IN (
                  'order_financial_snapshot_insert_guard',
                  'order_financial_snapshot_update_guard',
                  'payment_order_financial_snapshot_insert_guard',
                  'payment_immutable_financial_identity_update_guard'
              )
            """
        ).fetchone()[0]
        disabled_triggers = conn.execute(
            """
            SELECT count(*)
            FROM pg_trigger t
            JOIN pg_class c ON c.oid = t.tgrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public'
              AND NOT t.tgisinternal
              AND t.tgname IN (
                  'order_financial_snapshot_insert_guard',
                  'order_financial_snapshot_update_guard',
                  'payment_order_financial_snapshot_insert_guard',
                  'payment_immutable_financial_identity_update_guard'
              )
              AND t.tgenabled <> 'O'
            """
        ).fetchone()[0]

    assert {row[0] for row in rows} == set(financial_tables)
    assert all(owner == MIGRATOR_ROLE for _, owner, _, _ in rows)
    assert all(not can_truncate and not can_trigger for _, _, can_truncate, can_trigger in rows)
    assert schema_create is False
    assert database_create is False
    assert database_temp is False
    assert writable_schemas == []
    assert trigger_function_count == 3
    assert trigger_functions == 0
    assert financial_trigger_count == 4
    assert disabled_triggers == 0



def test_migrator_is_not_an_administrative_role():
    with _security_runtime_connection() as conn:
        row = conn.execute(
            """
            SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication,
                   rolbypassrls, rolinherit
            FROM pg_roles WHERE rolname = %s
            """,
            (MIGRATOR_ROLE,),
        ).fetchone()
    assert row == (False, False, False, False, False, False)



def test_migrator_has_no_role_memberships():
    with _security_runtime_connection() as conn:
        has_membership = conn.execute(
            """
            SELECT EXISTS (
                SELECT 1 FROM pg_auth_members
                WHERE member = (SELECT oid FROM pg_roles WHERE rolname = %s)
                   OR roleid = (SELECT oid FROM pg_roles WHERE rolname = %s)
            )
            """,
            (MIGRATOR_ROLE, MIGRATOR_ROLE),
        ).fetchone()[0]
    assert has_membership is False

def test_runtime_has_only_expected_table_and_sequence_dml_grants():
    with _security_runtime_connection() as conn:
        table_rows = conn.execute(
            """
            SELECT c.relname,
                   has_table_privilege(current_user, c.oid, 'SELECT'),
                   has_table_privilege(current_user, c.oid, 'INSERT'),
                   has_table_privilege(current_user, c.oid, 'UPDATE'),
                   has_table_privilege(current_user, c.oid, 'DELETE'),
                   has_table_privilege(current_user, c.oid, 'TRUNCATE'),
                   has_table_privilege(current_user, c.oid, 'REFERENCES'),
                   has_table_privilege(current_user, c.oid, 'TRIGGER')
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public'
              AND c.relname = ANY(%s)
            """,
            (
                [
                    "order_ordermodel",
                    "payment_paymentmodel",
                    "payment_paymentattempt",
                    "payment_refund",
                ],
            ),
        ).fetchall()

        sequence_rows = conn.execute(
            """
            SELECT
                seq.relname,
                pg_get_userbyid(seq.relowner),
                owning_table.relname,
                has_table_privilege(
                    current_user,
                    owning_table.oid,
                    'INSERT'
                ),
                has_sequence_privilege(current_user, seq.oid, 'USAGE'),
                has_sequence_privilege(current_user, seq.oid, 'SELECT'),
                has_sequence_privilege(current_user, seq.oid, 'UPDATE')
            FROM pg_class seq
            JOIN pg_namespace ns
              ON ns.oid = seq.relnamespace
            JOIN pg_depend dependency
              ON dependency.classid = 'pg_class'::regclass
             AND dependency.objid = seq.oid
             AND dependency.refclassid = 'pg_class'::regclass
             AND dependency.deptype IN ('a', 'i')
            JOIN pg_class owning_table
              ON owning_table.oid = dependency.refobjid
            WHERE ns.nspname = 'public'
              AND seq.relkind = 'S'
              AND owning_table.relkind IN ('r', 'p')
              AND NOT EXISTS (
                  SELECT 1
                  FROM pg_depend extension_dependency
                  WHERE extension_dependency.classid = 'pg_class'::regclass
                    AND extension_dependency.objid = seq.oid
                    AND extension_dependency.deptype = 'e'
              )
            """
        ).fetchall()

    # Financial tables must have only SELECT, INSERT and UPDATE.
    assert len(table_rows) == 4

    for (
        _,
        can_select,
        can_insert,
        can_update,
        can_delete,
        can_truncate,
        can_references,
        can_trigger,
    ) in table_rows:
        assert (can_select, can_insert, can_update) == (True, True, True)
        assert not can_delete
        assert not can_truncate
        assert not can_references
        assert not can_trigger

    # Every application sequence must be owned by the migrator.
    assert sequence_rows

    for (
        sequence_name,
        owner,
        owning_table,
        table_can_insert,
        can_use,
        can_select,
        can_update,
    ) in sequence_rows:
        assert owner == MIGRATOR_ROLE, (
            f"{sequence_name} is owned by {owner}, "
            f"expected {MIGRATOR_ROLE}"
        )

        if table_can_insert:
            assert (can_use, can_select, can_update) == (
                True,
                True,
                True,
            ), (
                f"Sequence {sequence_name} for {owning_table} "
                "must have USAGE, SELECT and UPDATE"
            )
        else:
            assert not can_use
            assert not can_select
            assert not can_update, (
                f"Sequence {sequence_name} for {owning_table} "
                "must not be accessible without table INSERT"
            )


def test_framework_tables_receive_narrow_runtime_privileges():
    with _security_runtime_connection() as conn:
        rows = conn.execute(
            """
            SELECT c.relname,
                   has_table_privilege(current_user, c.oid, 'SELECT'),
                   has_table_privilege(current_user, c.oid, 'INSERT'),
                   has_table_privilege(current_user, c.oid, 'UPDATE'),
                   has_table_privilege(current_user, c.oid, 'DELETE'),
                   has_table_privilege(current_user, c.oid, 'TRUNCATE')
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public'
              AND c.relname = ANY(%s)
            """,
            ([
                "django_migrations",
                "django_content_type",
                "auth_permission",
                "django_site",
                "django_admin_log",
                "django_session",
            ],),
        ).fetchall()

    privileges = {row[0]: row[1:] for row in rows}
    for table in ("django_migrations", "django_content_type", "auth_permission", "django_site"):
        assert privileges[table] == (True, False, False, False, False)
    assert privileges["django_admin_log"] == (True, True, False, False, False)
    assert privileges["django_session"] == (True, True, True, True, False)


def test_payment_audit_tables_are_append_only_or_non_deletable():
    with _security_runtime_connection() as conn:
        rows = conn.execute(
            """
            SELECT c.relname,
                   has_table_privilege(current_user, c.oid, 'SELECT'),
                   has_table_privilege(current_user, c.oid, 'INSERT'),
                   has_table_privilege(current_user, c.oid, 'UPDATE'),
                   has_table_privilege(current_user, c.oid, 'DELETE'),
                   has_table_privilege(current_user, c.oid, 'TRUNCATE')
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public'
              AND c.relname = ANY(%s)
            """,
            (["payment_paymentresolution", "payment_gatewaylog"],),
        ).fetchall()

    privileges = {row[0]: row[1:] for row in rows}
    assert privileges["payment_paymentresolution"] == (True, True, True, False, False)
    assert privileges["payment_gatewaylog"] == (True, True, False, False, False)

def test_all_application_objects_are_owned_by_migrator():
    with _security_runtime_connection() as conn:
        public_schema_owner = conn.execute(
            "SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'public'"
        ).fetchone()[0]
        non_migrator_relations = conn.execute(
            """
            SELECT n.nspname, c.relname, c.relkind, pg_get_userbyid(c.relowner)
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public'
              AND c.relkind IN ('r','p','v','m','S','f')
              AND pg_get_userbyid(c.relowner) <> %s
              AND NOT EXISTS (
                  SELECT 1 FROM pg_depend d
                  WHERE d.classid = 'pg_class'::regclass
                    AND d.objid = c.oid AND d.deptype = 'e'
              )
            """,
            (MIGRATOR_ROLE,),
        ).fetchall()
        non_migrator_routines = conn.execute(
            """
            SELECT n.nspname, p.proname, pg_get_userbyid(p.proowner)
            FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'public'
              AND pg_get_userbyid(p.proowner) <> %s
              AND NOT EXISTS (
                  SELECT 1 FROM pg_depend d
                  WHERE d.classid = 'pg_proc'::regclass
                    AND d.objid = p.oid AND d.deptype = 'e'
              )
            """,
            (MIGRATOR_ROLE,),
        ).fetchall()
        non_migrator_types = conn.execute(
            """
            SELECT t.typname, pg_get_userbyid(t.typowner)
            FROM pg_type t
            JOIN pg_namespace n ON n.oid = t.typnamespace
            WHERE n.nspname = 'public'
              AND t.typtype IN ('b','c','d','e','r')
              AND pg_get_userbyid(t.typowner) <> %s
              AND NOT EXISTS (
                  SELECT 1 FROM pg_depend d
                  WHERE d.classid = 'pg_type'::regclass
                    AND d.objid = t.oid AND d.deptype = 'e'
              )
            """,
            (MIGRATOR_ROLE,),
        ).fetchall()
        unsafe_routines = conn.execute(
            """
            SELECT p.proname
            FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'public'
              AND (p.prosecdef OR has_function_privilege(current_user, p.oid, 'EXECUTE'))
              AND NOT EXISTS (
                  SELECT 1 FROM pg_depend d
                  WHERE d.classid = 'pg_proc'::regclass
                    AND d.objid = p.oid AND d.deptype = 'e'
              )
            """
        ).fetchall()

    assert public_schema_owner == MIGRATOR_ROLE
    assert non_migrator_relations == []
    assert non_migrator_routines == []
    assert non_migrator_types == []
    assert unsafe_routines == []


def test_migrator_default_privileges_are_fail_closed():
    with _security_runtime_connection() as conn:
        runtime_default_privileges = conn.execute(
            """
            SELECT EXISTS (
                SELECT 1
                FROM pg_default_acl acl
                CROSS JOIN LATERAL aclexplode(acl.defaclacl) privilege
                JOIN pg_roles owner_role
                  ON owner_role.oid = acl.defaclrole
                WHERE owner_role.rolname = %s
                  AND privilege.grantee = (
                      SELECT oid FROM pg_roles WHERE rolname = %s
                  )
                  AND acl.defaclobjtype IN ('r', 'S', 'f')
            )
            """,
            (MIGRATOR_ROLE, RUNTIME_ROLE),
        ).fetchone()[0]

        global_function_acl_present = conn.execute(
            """
            SELECT EXISTS (
                SELECT 1
                FROM pg_default_acl acl
                JOIN pg_roles owner_role
                  ON owner_role.oid = acl.defaclrole
                WHERE owner_role.rolname = %s
                  AND acl.defaclobjtype = 'f'
                  AND acl.defaclnamespace = 0
            )
            """,
            (MIGRATOR_ROLE,),
        ).fetchone()[0]

        public_function_execute = conn.execute(
            """
            SELECT EXISTS (
                SELECT 1
                FROM pg_default_acl acl
                CROSS JOIN LATERAL aclexplode(acl.defaclacl) privilege
                JOIN pg_roles owner_role
                  ON owner_role.oid = acl.defaclrole
                WHERE owner_role.rolname = %s
                  AND acl.defaclobjtype = 'f'
                  AND privilege.grantee = 0
                  AND privilege.privilege_type = 'EXECUTE'
            )
            """,
            (MIGRATOR_ROLE,),
        ).fetchone()[0]

    # PostgreSQL may omit per-schema pg_default_acl rows entirely when
    # no non-default privileges exist. Absence is secure, not a failure.
    assert runtime_default_privileges is False
    # Functions grant EXECUTE to PUBLIC by default; the explicit global
    # revoke must therefore be represented in pg_default_acl.
    assert global_function_acl_present is True
    assert public_function_execute is False

def test_runtime_cannot_perform_ddl_or_change_role_membership():
    statements = [
        "CREATE TABLE public.j03_runtime_must_not_create (id integer)",
        "ALTER TABLE payment_paymentmodel ADD COLUMN j03_runtime_must_not_alter integer",
        "DROP TABLE payment_paymentmodel CASCADE",
        "CREATE INDEX j03_runtime_must_not_index ON payment_paymentmodel (id)",
        "ALTER TABLE payment_paymentmodel DISABLE TRIGGER ALL",
        "DROP TRIGGER payment_immutable_financial_identity_update_guard ON payment_paymentmodel",
        "CREATE TRIGGER j03_runtime_must_not_trigger BEFORE UPDATE ON order_ordermodel FOR EACH ROW EXECUTE FUNCTION payment_guard_order_financial_snapshot()",
        "CREATE OR REPLACE FUNCTION public.payment_guard_order_financial_snapshot() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$",
        "ALTER FUNCTION public.payment_guard_order_financial_snapshot() OWNER TO django_runtime",
        "DROP FUNCTION public.payment_guard_order_financial_snapshot() CASCADE",
        "CREATE SCHEMA j03_runtime_must_not_create_schema",
        "ALTER SCHEMA public OWNER TO django_runtime",
        "ALTER TABLE payment_paymentmodel OWNER TO django_runtime",
        "TRUNCATE TABLE payment_paymentmodel",
        "ALTER ROLE django_runtime SUPERUSER",
        "GRANT django_migrator TO django_runtime",
        "CREATE ROLE j03_runtime_must_not_create_role LOGIN",
        "SET ROLE django_migrator",
    ]
    for statement in statements:
        _assert_security_statement_denied(statement)


def test_runtime_can_create_order_payment_and_attempt():
    order = OrderFactory()
    payment = PaymentFactory(order=order)
    attempt = PaymentAttemptFactory(payment=payment)

    assert order.pk is not None
    assert payment.pk is not None
    assert attempt.pk is not None


def test_direct_sql_still_cannot_mutate_financial_snapshots():
    order = OrderFactory()
    _assert_test_statement_denied(
        "UPDATE order_ordermodel SET payable_price = payable_price + 1 WHERE id = %s",
        [order.pk],
    )
    payment = PaymentFactory(order=order)

    _assert_test_statement_denied(
        "UPDATE order_ordermodel SET coupon_code = %s WHERE id = %s",
        ["J03-TAMPER", order.pk],
    )
    _assert_test_statement_denied(
        "UPDATE payment_paymentmodel SET amount = amount + 1 WHERE id = %s",
        [payment.pk],
    )


def test_direct_sql_cannot_insert_payment_with_inconsistent_order_amount():
    order = OrderFactory()
    with pytest.raises(DatabaseError) as error:
        with transaction.atomic():
            PaymentModel.objects.create(
                order=order,
                amount=order.payable_price + 1,
                currency="IRR",
                gateway="zarinpal",
            )
    assert getattr(error.value.__cause__, "sqlstate", None) == "23514"


def test_runtime_cannot_change_sequence_ownership():
    with _security_runtime_connection() as conn:
        sequence_name = conn.execute(
            "SELECT pg_get_serial_sequence('order_ordermodel', 'id')"
        ).fetchone()[0]

    assert sequence_name is not None
    qualified_name = sequence_name.split(".")
    if len(qualified_name) == 2:
        schema_name, bare_name = qualified_name
        schema_name = schema_name.strip('"')
        bare_name = bare_name.strip('"')
    else:
        schema_name, bare_name = "public", qualified_name[0].strip('"')

    statement = sql.SQL("ALTER SEQUENCE {}.{} OWNER TO django_runtime").format(
        sql.Identifier(schema_name),
        sql.Identifier(bare_name),
    )
    # PostgreSQL may reject changing ownership of a table-owned sequence
    # with feature_not_supported (0A000) before evaluating role privileges.
    _assert_security_statement_denied(
        statement,
        allowed_sqlstates=("42501", "0A000"),
    )
    drop_statement = sql.SQL("DROP SEQUENCE {}.{} CASCADE").format(
        sql.Identifier(schema_name),
        sql.Identifier(bare_name),
    )
    _assert_security_statement_denied(drop_statement)