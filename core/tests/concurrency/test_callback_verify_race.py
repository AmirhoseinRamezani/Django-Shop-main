from __future__ import annotations

import threading
from unittest.mock import patch

import pytest
from django.db import close_old_connections, connection, connections

from order.events.order_event import OrderEventType
from order.models import (
    InventoryReservation,
    InventoryReservationStatus,
    OrderStatusType,
)
from order.services.inventory import InventoryService
from payment.enums import (
    PaymentAttemptStatus,
    PaymentGateway,
    PaymentStatusType,
)
from payment.models import PaymentResolution
from payment.providers.base import GatewayCallback, GatewayVerificationResult
from payment.repositories.payment_attempt_repository import (
    PaymentAttemptRepository,
)
from payment.repositories.payment_repository import PaymentRepository
from payment.services.callback import verify_callback
from payment.services.verify import verify_payment


pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.concurrency,
]


def _successful_verification_result(*, amount, currency):
    """Build the exact GatewayVerificationResult the gateway mock returns.

    GatewayVerificationResult intentionally has no order_id: Order identity
    is owned by Payment, not by the verification result. Only amount/currency
    (financial evidence) and gateway identity are present.
    """
    return GatewayVerificationResult(
        success=True,
        gateway=PaymentGateway.ZARINPAL,
        amount=amount,
        currency=currency,
        gateway_reference="REF-RACE-001",
        gateway_transaction_id="TXN-RACE-001",
        response_code="100",
        message="OK",
    )


def test_verify_and_callback_race_produces_one_canonical_finalization(
    order,
    success_payment,
):
    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL partial unique index semantics.")

    # ---------- Arrange ----------
    payment = PaymentRepository.get(success_payment.pk)
    attempt = PaymentAttemptRepository.latest_successful_for_payment(payment.pk)
    assert attempt is not None, "Fixture must provide one successful attempt."
    assert attempt.authority_id, "Fixture must provide a non-empty authority."

    InventoryService.reserve(order)

    product = order.order_items.get().product
    product.refresh_from_db()
    stock_after_reservation = product.stock

    gateway_result = _successful_verification_result(
        amount=payment.amount,
        currency=payment.currency,
    )

    barrier = threading.Barrier(2, timeout=20)
    outcomes: list[str] = []
    errors: list[BaseException] = []
    outcome_lock = threading.Lock()

    def _record_error(exc):
        with outcome_lock:
            errors.append(exc)

    # ---------- Worker A: direct verify ----------
    def worker_verify() -> None:
        try:
            close_old_connections()
            barrier.wait(timeout=20)
            with patch(
                "payment.services.verify.GatewayService.verify",
                return_value=gateway_result,
            ):
                verify_payment(
                    payment_id=payment.pk,
                    attempt_id=attempt.pk,
                    ref_id=attempt.gateway_reference,
                    response={},
                )
            with outcome_lock:
                outcomes.append("verify:ok")
        except BaseException as exc:  # noqa: BLE001
            _record_error(exc)
        finally:
            connections.close_all()

    # ---------- Worker B: callback -> verify ----------
    def worker_callback() -> None:
        try:
            close_old_connections()
            callback = GatewayCallback(
                gateway=PaymentGateway.ZARINPAL,
                authority=attempt.authority_id,
                order_id=str(payment.order_id),
                gateway_reference=attempt.gateway_reference,
                gateway_transaction_id=attempt.gateway_transaction_id,
                success=True,
                data={},
            )
            barrier.wait(timeout=20)
            with patch(
                "payment.services.verify.GatewayService.verify",
                return_value=gateway_result,
            ):
                verify_callback(callback=callback)
            with outcome_lock:
                outcomes.append("callback:ok")
        except BaseException as exc:  # noqa: BLE001
            _record_error(exc)
        finally:
            connections.close_all()

    # ---------- Act ----------
    threads = [
        threading.Thread(target=worker_verify),
        threading.Thread(target=worker_callback),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    # Ensure no worker connection lingers before teardown; otherwise the
    # next flush() can deadlock on AccessExclusiveLock.
    close_old_connections()
    connections.close_all()

    # ---------- Assert ----------
    assert all(not t.is_alive() for t in threads), "Workers deadlocked."
    assert errors == [], f"Unexpected worker errors: {errors!r}"
    assert sorted(outcomes) == ["callback:ok", "verify:ok"]

    payment.refresh_from_db()
    attempt.refresh_from_db()
    order.refresh_from_db()
    product.refresh_from_db()

    assert payment.status == PaymentStatusType.SUCCESS
    assert payment.is_consumed is True

    assert attempt.status == PaymentAttemptStatus.SUCCESS

    assert order.status == OrderStatusType.paid
    assert order.is_paid is True

    paid_events = list(
        order.events.filter(type=OrderEventType.PAID).order_by("id")
    )
    assert len(paid_events) == 1, (
        f"Expected exactly one PAID event, got {len(paid_events)}."
    )
    payload = paid_events[0].payload
    assert payload.get("payment_id") == payment.pk
    assert payload.get("attempt_id") == attempt.pk

    assert (
        PaymentResolution.objects.filter(payment_id=payment.pk).count() == 0
    ), "S2 race must not create a PaymentResolution."

    reservation = InventoryReservation.objects.get(order_item__order=order)
    assert reservation.status == InventoryReservationStatus.CONSUMED
    assert reservation.consumed_at is not None
    assert reservation.released_at is None
    assert product.stock == stock_after_reservation, (
        "Stock must not be decremented again after the reservation."
    )


def test_verify_and_callback_race_gateway_io_is_outside_success_locks(
    order,
    success_payment,
):
    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL lock introspection.")

    payment = PaymentRepository.get(success_payment.pk)
    attempt = PaymentAttemptRepository.latest_successful_for_payment(payment.pk)
    assert attempt is not None

    InventoryService.reserve(order)

    gateway_result = _successful_verification_result(
        amount=payment.amount,
        currency=payment.currency,
    )

    gateway_call_locks: list[str] = []
    lock_observation_lock = threading.Lock()

    def _gateway_side_effect(*args, **kwargs):
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT mode
                  FROM pg_locks
                 WHERE relation = 'payment_paymentmodel'::regclass
                   AND granted = true
                   AND mode LIKE '%%ExclusiveLock%%'
                """
            )
            modes = [row[0] for row in cursor.fetchall()]
        with lock_observation_lock:
            gateway_call_locks.extend(modes)
        return gateway_result

    with patch(
        "payment.services.verify.GatewayService.verify",
        side_effect=_gateway_side_effect,
    ):
        verify_payment(
            payment_id=payment.pk,
            attempt_id=attempt.pk,
            ref_id=attempt.gateway_reference,
            response={},
        )

    assert gateway_call_locks == [], (
        "Gateway I/O was observed while a SUCCESS-persistence row lock "
        f"was held: {gateway_call_locks!r}"
    )