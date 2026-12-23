from decimal import Decimal
from threading import Lock
from unittest.mock import patch

import pytest
from django.utils import timezone

from order.models import OrderStatusType
from payment.enums import PaymentStatusType, RefundStatus
from payment.exceptions import (
    PaymentGatewayTimeoutError,
    PaymentRefundAmountInvalidError,
)
from payment.models import Refund
from payment.repositories.refund_repository import RefundRepository
from payment.services.refund import RefundService
from tests.concurrency._helpers import run_concurrently
from tests.factories.payment import PaymentAttemptFactory, PaymentFactory

pytestmark = pytest.mark.django_db(transaction=True)


_PAYMENT_AMOUNT = Decimal("1000000")


def _raise_unknown_gateway_outcome(**_kwargs):
    raise PaymentGatewayTimeoutError(
        "gateway refund request timed out",
    )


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


def _request_refund(*, payment_id, amount, idempotency_key, actor):
    return RefundService.refund(
        payment_id=payment_id,
        amount=Decimal(amount),
        idempotency_key=idempotency_key,
        reason="customer_request",
        actor=actor,
    )


def test_concurrent_unknown_outcomes_cannot_over_reserve_refundable_capacity(
    admin_user,
):
    """A committed PENDING reservation consumes capacity after a timeout.

    The two requests deliberately exceed the Payment amount when combined.
    Whichever worker obtains the Payment lock first may reserve its amount;
    the second worker must observe that committed reservation and reject.
    """
    payment = _refundable_payment()
    outcomes = []
    outcomes_lock = Lock()

    def submit(amount, key):
        try:
            refund = _request_refund(
                payment_id=payment.pk,
                amount=amount,
                idempotency_key=key,
                actor=admin_user,
            )
        except PaymentRefundAmountInvalidError:
            outcome = ("rejected", Decimal(amount), None)
        else:
            outcome = ("pending", Decimal(amount), refund.pk)

        with outcomes_lock:
            outcomes.append(outcome)

    with patch(
        "payment.services.refund.GatewayService.refund",
        side_effect=_raise_unknown_gateway_outcome,
    ) as gateway:
        errors = run_concurrently(
            lambda: submit("700000", "refund-unknown-capacity-700"),
            lambda: submit("400000", "refund-unknown-capacity-400"),
        )

    assert errors == []
    assert len(outcomes) == 2
    assert sum(outcome[0] == "pending" for outcome in outcomes) == 1
    assert sum(outcome[0] == "rejected" for outcome in outcomes) == 1
    gateway.assert_called_once()
    accepted_refund_id = next(
        outcome[2]
        for outcome in outcomes
        if outcome[0] == "pending"
    )
    assert gateway.call_args.kwargs["refund"].pk == accepted_refund_id

    pending = Refund.objects.get(payment_id=payment.pk)
    pending.refresh_from_db()
    payment.refresh_from_db()

    assert pending.status == RefundStatus.PENDING
    assert pending.amount in {
        Decimal("700000"),
        Decimal("400000"),
    }
    assert pending.response_code == "PaymentGatewayTimeoutError"
    assert pending.failure_reason == ""
    assert pending.finished_at is None
    assert (
        RefundRepository.reserved_amount_for_payment(payment.pk)
        == pending.amount
    )
    assert Refund.objects.filter(payment_id=payment.pk).count() == 1
    assert payment.is_refunded is False


def test_unknown_outcome_replay_and_exact_remaining_capacity_are_enforced(
    admin_user,
):
    """Same-key replay is inert; a different key may reserve only the balance."""
    payment = _refundable_payment()

    with patch(
        "payment.services.refund.GatewayService.refund",
        side_effect=_raise_unknown_gateway_outcome,
    ) as gateway:
        first = _request_refund(
            payment_id=payment.pk,
            amount="700000",
            idempotency_key="refund-unknown-replay-700",
            actor=admin_user,
        )

        replay = _request_refund(
            payment_id=payment.pk,
            amount="700000",
            idempotency_key="refund-unknown-replay-700",
            actor=admin_user,
        )

        with pytest.raises(PaymentRefundAmountInvalidError):
            _request_refund(
                payment_id=payment.pk,
                amount="300001",
                idempotency_key="refund-unknown-over-capacity",
                actor=admin_user,
            )

        second = _request_refund(
            payment_id=payment.pk,
            amount="300000",
            idempotency_key="refund-unknown-exact-balance",
            actor=admin_user,
        )

        with pytest.raises(PaymentRefundAmountInvalidError):
            _request_refund(
                payment_id=payment.pk,
                amount="1",
                idempotency_key="refund-unknown-no-capacity-left",
                actor=admin_user,
            )

    assert first.pk == replay.pk
    assert first.pk != second.pk
    assert gateway.call_count == 2
    executed_refund_ids = {
        call.kwargs["refund"].pk
        for call in gateway.call_args_list
    }
    assert executed_refund_ids == {first.pk, second.pk}

    refunds = list(
        Refund.objects.filter(payment_id=payment.pk).order_by("amount", "pk")
    )
    assert len(refunds) == 2
    assert [refund.amount for refund in refunds] == [
        Decimal("300000"),
        Decimal("700000"),
    ]
    assert all(refund.status == RefundStatus.PENDING for refund in refunds)
    assert all(refund.failure_reason == "" for refund in refunds)
    assert all(refund.finished_at is None for refund in refunds)
    assert all(
        refund.response_code == "PaymentGatewayTimeoutError"
        for refund in refunds
    )
    assert (
        RefundRepository.reserved_amount_for_payment(payment.pk)
        == _PAYMENT_AMOUNT
    )

    payment.refresh_from_db()
    assert payment.is_refunded is False
