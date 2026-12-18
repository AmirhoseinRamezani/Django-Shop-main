# tests/concurrency/test_payment_resolution.py
import threading

import pytest
from django.db import connection

from payment.enums import PaymentStatusType
from payment.models import PaymentResolution, PaymentResolutionReason
from payment.services.payment_resolution import PaymentResolutionService
from tests.concurrency._helpers import run_concurrently
from tests.factories.order import OrderFactory
from tests.factories.payment import PaymentFactory

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.concurrency]


@pytest.mark.skipif(
    connection.vendor != "postgresql",
    reason="Row-lock correctness requires PostgreSQL.",
)
def test_concurrent_resolution_registration_converges_on_one_row():
    order = OrderFactory(cancelled=True)
    payment = PaymentFactory(order=order, status=PaymentStatusType.SUCCESS, is_consumed=False)
    results: list[tuple[int, str]] = []
    results_lock = threading.Lock()

    def worker() -> None:
        resolution = PaymentResolutionService.register(
            payment_id=payment.pk,
            reason=PaymentResolutionReason.ORDER_CANCELLED,
        )
        with results_lock:
            results.append((resolution.pk, resolution.reason))

    errors = run_concurrently(worker, worker)

    assert errors == []
    assert len(results) == 2
    assert results[0][0] == results[1][0]
    assert PaymentResolution.objects.filter(payment_id=payment.pk).count() == 1
    assert results[0][1] == results[1][1]