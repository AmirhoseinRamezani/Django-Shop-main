# J-03 AI Context — Django-Shop-main

## 1. نقش‌ها و مسئولیت‌ها

| نقش | کاربری | رمز در کجا | استفاده در |
|---|---|---|---|
| Bootstrap | DBA | `.env` ریشه: `PG_BOOTSTRAP_PASSWORD` | فقط init script و اسکریپت‌های `scripts/postgres/*.sh` |
| `django_migrator` | مالک schema | `.env` ریشه: `DJANGO_MIGRATOR_PASSWORD` | فقط سرویس `migrate` (پروفایل migration) |
| `django_runtime` | DML | `.env` ریشه: `DJANGO_RUNTIME_PASSWORD` | `backend` و management commands |

## 2. فایل‌های کلیدی

### ریشه
- `.env` — secrets (gitignored)
- `.env.example` — نمونه placeholder
- `docker-compose.yml` — سرویس‌های `db`, `backend`, `migrate`, `smtp4dev`
- `core/pytest.ini` — markerها: `unit`, `service`, `integration`, `performance`, `concurrency`, `e2e`, `slow`, `security`

### init / grants
- `scripts/postgres/init/10-create-application-roles.sh` — init script (فقط روی data directory خالی)
- `scripts/postgres/apply-runtime-grants.sh` — اعمال grants روی DB موجود
- `scripts/postgres/grant-runtime-privileges.sql` — SQL grants
- `scripts/postgres/prepare-test-db.sh` — ساخت `test_<PGDB_NAME>` با TRUNCATE
- `scripts/postgres/prepare-security-db.sh` — ساخت `security_<PGDB_NAME>` بدون TRUNCATE
- `scripts/postgres/verify-roles.sql` — تأیید نهایی
- `scripts/postgres/preflight.sql` — inventory قبل از upgrade

### سناریو B (upgrade موجود)
- `scripts/postgres/capture-ownership.sh` — ثبت ownerهای فعلی
- `scripts/postgres/backup-existing-db.sh` — pg_dump + pg_dumpall
- `scripts/postgres/upgrade-existing-db.sh` — دو مرحله‌ای با تأیید
- `scripts/postgres/rollback-ownership.sh` — بازگردانی owner (نه data/grant)
- `scripts/postgres/transfer-ownership.sql` — انتقال ownership به migrator

### مستندات
- `docs/POSTGRESQL_J03_RUNBOOK.md` — runbook کامل
- `docs/FUTURE_COMMERCE_ARCHITECTURE.md` — design آینده
- `scripts/postgres/README.md` — خلاصه عملیات

## 3. تنظیمات Django (`core/core/settings.py`)

- `_required_database_setting(name)` — هر متغیر DB الزامی است؛ پیش‌فرض ناامن حذف شده
- `_database_password()` — از `PGDB_PASSWORD_FILE` می‌خواند اگر ست باشد، وگرنه `PGDB_PASSWORD`
- `CONN_MAX_AGE=60`, `CONN_HEALTH_CHECKS=True`
- `OPTIONS.connect_timeout=5`, `sslmode` از env, `application_name=django-shop-main`

## 4. ماتریس دسترسی runtime

| جدول | SELECT | INSERT | UPDATE | DELETE | TRUNCATE |
|---|---|---|---|---|---|
| business tables | ✅ | ✅ | ✅ | ✅ | ❌ |
| `order_ordermodel` | ✅ | ✅ | ✅ | ❌ | ❌ |
| `payment_paymentmodel` | ✅ | ✅ | ✅ | ❌ | ❌ |
| `payment_paymentattempt` | ✅ | ✅ | ✅ | ❌ | ❌ |
| `payment_refund` | ✅ | ✅ | ✅ | ❌ | ❌ |
| `payment_paymentresolution` | ✅ | ✅ | ✅ | ❌ | ❌ |
| `payment_gatewaylog` | ✅ | ✅ | ❌ | ❌ | ❌ |
| `django_migrations` | ✅ | ❌ | ❌ | ❌ | ❌ |
| `django_content_type` | ✅ | ❌ | ❌ | ❌ | ❌ |
| `auth_permission` | ✅ | ❌ | ❌ | ❌ | ❌ |
| `django_site` | ✅ | ❌ | ❌ | ❌ | ❌ |
| `django_admin_log` | ✅ | ✅ | ❌ | ❌ | ❌ |
| `django_session` | ✅ | ✅ | ✅ | ✅ | ❌ |

Trigger functions: `REVOKE EXECUTE` از PUBLIC و runtime؛ `SECURITY INVOKER`.
Schema `public`: runtime فقط USAGE؛ migrator USAGE+CREATE.
Database: runtime فقط CONNECT؛ `CREATE`/`TEMP` از PUBLIC revoke شده.

## 5. دستورات تأیید

```powershell
docker compose config --quiet
docker compose exec backend python manage.py check
docker compose exec backend python manage.py makemigrations --check --dry-run
docker compose exec backend python -c "from django.db import connection; connection.ensure_connection(); print(connection.settings_dict['USER'])"
docker compose exec backend pytest -q -m "not security"
docker compose exec backend pytest -q -m security
docker compose exec backend pytest -q