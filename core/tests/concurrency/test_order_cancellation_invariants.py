# tests/concurrency/test_order_cancellation_invariants.py
from datetime import timedelta
from io import StringIO
from queue import Queue

import pytest

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connections
from django.utils import timezone

from order.events.order_event import OrderEvent, OrderEventType
from order.models import (
    CouponReservation,
    CouponReservationStatus,
    CouponReconciliationOperation,
    CouponReconciliationStatus,
    InventoryReservation,
    InventoryReservationStatus,
    OrderModel,
    OrderStatusType,
)
from order.services.inventory import InventoryService
from order.services.coupon import CouponService
from order.services.state_machine import OrderStateMachine
from order.services.confirm_payment import confirm_order_payment
from tests.concurrency.base import ConcurrentRunner
from tests.factories.order import OrderFactory, OrderItemFactory
from tests.factories.payment import PaymentAttemptFactory, PaymentFactory
from payment.repositories.payment_repository import PaymentRepository
from tests.factories.shop import CouponFactory, ProductFactory


pytestmark = pytest.mark.django_db(transaction=True)


def test_canonical_cancellation_persists_cancelled_date(order):
    """Canonical cancellation persists its terminal timestamp."""

    InventoryService.reserve(order)

    OrderStateMachine.transition(
        order=order,
        to_status=OrderStatusType.cancelled,
    )

    order.refresh_from_db()

    assert order.status == OrderStatusType.cancelled
    assert order.cancelled_date is not None
    assert order.paid_date is None


def test_cancelled_order_keeps_terminal_timestamp(order):
    """A repeated cancellation cannot clear or replace its timestamp."""

    InventoryService.reserve(order)

    OrderStateMachine.transition(
        order=order,
        to_status=OrderStatusType.cancelled,
    )

    order.refresh_from_db()
    cancelled_date = order.cancelled_date

    with pytest.raises(ValidationError):
        OrderStateMachine.transition(
            order=order,
            to_status=OrderStatusType.cancelled,
        )

    order.refresh_from_db()

    assert order.status == OrderStatusType.cancelled
    assert order.cancelled_date == cancelled_date


def test_model_cancellation_delegates_to_state_machine(
    monkeypatch,
):
    """The model method delegates lifecycle changes to the state machine."""

    order = OrderFactory()
    calls = {}

    def transition(*, order, to_status, **kwargs):
        calls["order_id"] = order.pk
        calls["to_status"] = to_status
        return order

    monkeypatch.setattr(
        OrderStateMachine,
        "transition",
        transition,
    )

    result = order.mark_cancelled()

    assert result.pk == order.pk
    assert calls == {
        "order_id": order.pk,
        "to_status": OrderStatusType.cancelled,
    }


def test_paid_order_cannot_be_cancelled_through_model_method():
    """A paid order cannot bypass the canonical transition rules."""

    order = OrderFactory(paid=True)

    with pytest.raises(ValidationError):
        order.mark_cancelled()

    order.refresh_from_db()

    assert order.status == OrderStatusType.paid
    assert order.cancelled_date is None


def test_pending_order_can_be_cancelled_through_model_method(order):
    """A valid pending-order cancellation persists the expected state."""

    InventoryService.reserve(order)

    result = order.mark_cancelled()

    result.refresh_from_db()

    assert result.status == OrderStatusType.cancelled
    assert result.cancelled_date is not None
    assert result.paid_date is None


def test_processing_order_cancellation_is_rejected_without_inventory_mutation():
    product = ProductFactory(stock=8)
    order = OrderFactory()
    item = OrderItemFactory(
        order=order,
        product=product,
        quantity=2,
    )
    InventoryService.reserve(order)
    product.refresh_from_db()
    stock_after_reservation = product.stock

    payment = PaymentFactory(order=order, success=True)
    PaymentAttemptFactory(payment=payment, success=True)

    confirm_order_payment(order.pk, payment.pk)

    reservation = InventoryReservation.objects.get(order_item=item)
    assert reservation.status == InventoryReservationStatus.CONSUMED

    OrderStateMachine.transition(
        order=order,
        to_status=OrderStatusType.processing,
    )
    with pytest.raises(ValidationError, match="Illegal transition"):
        OrderStateMachine.transition(
            order=order,
            to_status=OrderStatusType.cancelled,
        )

    order.refresh_from_db()
    product.refresh_from_db()
    reservation.refresh_from_db()

    assert order.status == OrderStatusType.processing
    assert reservation.status == InventoryReservationStatus.CONSUMED
    assert reservation.consumed_at is not None
    assert reservation.released_at is None
    assert product.stock == stock_after_reservation


