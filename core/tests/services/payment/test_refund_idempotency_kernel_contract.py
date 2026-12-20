from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import connection
from django.utils import timezone

from idempotency.models import IdempotencyRecord
from idempotency.services import IdempotencyService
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



def _create_kernel_claim(*, payment, key, amount=Decimal("300000")):
    return RefundService._acquire_refund_idempotency(
        idempotency_key=key,
        payment=payment,
        amount=amount,
        reason="customer_request",
        reason_detail="",
        operation_type="amount",
    )


def test_succeeded_kernel_replay_does_not_call_gateway_or_mutate_record(admin_user):
    payment = _refundable_payment()
    key = "r3-succeeded-kernel-replay"

    def gateway_call(*, payment, attempt, refund):
        assert connection.in_atomic_block is False
        return _gateway_success(refund)

    with patch(
        "payment.services.refund.GatewayService.refund",
        side_effect=gateway_call,
    ) as gateway:
        original = RefundService.refund(
            payment_id=payment.pk,
            amount=Decimal("300000"),
            idempotency_key=key,
            reason="customer_request",
            actor=admin_user,
        )

        record = _kernel_records(key).get()
        before = (
            record.pk,
            record.status,
            record.result_type,
            record.result_id,
            record.request_fingerprint,
            record.updated_at,
        )

        # Simulate the legacy Refund lookup missing an otherwise valid row,
        # so this test exercises the kernel SUCCEEDED replay branch itself.
        with patch(
            "payment.services.refund.RefundRepository.find_by_idempotency_key_for_update",
            return_value=None,
        ):
            replay = RefundService.refund(
                payment_id=payment.pk,
                amount=Decimal("300000"),
                idempotency_key=key,
                reason="customer_request",
                actor=admin_user,
            )

    record.refresh_from_db()
    after = (
        record.pk,
        record.status,
        record.result_type,
        record.result_id,
        record.request_fingerprint,
        record.updated_at,
    )
    assert replay.pk == original.pk
    assert after == before
    gateway.assert_called_once()


def test_failed_kernel_replay_raises_payment_refund_amount_invalid(admin_user):
    payment = _refundable_payment()
    key = "r3-failed-kernel-replay"
    acquisition = _create_kernel_claim(payment=payment, key=key)
    IdempotencyService.complete_failure(
        record_id=acquisition.record_id,
        lease_token=acquisition.lease_token,
        failure_code="REFUND_REJECTED",
        failure_payload={"reason": "definitive_rejection"},
    )

    with patch("payment.services.refund.GatewayService.refund") as gateway:
        with pytest.raises(
            PaymentRefundAmountInvalidError,
            match="already used for a failed refund operation",
        ):
            RefundService.refund(
                payment_id=payment.pk,
                amount=Decimal("300000"),
                idempotency_key=key,
                reason="customer_request",
                actor=admin_user,
            )

    gateway.assert_not_called()


def test_in_progress_kernel_claim_requires_reconciliation(admin_user):
    payment = _refundable_payment()
    key = "r3-in-progress-kernel-claim"
    _create_kernel_claim(payment=payment, key=key)

    with patch("payment.services.refund.GatewayService.refund") as gateway:
        with pytest.raises(
            PaymentInvariantViolation,
            match="manual reconciliation is required",
        ):
            RefundService.refund(
                payment_id=payment.pk,
                amount=Decimal("300000"),
                idempotency_key=key,
                reason="customer_request",
                actor=admin_user,
            )

    gateway.assert_not_called()


def test_lease_expired_kernel_claim_requires_reconciliation(admin_user):
    payment = _refundable_payment()
    key = "r3-lease-expired-kernel-claim"
    acquisition = _create_kernel_claim(payment=payment, key=key)
    IdempotencyRecord.objects.filter(pk=acquisition.record_id).update(
        lease_expires_at=timezone.now() - timedelta(seconds=1),
    )

    with patch("payment.services.refund.GatewayService.refund") as gateway:
        with pytest.raises(
            PaymentInvariantViolation,
            match="manual reconciliation is required",
        ):
            RefundService.refund(
                payment_id=payment.pk,
                amount=Decimal("300000"),
                idempotency_key=key,
                reason="customer_request",
                actor=admin_user,
            )

    gateway.assert_not_called()


def test_refund_order_replay_uses_kernel_and_single_claim(admin_user):
    payment = _refundable_payment()
    key = "r3-refund-order-kernel-replay"

    def gateway_call(*, payment, attempt, refund):
        assert connection.in_atomic_block is False
        return _gateway_success(refund)

    with patch(
        "payment.services.refund.GatewayService.refund",
        side_effect=gateway_call,
    ) as gateway:
        original = RefundService.refund_order(
            order_id=payment.order_id,
            payment_id=payment.pk,
            actor=admin_user,
            idempotency_key=key,
        )
        replay = RefundService.refund_order(
            order_id=payment.order_id,
            payment_id=payment.pk,
            actor=admin_user,
            idempotency_key=key,
        )

    assert replay.pk == original.pk
    assert _kernel_records(key).count() == 1
    gateway.assert_called_once()


def test_refund_order_after_refund_with_same_key_rejects_operation_mismatch(admin_user):
    payment = _refundable_payment()
    key = "r3-refund-then-full-refund-key-reuse"

    def gateway_call(*, payment, attempt, refund):
        assert connection.in_atomic_block is False
        return _gateway_success(refund)

    with patch(
        "payment.services.refund.GatewayService.refund",
        side_effect=gateway_call,
    ) as gateway:
        original = RefundService.refund(
            payment_id=payment.pk,
            amount=Decimal("300000"),
            idempotency_key=key,
            reason="customer_request",
            actor=admin_user,
        )

        with pytest.raises(
            PaymentInvariantViolation,
            match="different operation type",
        ):
            RefundService.refund_order(
                order_id=payment.order_id,
                payment_id=payment.pk,
                actor=admin_user,
                idempotency_key=key,
            )

    assert _kernel_records(key).count() == 1
    assert Refund.objects.filter(idempotency_key=key).get().pk == original.pk
    gateway.assert_called_once()


def test_legacy_lookup_precedes_kernel_acquire_on_cross_payment_reuse(admin_user):
    payment_a = _refundable_payment()
    payment_b = _refundable_payment()
    key = "r3-legacy-lookup-before-kernel"

    def gateway_call(*, payment, attempt, refund):
        assert connection.in_atomic_block is False
        return _gateway_success(refund)

    with (
        patch(
            "payment.services.refund.GatewayService.refund",
            side_effect=gateway_call,
        ) as gateway,
        patch(
            "payment.services.refund.IdempotencyService.acquire",
            wraps=IdempotencyService.acquire,
        ) as acquire,
    ):
        RefundService.refund(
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

    assert acquire.call_count == 1
    assert _kernel_records(key).count() == 1
    gateway.assert_called_once()
