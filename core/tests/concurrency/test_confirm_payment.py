# tests/concurrency/test_confirm_payment.py
from __future__ import annotations

import threading

import pytest

from order.events.order_event import OrderEventType
from order.models import (
    InventoryReservation,
    InventoryReservationStatus,
    OrderStatusType,
)
from order.services.confirm_payment import confirm_order_payment
from order.services.inventory import InventoryService
from tests.concurrency._helpers import run_concurrently


pytestmark = pytest.mark.django_db(transaction=True)


class TestConcurrentConfirmPayment:

    def test_concurrent_confirm_is_idempotent(
        self,
        order,
        successful_payment,
    ):
        InventoryService.reserve(order)
        item = order.order_items.get()
        product = item.product
        product.refresh_from_db()
        stock_after_reservation = product.stock

        results: list[bool] = []
        results_lock = threading.Lock()

        def worker() -> None:
            confirm_order_payment(order.id)
            with results_lock:
                results.append(True)

        errors = run_concurrently(worker, worker)

        assert errors == []
        assert len(results) == 2

        order.refresh_from_db()
        successful_payment.refresh_from_db()

        assert order.status == OrderStatusType.paid
        assert order.paid_date is not None
        assert successful_payment.is_consumed is True

        reservation = InventoryReservation.objects.get(order_item=item)
        product.refresh_from_db()
        assert reservation.status == InventoryReservationStatus.CONSUMED
        assert reservation.consumed_at is not None
        assert product.stock == stock_after_reservation
        assert (
            order.events
            .filter(type=OrderEventType.PAID)
            .count()
            == 1
        )