def test_canonical_paid_payment_prevents_release_of_legacy_reserved_row():
    product = ProductFactory(stock=8)
    order = OrderFactory()
    item = OrderItemFactory(order=order, product=product, quantity=2)
    InventoryService.reserve(order)
    product.refresh_from_db()
    stock_after_reservation = product.stock

    payment = PaymentFactory(order=order, success=True)
    PaymentAttemptFactory(payment=payment, success=True)
    confirm_order_payment(order.pk, payment.pk)

    # Simulate a legacy row left RESERVED by the pre-consumption implementation.
    reservation = InventoryReservation.objects.get(order_item=item)
    reservation.status = InventoryReservationStatus.RESERVED
    reservation.consumed_at = None
    reservation.save(update_fields=("status", "consumed_at"))

    OrderStateMachine.transition(
        order=order,
        to_status=OrderStatusType.processing,
    )
    with pytest.raises(ValidationError, match="Illegal transition"):
        OrderStateMachine.transition(
            order=order,
            to_status=OrderStatusType.cancelled,
        )

    order.refresh_from_db()
    reservation.refresh_from_db()
    product.refresh_from_db()

    assert order.status == OrderStatusType.processing
    assert reservation.status == InventoryReservationStatus.RESERVED
    assert reservation.consumed_at is None
    assert product.stock == stock_after_reservation


def test_concurrent_expiration_workers_release_order_once():
    coupon = CouponFactory(max_limit_usage=1)
    product = ProductFactory(stock=5)
    order = OrderFactory(
        payable=True,
        coupon=coupon,
        coupon_code=coupon.code,
        coupon_discount_percent=coupon.discount_percent,
    )
    item = OrderItemFactory(
        order=order,
        product=product,
        quantity=2,
    )

    InventoryService.reserve(order)
    CouponService.reserve_for_order(order)

    order.expire_at = timezone.now() - timedelta(minutes=1)
    order.save(update_fields=("expire_at",))

    def expire_orders():
        call_command("expire_pending_orders", stdout=StringIO())

    ConcurrentRunner().run(expire_orders, expire_orders)

    order.refresh_from_db()
    product.refresh_from_db()
    coupon.refresh_from_db()
    inventory_reservation = InventoryReservation.objects.get(order_item=item)
    coupon_reservation = CouponReservation.objects.get(order=order)

    assert order.status == OrderStatusType.cancelled
    assert order.cancelled_date is not None
    assert product.stock == 5
    assert inventory_reservation.status == InventoryReservationStatus.RELEASED
    assert coupon_reservation.status == CouponReservationStatus.RELEASED
    assert coupon.reserved_count == 0
    assert coupon.used_count == 0
    assert OrderEvent.objects.filter(
        order=order,
        type=OrderEventType.EXPIRED,
    ).count() == 1


