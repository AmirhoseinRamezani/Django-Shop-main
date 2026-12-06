from django.db import migrations, models
from django.db.models import Q


def reject_existing_duplicate_successes(apps, schema_editor):
    connection = schema_editor.connection
    if connection.vendor != "postgresql":
        raise RuntimeError(
            "Payment SUCCESS uniqueness requires PostgreSQL."
        )

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT order_id, COUNT(*)
              FROM payment_paymentmodel
             WHERE status = 2
             GROUP BY order_id
            HAVING COUNT(*) > 1
             ORDER BY order_id
            """
        )
        duplicates = cursor.fetchall()

    if duplicates:
        offending_order_ids = [order_id for order_id, _count in duplicates]
        raise RuntimeError(
            "Payment SUCCESS uniqueness migration stopped: existing Orders "
            "have multiple successful Payments. Manual financial remediation "
            "is required; no rows were changed. Offending order_ids="
            f"{offending_order_ids}"
        )


class Migration(migrations.Migration):
    dependencies = [
        ("payment", "0008_order_coupon_snapshot_guard"),
    ]

    operations = [
        migrations.RunPython(
            reject_existing_duplicate_successes,
            migrations.RunPython.noop,
        ),
        migrations.AddConstraint(
            model_name="paymentmodel",
            constraint=models.UniqueConstraint(
                fields=("order",),
                condition=Q(status=2),
                name="payment_one_success_per_order",
            ),
        ),
    ]