from __future__ import annotations

import pytest

from django.db import IntegrityError

from order.events.order_event import OrderEventType
from order.models import (
    InventoryReservation,
    InventoryReservationStatus,
    OrderStatusType,
)
from order.services.confirm_payment import confirm_order_payment
from order.services.inventory import InventoryService
from payment.enums import PaymentStatusType


pytestmark = pytest.mark.django_db(transaction=True)


def test_outbox_failure_rolls_back_entire_finalization(
    order,
    success_payment,
    mocker,
):
    """A failure while writing the Outbox row must roll back all effects.

    Transactional contract:
      - Payment.is_consumed
      - InventoryReservation -> CONSUMED
      - Order.status -> PAID
      - OrderEvent(type=PAID)
      - OutboxEvent(topic="order.paid", payload.order_id=order.pk)

    Source of truth for the patch target:
      order/services/events.py:35 -> OutboxEvent.objects.create(...)
      topic mapping: OrderEventType.PAID -> "order.paid"
    """
    from events.models import OutboxEvent

    InventoryService.reserve(order)
    item = order.order_items.get()
    product = item.product
    product.refresh_from_db()
    stock_after_reservation = product.stock

    mocker.patch(
        "order.services.events.OutboxEvent.objects.create",
        side_effect=IntegrityError("simulated outbox failure"),
    )

    with pytest.raises(IntegrityError):
        confirm_order_payment(
            order.id,
            payment_id=success_payment.id,
        )

    order.refresh_from_db()
    success_payment.refresh_from_db()
    product.refresh_from_db()
    reservation = InventoryReservation.objects.get(order_item=item)

    # 1. Order must not have transitioned.
    assert order.status == OrderStatusType.pending
    assert order.paid_date is None

    # 2. Payment must not have been consumed.
    assert success_payment.is_consumed is False

    # 3. Inventory reservation must remain RESERVED.
    assert reservation.status == InventoryReservationStatus.RESERVED
    assert reservation.consumed_at is None
    assert reservation.released_at is None

    # 4. Stock must be unchanged after reservation.
    assert product.stock == stock_after_reservation

    # 5. No PAID event must exist for this Order.
    assert not order.events.filter(type=OrderEventType.PAID).exists()

    # 6. No Outbox event must exist for THIS order (scoped by payload).
    assert not OutboxEvent.objects.filter(
        topic="order.paid",
        payload__contains={"order_id": order.pk},
    ).exists(), (
        "OutboxEvent was persisted despite the injected failure."
    )