def test_coupon_reconciliation_races_with_inventory_restore():
    """Coupon recovery and direct inventory restore serialize on the Order."""
    assert connections["default"].vendor == "postgresql", (
        "This regression test requires PostgreSQL row-lock semantics."
    )

    coupon = CouponFactory(max_limit_usage=1)
    product = ProductFactory(stock=10)
    order = OrderFactory(
        payable=True,
        coupon=coupon,
        coupon_code=coupon.code,
        coupon_discount_percent=coupon.discount_percent,
    )
    item = OrderItemFactory(order=order, product=product, quantity=2)

    InventoryService.reserve(order)
    coupon_reservation = CouponService.reserve_for_order(order)
    payment = PaymentFactory(order=order)  # PENDING: outcome is unresolved.

    # Cancellation must retain both reservations while the provider outcome
    # is unresolved. The on_commit reconciliation runs and records RETRY.
    OrderStateMachine.transition(
        order=order,
        to_status=OrderStatusType.cancelled,
    )

    product.refresh_from_db()
    coupon.refresh_from_db()
    item.inventory_reservation.refresh_from_db()
    coupon_reservation.refresh_from_db()

    assert product.stock == 8
    assert item.inventory_reservation.status == InventoryReservationStatus.RESERVED
    assert coupon.reserved_count == 1
    assert coupon_reservation.status == CouponReservationStatus.RESERVED
    assert coupon_reservation.reconciliation.status == CouponReconciliationStatus.RETRY
    payment.refresh_from_db()
    assert payment.is_pending

    # A definitive failed Payment removes the unresolved-outcome guard.
    payment.fail()
    PaymentRepository.save(payment, update_fields=("status",))

    order_id = order.pk
    outcomes: Queue[tuple[str, object]] = Queue()
    worker_backend_pids: dict[str, int] = {}

    def record_backend_pid(key: str) -> None:
        with connections["default"].cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            worker_backend_pids[key] = cursor.fetchone()[0]

    def restore_inventory() -> None:
        record_backend_pid("restore")
        worker_order = OrderModel.objects.get(pk=order_id)
        outcomes.put(("restore", InventoryService.restore(worker_order)))

    def reconcile_coupon() -> None:
        record_backend_pid("reconcile")
        outcomes.put(
            ("reconcile", CouponService.reconcile_order(order_id))
        )

    ConcurrentRunner().run(restore_inventory, reconcile_coupon)

    results = dict(outcomes.get_nowait() for _ in range(2))
    assert len(set(worker_backend_pids.values())) == 2
    assert results["reconcile"] is True
    assert results["restore"] in (0, 1)

    # Re-open a fresh connection after both worker connections have closed.
    connections["default"].close()

    product.refresh_from_db()
    coupon.refresh_from_db()
    order.refresh_from_db()
    payment.refresh_from_db()
    inventory_reservation = InventoryReservation.objects.get(order_item=item)
    coupon_reservation.refresh_from_db()
    reconciliation = coupon_reservation.reconciliation

    assert order.status == OrderStatusType.cancelled
    assert payment.is_failed
    assert product.stock == 10
    assert product.stock >= 0
    assert inventory_reservation.status == InventoryReservationStatus.RELEASED
    assert inventory_reservation.quantity == item.quantity
    assert inventory_reservation.released_at is not None
    assert coupon.reserved_count == 0
    assert coupon.used_count == 0
    assert coupon_reservation.status == CouponReservationStatus.RELEASED
    assert coupon_reservation.released_at is not None
    assert reconciliation.status == CouponReconciliationStatus.RESOLVED
    assert reconciliation.expected_operation == CouponReconciliationOperation.RELEASE

    # A subsequent retry must remain idempotent for both aggregates.
    assert CouponService.reconcile_order(order_id) is True
    assert InventoryService.restore(OrderModel.objects.get(pk=order_id)) == 0

    product.refresh_from_db()
    coupon.refresh_from_db()
    inventory_reservation.refresh_from_db()
    coupon_reservation.refresh_from_db()

    assert product.stock == 10
    assert coupon.reserved_count == 0
    assert coupon.used_count == 0
    assert inventory_reservation.status == InventoryReservationStatus.RELEASED
    assert coupon_reservation.status == CouponReservationStatus.RELEASED


