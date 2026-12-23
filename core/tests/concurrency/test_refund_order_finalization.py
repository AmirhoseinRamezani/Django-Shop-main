from decimal import Decimal
from threading import Lock
from unittest.mock import patch

import pytest
from django.db.models import Sum
from django.utils import timezone

from events.models import OutboxEvent, OutboxStatus
from order.events.order_event import OrderEvent, OrderEventType
from order.models import OrderStatusType
from payment.enums import PaymentGateway, PaymentStatusType, RefundStatus
from payment.providers.base import GatewayRefundResult
from payment.services.refund import RefundService
from tests.concurrency._helpers import run_concurrently
from tests.factories.payment import PaymentAttemptFactory, PaymentFactory

pytestmark = pytest.mark.django_db(transaction=True)


_PAYMENT_AMOUNT = Decimal("1000000")


def _refundable_payment():
    payment = PaymentFactory(
        order__status=OrderStatusType.paid,
        order__paid_date=timezone.now(),
        order__total_price=_PAYMENT_AMOUNT,
        order__subtotal_price=_PAYMENT_AMOUNT,
        order__payable_price=_PAYMENT_AMOUNT,
        amount=_PAYMENT_AMOUNT,
        status=PaymentStatusType.SUCCESS,
        is_consumed=True,
        is_refunded=False,
    )
    PaymentAttemptFactory(
        payment=payment,
        attempt_number=1,
        success=True,
    )
    return payment


def _successful_gateway_result(refund_id: int) -> GatewayRefundResult:
    reference = f"CONCURRENT-PARTIAL-{refund_id}"
    return GatewayRefundResult(
        success=True,
        gateway=PaymentGateway.ZARINPAL,
        gateway_reference=reference,
        gateway_transaction_id=f"TX-{reference}",
        response_code="100",
        message="Refund successful",
    )


def test_concurrent_complementary_partial_refunds_finalize_order_once(
    admin_user,
):
    """Complementary partial refunds may race but finalize the Order once."""
    payment = _refundable_payment()
    order = payment.order
    results = []
    results_lock = Lock()

    def submit(amount: str, idempotency_key: str) -> None:
        refund = RefundService.refund(
            payment_id=payment.pk,
            amount=Decimal(amount),
            idempotency_key=idempotency_key,
            reason="customer_request",
            actor=admin_user,
        )
        with results_lock:
            results.append(refund.pk)

    with patch(
        "payment.services.refund.GatewayService.refund",
        side_effect=lambda **kwargs: _successful_gateway_result(
            kwargs["refund"].pk,
        ),
    ) as gateway:
        errors = run_concurrently(
            lambda: submit("600000", "refund-order-race-600"),
            lambda: submit("400000", "refund-order-race-400"),
        )

    assert errors == []
    assert len(results) == 2
    assert len(set(results)) == 2
    assert gateway.call_count == 2
    assert {
        call.kwargs["refund"].pk
        for call in gateway.call_args_list
    } == set(results)

    payment.refresh_from_db()
    order.refresh_from_db()
    refunds = list(
        payment.refunds.order_by("amount", "pk"),
    )
    successful_total = payment.refunds.filter(
        status=RefundStatus.SUCCESS,
    ).aggregate(total=Sum("amount"))["total"]

    assert len(refunds) == 2
    assert [refund.amount for refund in refunds] == [
        Decimal("400000"),
        Decimal("600000"),
    ]
    assert all(refund.status == RefundStatus.SUCCESS for refund in refunds)
    assert all(refund.failure_reason == "" for refund in refunds)
    assert all(refund.finished_at is not None for refund in refunds)
    assert successful_total == _PAYMENT_AMOUNT
    assert payment.amount == _PAYMENT_AMOUNT
    assert payment.is_refunded is True
    assert payment.is_fully_refunded is True
    assert order.status == OrderStatusType.refunded

    events = OrderEvent.objects.filter(
        order_id=order.pk,
        type=OrderEventType.REFUNDED,
    )
    outbox_events = OutboxEvent.objects.filter(
        topic="order.refunded",
        payload__order_id=order.pk,
    )

    assert events.count() == 1
    assert outbox_events.count() == 1
    event = events.get()
    outbox_event = outbox_events.get()
    assert event.payload["order_id"] == order.pk
    assert event.payload["payment_id"] == payment.pk
    assert event.actor_id == admin_user.pk
    assert event.payload["refunded_amount"] == str(_PAYMENT_AMOUNT)
    assert outbox_event.payload == event.payload
    assert outbox_event.status == OutboxStatus.pending
