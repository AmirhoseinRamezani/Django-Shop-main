from __future__ import annotations

import threading

import pytest
from django.db import close_old_connections, connection, connections

from payment.enums import PaymentStatusType
from payment.exceptions import DuplicateSuccessfulPaymentError
from payment.repositories.payment_repository import PaymentRepository
from tests.factories.payment import PaymentFactory

pytestmark = pytest.mark.django_db(transaction=True)


def test_postgresql_concurrent_success_transitions_allow_exactly_one_payment(
    order,
    payment,
):
    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL partial unique index semantics.")

    winner_candidate = payment
    winner_candidate.fail()
    PaymentRepository.save(winner_candidate, update_fields=["status"])

    loser_candidate = PaymentFactory(
        order=order,
        status=PaymentStatusType.FAILED,
    )
    payment_ids = (winner_candidate.pk, loser_candidate.pk)
    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    errors: list[BaseException] = []
    outcome_lock = threading.Lock()

    def worker(payment_id: int) -> None:
        try:
            close_old_connections()
            candidate = PaymentRepository.get(payment_id)
            # This test isolates the SUCCESS partial-unique-index race.
            # Two PENDING rows cannot coexist because the independent
            # pending-payment constraint forbids them.
            candidate.status = PaymentStatusType.SUCCESS
            barrier.wait(timeout=15)
            PaymentRepository.save(candidate, update_fields=["status"])
            result = "success"
        except DuplicateSuccessfulPaymentError:
            result = "duplicate"
        except BaseException as exc:
            with outcome_lock:
                errors.append(exc)
            return
        finally:
            connections.close_all()

        with outcome_lock:
            outcomes.append(result)

    threads = [
        threading.Thread(target=worker, args=(payment_id,))
        for payment_id in payment_ids
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert all(not thread.is_alive() for thread in threads)
    assert errors == []
    assert sorted(outcomes) == ["duplicate", "success"]

    winner_candidate.refresh_from_db()
    loser_candidate.refresh_from_db()
    final_statuses = [
        winner_candidate.status,
        loser_candidate.status,
    ]
    assert final_statuses.count(PaymentStatusType.SUCCESS) == 1
    assert final_statuses.count(PaymentStatusType.PENDING) + final_statuses.count(
        PaymentStatusType.FAILED
    ) == 1