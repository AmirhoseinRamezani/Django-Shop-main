import pytest
from django.core.exceptions import ValidationError
from django.db import connections

from tests.concurrency.base import ConcurrentRunner
from tests.factories.accounts import UserFactory
from tests.factories.shop import AddressFactory, ProductFactory
from tests.builders.cart_builder import CartBuilder
from tests.factories.order import (
    OrderFactory,
    OrderItemFactory,
)

from order.models import (
    InventoryReservation,
    InventoryReservationStatus,
    OrderItemModel,
    OrderModel,
    OrderStatusType,
)
from order.services.inventory import (
    InventoryService,
    _CONSUME_AUTHORIZATION,
)
from order.services.order import OrderService
from order.services.state_machine import OrderStateMachine
from shop.models import ProductModel


pytestmark = pytest.mark.django_db(transaction=True)


def test_concurrent_cancel_releases_inventory_once():
    product = ProductFactory(stock=10)
    user = UserFactory()
    address = AddressFactory(user=user)
    cart = CartBuilder().for_user(user).with_item(product).build()

    order = OrderService.create_online_order(
        user=user,
        address=address,
        cart=cart,
    )

    results = []

    def cancel():
        try:
            OrderStateMachine.transition(
                order=order,
                to_status=OrderStatusType.cancelled,
            )
            results.append(True)
        except Exception:
            results.append(False)

    ConcurrentRunner().run(cancel, cancel)

    product.refresh_from_db()
    order.refresh_from_db()

    assert product.stock == 10
    assert sum(results) == 1
    assert InventoryReservation.objects.filter(
        order_item__order=order,
        status=InventoryReservationStatus.RELEASED,
    ).count() == 1
    assert OrderModel.objects.filter(
        pk=order.pk,
        status=OrderStatusType.cancelled,
    ).exists()


def test_concurrent_reserve_for_same_order_is_idempotent():
    product = ProductFactory(stock=10)
    order = OrderFactory()
    item = OrderItemFactory(
        order=order,
        product=product,
        quantity=3,
    )

    ConcurrentRunner().run(
        lambda: InventoryService.reserve(order),
        lambda: InventoryService.reserve(order),
    )

    product.refresh_from_db()

    assert product.stock == 7
    assert InventoryReservation.objects.filter(
        order_item=item,
        status=InventoryReservationStatus.RESERVED,
        quantity=3,
    ).count() == 1


def test_concurrent_restore_for_same_order_restores_stock_once():
    product = ProductFactory(stock=10)
    order = OrderFactory()
    item = OrderItemFactory(
        order=order,
        product=product,
        quantity=3,
    )
    InventoryService.reserve(order)

    ConcurrentRunner().run(
        lambda: InventoryService.restore(order),
        lambda: InventoryService.restore(order),
    )

    product.refresh_from_db()
    reservation = InventoryReservation.objects.get(order_item=item)

    assert product.stock == 10
    assert reservation.status == InventoryReservationStatus.RELEASED
    assert reservation.quantity == 3


def test_concurrent_reservations_cannot_oversell_last_unit():
    product = ProductFactory(stock=1)
    orders = [OrderFactory(), OrderFactory()]
    items = [
        OrderItemFactory(order=order, product=product, quantity=1)
        for order in orders
    ]
    outcomes = []

    def reserve(order):
        try:
            InventoryService.reserve(order)
        except ValidationError:
            outcomes.append("insufficient")
        else:
            outcomes.append("reserved")

    ConcurrentRunner().run(
        lambda: reserve(orders[0]),
        lambda: reserve(orders[1]),
    )

    product.refresh_from_db()

    assert sorted(outcomes) == ["insufficient", "reserved"]
    assert product.stock == 0
    assert InventoryReservation.objects.filter(
        order_item__in=items,
        status=InventoryReservationStatus.RESERVED,
    ).count() == 1


def test_concurrent_consume_requests_are_idempotent():
    product = ProductFactory(stock=10)
    order = OrderFactory()
    item = OrderItemFactory(order=order, product=product, quantity=3)
    InventoryService.reserve(order)
    product.refresh_from_db()
    reserved_stock = product.stock

    def consume():
        InventoryService.consume(
            order,
            _authorization=_CONSUME_AUTHORIZATION,
        )

    ConcurrentRunner().run(consume, consume)

    product.refresh_from_db()
    reservation = InventoryReservation.objects.get(order_item=item)

    assert product.stock == reserved_stock
    assert reservation.status == InventoryReservationStatus.CONSUMED
    assert reservation.consumed_at is not None


