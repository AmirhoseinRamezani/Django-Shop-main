from __future__ import annotations

import threading

import pytest
from django.db import connection

from payment.enums import PaymentStatusType
from payment.exceptions import DuplicateSuccessfulPaymentError
from payment.repositories.payment_repository import PaymentRepository
from tests.concurrency._helpers import run_concurrently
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

    outcomes: list[str] = []
    outcomes_lock = threading.Lock()

    def make_worker(payment_id: int):
        def worker() -> None:
            candidate = PaymentRepository.get(payment_id)
            candidate.status = PaymentStatusType.SUCCESS
            try:
                PaymentRepository.save(candidate, update_fields=["status"])
            except DuplicateSuccessfulPaymentError:
                with outcomes_lock:
                    outcomes.append("duplicate")
            else:
                with outcomes_lock:
                    outcomes.append("success")
        return worker

    errors = run_concurrently(
        make_worker(payment_ids[0]),
        make_worker(payment_ids[1]),
    )

    assert errors == []
    assert sorted(outcomes) == ["duplicate", "success"]

    winner_candidate.refresh_from_db()
    loser_candidate.refresh_from_db()
    final_statuses = [winner_candidate.status, loser_candidate.status]
    assert final_statuses.count(PaymentStatusType.SUCCESS) == 1
    assert final_statuses.count(PaymentStatusType.PENDING) + final_statuses.count(
        PaymentStatusType.FAILED
    ) == 1