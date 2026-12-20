from decimal import Decimal
from unittest.mock import patch

import pytest
from django.utils import timezone

from payment.enums import PaymentGateway, PaymentStatusType, RefundStatus
from order.models import OrderStatusType
from payment.exceptions import PaymentRefundAmountInvalidError
from payment.providers.base import GatewayRefundResult
from payment.services.refund import RefundService
from tests.concurrency.base import ConcurrentRunner
from tests.factories.payment import PaymentAttemptFactory, PaymentFactory

pytestmark = pytest.mark.django_db(transaction=True)


def test_concurrent_refunds_never_over_refund_one_payment(admin_user):
    payment = PaymentFactory(
        order__status=OrderStatusType.paid,
        order__paid_date=timezone.now(),
        order__total_price=Decimal("1000000"),
        order__subtotal_price=Decimal("1000000"),
        order__payable_price=Decimal("1000000"),
        amount=Decimal("1000000"),
        status=PaymentStatusType.SUCCESS,
        is_consumed=True,
        is_refunded=False,
    )
    PaymentAttemptFactory(
        payment=payment,
        attempt_number=1,
        success=True,
    )

    results = []
    errors = []

    def refund(amount, idempotency_key):
        try:
            result = RefundService.refund(
                payment_id=payment.pk,
                amount=Decimal(amount),
                idempotency_key=idempotency_key,
                reason="customer_request",
                actor=admin_user,
            )
            results.append(result.pk)
        except PaymentRefundAmountInvalidError as exc:
            errors.append(exc)

    with patch(
        "payment.services.refund.GatewayService.refund",
        side_effect=lambda **kwargs: GatewayRefundResult(
            success=True,
            gateway=PaymentGateway.ZARINPAL,
            gateway_reference=f"REFUND-{kwargs['refund'].pk}",
            gateway_transaction_id=f"TXN-{kwargs['refund'].pk}",
            response_code="100",
            message="Refund successful",
        ),
    ):
        runner = ConcurrentRunner()
        runner.run(
            lambda: refund("600000", "refund-concurrent-a"),
            lambda: refund("600000", "refund-concurrent-b"),
        )

    assert len(results) == 1
    assert len(errors) == 1

    payment.refresh_from_db()
    refunds = list(
        payment.refunds.order_by("pk").values_list(
            "amount",
            "status",
        )
    )

    assert refunds == [
        (Decimal("600000"), RefundStatus.SUCCESS),
    ]
    assert sum(
        amount for amount, status in refunds if status == RefundStatus.SUCCESS
    ) == Decimal("600000")


def test_concurrent_same_idempotency_key_creates_one_refund_and_one_gateway_call(admin_user):
    payment = PaymentFactory(
        order__status=OrderStatusType.paid,
        order__paid_date=timezone.now(),
        order__total_price=Decimal("1000000"),
        order__subtotal_price=Decimal("1000000"),
        order__payable_price=Decimal("1000000"),
        amount=Decimal("1000000"),
        status=PaymentStatusType.SUCCESS,
        is_consumed=True,
        is_refunded=False,
    )
    PaymentAttemptFactory(
        payment=payment,
        attempt_number=1,
        success=True,
    )

    results = []

    def refund():
        result = RefundService.refund(
            payment_id=payment.pk,
            amount=Decimal("600000"),
            idempotency_key="refund-concurrent-same-key",
            reason="customer_request",
            actor=admin_user,
        )
        results.append(result)

    with patch(
        "payment.services.refund.GatewayService.refund",
        side_effect=lambda **kwargs: GatewayRefundResult(
            success=True,
            gateway=PaymentGateway.ZARINPAL,
            gateway_reference=f"REFUND-{kwargs['refund'].pk}",
            gateway_transaction_id=f"TXN-{kwargs['refund'].pk}",
            response_code="100",
            message="Refund successful",
        ),
    ) as gateway:
        runner = ConcurrentRunner()
        runner.run(
            refund,
            refund,
        )

    assert len(results) == 2
    assert results[0].pk == results[1].pk
    gateway.assert_called_once()

    payment.refresh_from_db()
    refunds = list(
        payment.refunds.order_by("pk").values_list(
            "amount",
            "status",
        )
    )

    assert refunds == [
        (Decimal("600000"), RefundStatus.SUCCESS),
    ]


def test_concurrent_full_and_partial_refunds_never_over_reserve_payment(
    admin_user,
):
    payment = PaymentFactory(
        order__status=OrderStatusType.paid,
        order__paid_date=timezone.now(),
        order__total_price=Decimal("1000000"),
        order__subtotal_price=Decimal("1000000"),
        order__payable_price=Decimal("1000000"),
        amount=Decimal("1000000"),
        status=PaymentStatusType.SUCCESS,
        is_consumed=True,
        is_refunded=False,
    )
    PaymentAttemptFactory(
        payment=payment,
        attempt_number=1,
        success=True,
    )

    results = []
    rejected = []

    def submit_partial():
        try:
            refund = RefundService.refund(
                payment_id=payment.pk,
                amount=Decimal("300000"),
                idempotency_key="refund-full-partial-race-partial",
                reason="customer_request",
                actor=admin_user,
            )
            results.append(refund.pk)
        except PaymentRefundAmountInvalidError as exc:
            rejected.append(exc)

    def submit_full():
        try:
            refund = RefundService.refund_order(
                order_id=payment.order_id,
                payment_id=payment.pk,
                actor=admin_user,
                idempotency_key="refund-full-partial-race-full",
            )
            results.append(refund.pk)
        except PaymentRefundAmountInvalidError as exc:
            rejected.append(exc)

    with patch(
        "payment.services.refund.GatewayService.refund",
        side_effect=lambda **kwargs: GatewayRefundResult(
            success=True,
            gateway=PaymentGateway.ZARINPAL,
            gateway_reference=f"REFUND-FP-{kwargs['refund'].pk}",
            gateway_transaction_id=f"TXN-FP-{kwargs['refund'].pk}",
            response_code="100",
            message="Refund successful",
        ),
    ) as gateway:
        ConcurrentRunner().run(
            submit_partial,
            submit_full,
        )

    payment.refresh_from_db()
    refunds = list(
        payment.refunds.order_by("pk").values_list(
            "amount",
            "status",
        )
    )

    reserved_total = sum(
        (
            amount
            for amount, status in refunds
            if status in (RefundStatus.PENDING, RefundStatus.SUCCESS)
        ),
        Decimal("0"),
    )

    assert len(results) + len(rejected) == 2
    assert len(refunds) in (1, 2)
    assert reserved_total <= payment.amount
    assert all(
        status in (RefundStatus.PENDING, RefundStatus.SUCCESS)
        for _, status in refunds
    )
    assert gateway.call_count == len(refunds)
    assert len(results) == len(refunds)
    assert len(rejected) <= 1