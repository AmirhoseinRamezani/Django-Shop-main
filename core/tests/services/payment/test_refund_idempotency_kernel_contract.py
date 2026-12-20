from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import connection
from django.utils import timezone

from idempotency.models import IdempotencyRecord
from order.models import OrderStatusType
from payment.enums import PaymentGateway, PaymentStatusType, RefundStatus
from payment.exceptions import (
    PaymentGatewayError,
    PaymentInvariantViolation,
    PaymentRefundAmountInvalidError,
)
from payment.models import Refund
from payment.providers.base import GatewayRefundResult
from payment.services.refund import RefundService
from tests.factories.payment import PaymentAttemptFactory, PaymentFactory, RefundFactory


pytestmark = pytest.mark.django_db(transaction=True)


REFUND_SCOPE = "refund.create"


def _refundable_payment(*, amount=Decimal("1000000")):
    payment = PaymentFactory(
        order__status=OrderStatusType.paid,
        order__paid_date=timezone.now(),
        order__total_price=amount,
        order__subtotal_price=amount,
        order__payable_price=amount,
        amount=amount,
        status=PaymentStatusType.SUCCESS,
        is_consumed=True,
        is_refunded=False,
    )
    PaymentAttemptFactory(payment=payment, attempt_number=1, success=True)
    return payment


def _gateway_success(refund):
    return GatewayRefundResult(
        success=True,
        gateway=PaymentGateway.ZARINPAL,
        gateway_reference=f"REF-{refund.pk}",
        gateway_transaction_id=f"TX-{refund.pk}",
        response_code="100",
        message="Refund successful",
    )


def _kernel_records(key):
    return IdempotencyRecord.objects.filter(
        scope=REFUND_SCOPE,
        idempotency_key=key,
    )


def test_kernel_claim_is_committed_before_gateway_io_and_refund_is_reserved(admin_user):
    payment = _refundable_payment()
    key = "r3-kernel-before-gateway"

    def gateway_call(*, payment, attempt, refund):
        record = _kernel_records(key).get()
        assert record.status == IdempotencyRecord.Status.SUCCEEDED
        assert record.result_type == "refund"
        assert record.result_id == str(refund.pk)
        assert refund.status == RefundStatus.PENDING
        assert connection.in_atomic_block is False
        return _gateway_success(refund)

    with patch(
        "payment.services.refund.GatewayService.refund",
        side_effect=gateway_call,
    ) as gateway:
        refund = RefundService.refund(
            payment_id=payment.pk,
            amount=Decimal("300000"),
            idempotency_key=key,
            reason="customer_request",
            actor=admin_user,
        )

    refund.refresh_from_db()
    records = list(_kernel_records(key))
    assert refund.status == RefundStatus.SUCCESS
    assert len(records) == 1
    assert records[0].status == IdempotencyRecord.Status.SUCCEEDED
    assert records[0].result_type == "refund"
    assert records[0].result_id == str(refund.pk)
    gateway.assert_called_once()


def test_pending_refund_replay_never_reexecutes_gateway_or_creates_another_claim(admin_user):
    payment = _refundable_payment()
    key = "r3-pending-replay"

    with patch(
        "payment.services.refund.GatewayService.refund",
        side_effect=PaymentGatewayError("gateway outcome unknown", retryable=True),
    ) as gateway:
        first = RefundService.refund(
            payment_id=payment.pk,
            amount=Decimal("300000"),
            idempotency_key=key,
            reason="customer_request",
            actor=admin_user,
        )
        replay = RefundService.refund(
            payment_id=payment.pk,
            amount=Decimal("300000"),
            idempotency_key=key,
            reason="customer_request",
            actor=admin_user,
        )

    first.refresh_from_db()
    assert replay.pk == first.pk
    assert replay.status == RefundStatus.PENDING
    assert Refund.objects.filter(idempotency_key=key).count() == 1
    assert _kernel_records(key).count() == 1
    record = _kernel_records(key).get()
    assert record.status == IdempotencyRecord.Status.SUCCEEDED
    assert record.result_type == "refund"
    assert record.result_id == str(first.pk)
    gateway.assert_called_once()


def test_legacy_refund_without_kernel_remains_replayable(admin_user):
    payment = _refundable_payment()
    key = "r3-legacy-refund-replay"
    legacy = RefundFactory(
        payment=payment,
        amount=Decimal("300000"),
        idempotency_key=key,
        reason="customer_request",
        status=RefundStatus.PENDING,
    )

    with patch("payment.services.refund.GatewayService.refund") as gateway:
        replay = RefundService.refund(
            payment_id=payment.pk,
            amount=Decimal("300000"),
            idempotency_key=key,
            reason="customer_request",
            actor=admin_user,
        )

    assert replay.pk == legacy.pk
    assert replay.status == RefundStatus.PENDING
    assert Refund.objects.filter(idempotency_key=key).count() == 1
    gateway.assert_not_called()


def test_global_refund_key_cannot_create_kernel_claim_for_another_payment(admin_user):
    payment_a = _refundable_payment()
    payment_b = _refundable_payment()
    key = "r3-global-cross-payment"

    with patch(
        "payment.services.refund.GatewayService.refund",
        side_effect=lambda **kwargs: _gateway_success(kwargs["refund"]),
    ) as gateway:
        original = RefundService.refund(
            payment_id=payment_a.pk,
            amount=Decimal("300000"),
            idempotency_key=key,
            reason="customer_request",
            actor=admin_user,
        )

        with pytest.raises(PaymentInvariantViolation, match="another Payment"):
            RefundService.refund(
                payment_id=payment_b.pk,
                amount=Decimal("300000"),
                idempotency_key=key,
                reason="customer_request",
                actor=admin_user,
            )

    assert Refund.objects.filter(idempotency_key=key).count() == 1
    assert _kernel_records(key).count() == 1
    assert original.payment_id == payment_a.pk
    gateway.assert_called_once()


def test_refund_key_reuse_with_different_request_does_not_mutate_kernel_or_refund(admin_user):
    payment = _refundable_payment()
    key = "r3-fingerprint-mismatch"

    with patch(
        "payment.services.refund.GatewayService.refund",
        side_effect=lambda **kwargs: _gateway_success(kwargs["refund"]),
    ) as gateway:
        original = RefundService.refund(
            payment_id=payment.pk,
            amount=Decimal("300000"),
            idempotency_key=key,
            reason="customer_request",
            actor=admin_user,
        )
        original_snapshot = (original.pk, original.amount, original.status)

        with pytest.raises(PaymentRefundAmountInvalidError):
            RefundService.refund(
                payment_id=payment.pk,
                amount=Decimal("200000"),
                idempotency_key=key,
                reason="customer_request",
                actor=admin_user,
            )

    original.refresh_from_db()
    assert (original.pk, original.amount, original.status) == original_snapshot
    assert Refund.objects.filter(idempotency_key=key).count() == 1
    assert _kernel_records(key).count() == 1
    gateway.assert_called_once()