def test_concurrent_release_and_consume_have_one_terminal_winner():
    product = ProductFactory(stock=10)
    order = OrderFactory()
    item = OrderItemFactory(order=order, product=product, quantity=3)
    InventoryService.reserve(order)

    outcomes = []

    def consume():
        try:
            InventoryService.consume(
                order,
                _authorization=_CONSUME_AUTHORIZATION,
            )
        except ValidationError:
            outcomes.append("consume_rejected")
        else:
            outcomes.append("consumed")

    def release():
        released = InventoryService.restore(order)
        outcomes.append("released" if released else "release_noop")

    ConcurrentRunner().run(consume, release)

    product.refresh_from_db()
    reservation = InventoryReservation.objects.get(order_item=item)

    assert len(outcomes) == 2
    if reservation.status == InventoryReservationStatus.CONSUMED:
        assert outcomes == ["consumed", "release_noop"] or outcomes == [
            "release_noop",
            "consumed",
        ]
        assert product.stock == 7
        assert reservation.consumed_at is not None
        assert reservation.released_at is None
    else:
        assert reservation.status == InventoryReservationStatus.RELEASED
        assert "released" in outcomes
        assert "consume_rejected" in outcomes
        assert product.stock == 10
        assert reservation.released_at is not None
        assert reservation.consumed_at is None



def test_concurrent_partial_stock_reservations_cannot_oversell():
    product = ProductFactory(stock=5)
    orders = [OrderFactory(), OrderFactory()]
    items = [
        OrderItemFactory(order=order, product=product, quantity=3)
        for order in orders
    ]
    outcomes = []

    def reserve(order):
        try:
            InventoryService.reserve(order)
        except ValidationError:
            outcomes.append("insufficient")
        else:
            outcomes.append("reserved")

    ConcurrentRunner().run(
        lambda: reserve(orders[0]),
        lambda: reserve(orders[1]),
    )

    product.refresh_from_db()

    assert sorted(outcomes) == ["insufficient", "reserved"]
    assert product.stock == 2
    assert InventoryReservation.objects.filter(
        order_item__in=items,
        status=InventoryReservationStatus.RESERVED,
    ).count() == 1


def _run_inventory_operation_with_product_lock_capture(
    *,
    order_id: int,
    operation,
) -> list[str]:
    """Run one inventory operation and capture its Product FOR UPDATE SQL."""
    statements: list[str] = []

    def capture_product_lock(execute, sql, params, many, context):
        normalized = " ".join(sql.split()).lower()
        if (
            "for update" in normalized
            and ProductModel._meta.db_table.lower() in normalized
        ):
            statements.append(normalized)
        return execute(sql, params, many, context)

    with connections["default"].execute_wrapper(capture_product_lock):
        order = OrderModel.objects.get(pk=order_id)
        operation(order)

    return statements


def _assert_single_ascending_product_lock(statements: list[str]) -> None:
    assert len(statements) == 1, (
        "Expected exactly one set-based Product row-lock query; "
        f"captured {len(statements)}: {statements!r}"
    )
    expected_ordering = (
        f'order by "{ProductModel._meta.db_table.lower()}"'
        f'."{ProductModel._meta.pk.column.lower()}" asc'
    )
    assert expected_ordering in statements[0], (
        "Product locks are not explicitly ordered by ascending PK: "
        f"{statements[0]}"
    )