def test_coupon_reconciliation_failure_does_not_rollback_inventory_restore(
    monkeypatch,
):
    coupon = CouponFactory(max_limit_usage=1)
    product = ProductFactory(stock=10)
    order = OrderFactory(
        payable=True,
        coupon=coupon,
        coupon_code=coupon.code,
        coupon_discount_percent=coupon.discount_percent,
    )
    item = OrderItemFactory(order=order, product=product, quantity=2)

    InventoryService.reserve(order)
    coupon_reservation = CouponService.reserve_for_order(order)

    # Fail the accounting transaction after cancellation/Inventory Restore
    # has committed. reconcile_order must persist a retryable recovery record.
    def fail_reconcile(order_id):
        raise RuntimeError("simulated coupon recovery failure")

    monkeypatch.setattr(
        CouponService,
        "_reconcile_order_transaction",
        staticmethod(fail_reconcile),
    )
    OrderStateMachine.transition(
        order=order,
        to_status=OrderStatusType.cancelled,
    )
    # Undo the patch before the durable retry command runs so the command
    # exercises the real reconciliation path.
    monkeypatch.undo()

    order.refresh_from_db()
    product.refresh_from_db()
    coupon.refresh_from_db()
    item.inventory_reservation.refresh_from_db()
    coupon_reservation.refresh_from_db()
    reconciliation = coupon_reservation.reconciliation

    assert order.status == OrderStatusType.cancelled
    assert product.stock == 10
    assert item.inventory_reservation.status == InventoryReservationStatus.RELEASED
    assert item.inventory_reservation.released_at is not None
    assert coupon.reserved_count == 1
    assert coupon.used_count == 0
    assert coupon_reservation.status == CouponReservationStatus.RESERVED
    assert reconciliation.status == CouponReconciliationStatus.RETRY
    assert reconciliation.expected_operation == CouponReconciliationOperation.RELEASE
    assert reconciliation.failure_reason

    # The durable retry command repairs the independent Coupon aggregate.
    call_command("reconcile_coupon_reservations", stdout=StringIO())

    product.refresh_from_db()
    coupon.refresh_from_db()
    coupon_reservation.refresh_from_db()
    reconciliation.refresh_from_db()

    assert product.stock == 10
    assert coupon.reserved_count == 0
    assert coupon.used_count == 0
    assert coupon_reservation.status == CouponReservationStatus.RELEASED
    assert reconciliation.status == CouponReconciliationStatus.RESOLVED


def test_coupon_reconciliation_command_recovers_when_on_commit_callback_is_lost(
    monkeypatch,
):
    coupon = CouponFactory(max_limit_usage=1)
    product = ProductFactory(stock=10)
    order = OrderFactory(
        payable=True,
        coupon=coupon,
        coupon_code=coupon.code,
        coupon_discount_percent=coupon.discount_percent,
    )
    item = OrderItemFactory(order=order, product=product, quantity=2)

    InventoryService.reserve(order)
    coupon_reservation = CouponService.reserve_for_order(order)
    registered_callbacks = []

    def capture_without_running_callback(func, using=None, robust=False):
        registered_callbacks.append((func, robust))

    # Model a process crash after commit but before the on_commit callback
    # starts. The durable reconciliation row must be sufficient for recovery.
    import order.services.coupon as coupon_module

    monkeypatch.setattr(
        coupon_module.transaction,
        "on_commit",
        capture_without_running_callback,
    )
    OrderStateMachine.transition(
        order=order,
        to_status=OrderStatusType.cancelled,
    )
    monkeypatch.undo()

    assert len(registered_callbacks) == 1
    assert registered_callbacks[0][1] is True

    order.refresh_from_db()
    product.refresh_from_db()
    coupon.refresh_from_db()
    item.inventory_reservation.refresh_from_db()
    coupon_reservation.refresh_from_db()

    assert order.status == OrderStatusType.cancelled
    assert product.stock == 10
    assert item.inventory_reservation.status == InventoryReservationStatus.RELEASED
    assert coupon.reserved_count == 1
    assert coupon_reservation.status == CouponReservationStatus.RESERVED

    # The reservation row is created at checkout with RESOLVED/NONE. Because
    # the on_commit callback never ran, the outbox row is still untouched;
    # the periodic command must infer RELEASE from committed Order evidence.
    reconciliation = coupon_reservation.reconciliation
    assert reconciliation.status == CouponReconciliationStatus.RESOLVED
    assert reconciliation.expected_operation == CouponReconciliationOperation.NONE

    call_command("reconcile_coupon_reservations", stdout=StringIO())

    product.refresh_from_db()
    coupon.refresh_from_db()
    coupon_reservation.refresh_from_db()
    reconciliation = coupon_reservation.reconciliation
    reconciliation.refresh_from_db()

    assert product.stock == 10
    assert coupon.reserved_count == 0
    assert coupon.used_count == 0
    assert coupon_reservation.status == CouponReservationStatus.RELEASED
    assert reconciliation.status == CouponReconciliationStatus.RESOLVED
    assert reconciliation.expected_operation == CouponReconciliationOperation.RELEASE

    # Re-running recovery must not release capacity or stock a second time.
    call_command("reconcile_coupon_reservations", stdout=StringIO())
    product.refresh_from_db()
    coupon.refresh_from_db()
    coupon_reservation.refresh_from_db()

    assert product.stock == 10
    assert coupon.reserved_count == 0
    assert coupon.used_count == 0
    assert coupon_reservation.status == CouponReservationStatus.RELEASED