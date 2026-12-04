
from __future__ import annotations

from queue import Queue

import pytest
from django.core.exceptions import ValidationError

from order.events.order_event import OrderEventType
from order.models import (
    CouponReservation,
    CouponReservationStatus,
    InventoryReservation,
    InventoryReservationStatus,
    OrderModel,
    OrderStatusType,
)
from order.services.confirm_payment import confirm_order_payment
from order.services.coupon import CouponService
from order.services.inventory import InventoryService
from order.services.order import OrderService
from tests.builders.cart_builder import CartBuilder
from tests.concurrency.base import ConcurrentRunner

pytestmark = pytest.mark.django_db(transaction=True)


class TestConfirmPaymentConcurrency:
    """Verify atomic and idempotent Order payment finalization."""

    def test_concurrent_confirmation_finalizes_payment_once(
        self,
        order,
        successful_payment,
    ):
        InventoryService.reserve(order)

        item = order.order_items.get()
        product = item.product

        product.refresh_from_db()
        stock_after_reservation = product.stock

        runner = ConcurrentRunner()

        runner.run(
            lambda: confirm_order_payment(order.pk),
            lambda: confirm_order_payment(order.pk),
        )

        order.refresh_from_db()
        successful_payment.refresh_from_db()
        product.refresh_from_db()

        reservation = InventoryReservation.objects.get(
            order_item=item,
        )

        assert order.status == OrderStatusType.paid
        assert order.paid_date is not None

        assert successful_payment.is_consumed is True

        assert reservation.status == InventoryReservationStatus.CONSUMED
        assert reservation.consumed_at is not None

        # Inventory was deducted during reservation, not payment confirmation.
        assert product.stock == stock_after_reservation

        assert order.events.filter(
            type=OrderEventType.PAID,
        ).count() == 1

    def test_multiple_concurrent_confirmations_preserve_single_paid_event(
        self,
        order,
        successful_payment,
    ):
        InventoryService.reserve(order)

        runner = ConcurrentRunner()

        runner.run(
            *(
                lambda: confirm_order_payment(order.pk)
                for _ in range(5)
            ),
        )

        order.refresh_from_db()
        successful_payment.refresh_from_db()

        assert order.status == OrderStatusType.paid
        assert successful_payment.is_consumed is True

        assert order.events.filter(
            type=OrderEventType.PAID,
        ).count() == 1


class TestCouponConsumeConcurrency:
    """Verify reservation-backed coupon consumption during payment."""

    def test_concurrent_confirmation_consumes_coupon_once(
        self,
        order_with_coupon,
        successful_payment,
    ):
        order = order_with_coupon
        coupon = order.coupon

        # TARGET H: confirm_order_payment() reaches InventoryService.consume(),
        # which requires every OrderItem to have exactly one matching
        # InventoryReservation. Reserve inventory first (as production does via
        # OrderService.create_online_order) before coupon reservation and
        # before payment finalization.
        InventoryService.reserve(order)

        # Establish the canonical coupon reservation and its recovery record
        # before payment finalization.
        CouponService.reserve_for_order(order)

        coupon.refresh_from_db()

        assert coupon.reserved_count == 1
        assert coupon.used_count == 0

        runner = ConcurrentRunner()

        runner.run(
            lambda: confirm_order_payment(order.pk),
            lambda: confirm_order_payment(order.pk),
        )

        order.refresh_from_db()
        successful_payment.refresh_from_db()
        coupon.refresh_from_db()

        reservation = CouponReservation.objects.get(
            order=order,
        )

        assert order.status == OrderStatusType.paid
        assert successful_payment.is_consumed is True

        assert reservation.status == CouponReservationStatus.CONSUMED
        assert reservation.consumed_at is not None
        assert reservation.released_at is None

        assert coupon.used_count == 1
        assert coupon.reserved_count == 0

        assert order.events.filter(
            type=OrderEventType.PAID,
        ).count() == 1


class TestOrderStatusConcurrency:
    """Verify concurrent payment finalization cannot duplicate transitions."""

    def test_order_transitions_to_paid_exactly_once(
        self,
        order,
        successful_payment,
    ):
        InventoryService.reserve(order)

        runner = ConcurrentRunner()

        runner.run(
            *(
                lambda: confirm_order_payment(order.pk)
                for _ in range(5)
            ),
        )

        order.refresh_from_db()
        successful_payment.refresh_from_db()

        assert order.status == OrderStatusType.paid
        assert order.paid_date is not None
        assert successful_payment.is_consumed is True

        assert OrderModel.objects.filter(
            pk=order.pk,
            status=OrderStatusType.paid,
        ).count() == 1

        assert order.events.filter(
            type=OrderEventType.PAID,
        ).count() == 1


class TestStockConcurrency:
    """Verify concurrent checkout cannot oversell shared inventory."""

    def test_concurrent_checkout_cannot_oversell_last_unit(
        self,
        user_factory,
        address_factory,
        product_factory,
    ):
        product = product_factory(stock=1)

        users = [
            user_factory(),
            user_factory(),
        ]

        addresses = [
            address_factory(user=user)
            for user in users
        ]

        carts = [
            (
                CartBuilder()
                .for_user(user)
                .with_item(product, quantity=1)
                .build()
            )
            for user in users
        ]

        outcomes: Queue[str] = Queue()

        def checkout(index: int) -> None:
            try:
                OrderService.create_online_order(
                    user=users[index],
                    address=addresses[index],
                    cart=carts[index],
                )
            except ValidationError:
                outcomes.put("insufficient_stock")
            else:
                outcomes.put("created")

        runner = ConcurrentRunner()

        runner.run(
            lambda: checkout(0),
            lambda: checkout(1),
        )

        results = [
            outcomes.get_nowait(),
            outcomes.get_nowait(),
        ]

        product.refresh_from_db()

        assert sorted(results) == [
            "created",
            "insufficient_stock",
        ]

        assert product.stock == 0

        created_orders = OrderModel.objects.filter(
            order_items__product=product,
        ).distinct()

        assert created_orders.count() == 1

        assert InventoryReservation.objects.filter(
            order_item__order__in=created_orders,
            status=InventoryReservationStatus.RESERVED,
        ).count() == 1