def test_concurrent_multi_product_reservations_use_global_product_lock_order():
    """Opposite OrderItem insertion order must not reverse Product lock order."""
    from order.models import InventoryReservation

    assert connections["default"].vendor == "postgresql", (
        "This regression test requires PostgreSQL row-lock semantics."
    )

    product_x = ProductFactory(stock=10)
    product_y = ProductFactory(stock=10)

    order_a = OrderFactory()
    order_b = OrderFactory()

    # Deliberately persist opposite OrderItem input order.
    OrderItemFactory(order=order_a, product=product_x, quantity=2)
    OrderItemFactory(order=order_a, product=product_y, quantity=2)
    OrderItemFactory(order=order_b, product=product_y, quantity=2)
    OrderItemFactory(order=order_b, product=product_x, quantity=2)

    order_a_id = order_a.pk
    order_b_id = order_b.pk
    product_ids = (product_x.pk, product_y.pk)

    assert list(
        OrderItemModel.objects.filter(order_id=order_a_id)
        .order_by("pk")
        .values_list("product_id", flat=True)
    ) == [product_x.pk, product_y.pk]
    assert list(
        OrderItemModel.objects.filter(order_id=order_b_id)
        .order_by("pk")
        .values_list("product_id", flat=True)
    ) == [product_y.pk, product_x.pk]

    reserve_sql: dict[str, list[str]] = {}
    reserve_backend_pids: dict[str, int] = {}

    def reserve(order_id: int, key: str) -> None:
        with connections["default"].cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            reserve_backend_pids[key] = cursor.fetchone()[0]
        reserve_sql[key] = _run_inventory_operation_with_product_lock_capture(
            order_id=order_id,
            operation=InventoryService.reserve,
        )

    ConcurrentRunner().run(
        lambda: reserve(order_a_id, "order_a"),
        lambda: reserve(order_b_id, "order_b"),
    )

    _assert_single_ascending_product_lock(reserve_sql["order_a"])
    _assert_single_ascending_product_lock(reserve_sql["order_b"])
    assert len(set(reserve_backend_pids.values())) == 2

    # Read after worker connections have been closed; this is a fresh
    # main-thread database connection, independent of both workers.
    connections["default"].close()
    products = {
        product.pk: product
        for product in ProductModel.objects.filter(
            pk__in=product_ids
        ).order_by("pk")
    }
    assert {pk: product.stock for pk, product in products.items()} == {
        product_x.pk: 6,
        product_y.pk: 6,
    }
    assert all(product.stock >= 0 for product in products.values())

    reservations = list(
        InventoryReservation.objects.filter(
            order_item__order_id__in=(order_a_id, order_b_id)
        ).select_related("order_item").order_by("order_item_id")
    )
    assert len(reservations) == 4
    assert all(
        reservation.status == InventoryReservationStatus.RESERVED
        for reservation in reservations
    )
    assert all(reservation.quantity == 2 for reservation in reservations)
    assert {
        reservation.order_item.order_id
        for reservation in reservations
    } == {order_a_id, order_b_id}
    assert {
        reservation.order_item.product_id
        for reservation in reservations
    } == set(product_ids)
    assert InventoryReservation.objects.filter(
        order_item__order_id__in=(order_a_id, order_b_id)
    ).count() == 4

    restore_sql: dict[str, list[str]] = {}
    restore_backend_pids: dict[str, int] = {}

    def restore(order_id: int, key: str) -> None:
        with connections["default"].cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            restore_backend_pids[key] = cursor.fetchone()[0]
        restore_sql[key] = _run_inventory_operation_with_product_lock_capture(
            order_id=order_id,
            operation=InventoryService.restore,
        )

    ConcurrentRunner().run(
        lambda: restore(order_a_id, "order_a"),
        lambda: restore(order_b_id, "order_b"),
    )

    _assert_single_ascending_product_lock(restore_sql["order_a"])
    _assert_single_ascending_product_lock(restore_sql["order_b"])
    assert len(set(restore_backend_pids.values())) == 2

    connections["default"].close()
    products = {
        product.pk: product
        for product in ProductModel.objects.filter(
            pk__in=product_ids
        ).order_by("pk")
    }
    assert {pk: product.stock for pk, product in products.items()} == {
        product_x.pk: 10,
        product_y.pk: 10,
    }
    assert all(product.stock >= 0 for product in products.values())

    reservations = list(
        InventoryReservation.objects.filter(
            order_item__order_id__in=(order_a_id, order_b_id)
        ).select_related("order_item").order_by("order_item_id")
    )
    assert len(reservations) == 4
    assert all(
        reservation.status == InventoryReservationStatus.RELEASED
        for reservation in reservations
    )
    assert all(reservation.released_at is not None for reservation in reservations)
    assert set(
        OrderModel.objects.filter(
            pk__in=(order_a_id, order_b_id)
        ).values_list("status", flat=True)
    ) == {OrderStatusType.pending}